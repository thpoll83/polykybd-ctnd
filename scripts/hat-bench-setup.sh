#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
# Installs only what the rig HAT's bench test needs (hardware/rig-hat/README.md) on a
# separate Raspberry Pi: no station service, kiosk, updater or CI runner.
#
#   curl -fsSL https://raw.githubusercontent.com/thpoll83/polykybd-ctnd/main/scripts/hat-bench-setup.sh | bash
#
# Run it as the normal user, not with sudo: it calls sudo itself. It clones into
# ~/polykybd-ctnd, or installs in place when it is started from a checkout. A second
# run is safe: it keeps config.yaml and only sets hat.enabled.
set -euo pipefail

REPO_URL=https://github.com/thpoll83/polykybd-ctnd

say() { echo "=== $*"; }
die() { echo "Error: $*" >&2; exit 1; }

# hat.enabled: true in config/config.yaml; every other line stays as it is.
enable_hat() {
    local cfg=config/config.yaml
    if [[ ! -f $cfg ]]; then
        (umask 077; cp config/config.yaml.example "$cfg")
    fi
    if grep -q '^hat:' "$cfg"; then
        sed -i '/^hat:/,/^[^[:space:]#]/s/^\([[:space:]]\+enabled:\).*/\1 true/' "$cfg"
    else
        printf '\nhat:\n  enabled: true\n' >> "$cfg"
    fi
    venv/bin/python -c 'import sys; from station.config import HAT_ENABLED; sys.exit(not HAT_ENABLED)' \
        || die "could not enable the HAT in $PWD/$cfg. Set hat: enabled: true by hand."
}

main() {
    [[ $(id -u) -ne 0 ]] || die "run this as the normal user, without sudo."

    # A second checkout on the rig would have its own var/rig.lock, so the bench test
    # could drive the pins while the station or a CI job uses them.
    if systemctl cat polykybd-ctnd.service &>/dev/null; then
        die "this Pi runs the station. Use its own checkout: hardware/rig-hat/README.md, Software."
    fi

    local model=""
    [[ -r /proc/device-tree/model ]] && model=$(tr -d '\0' < /proc/device-tree/model)
    if [[ $model =~ Raspberry\ Pi\ (5|Compute\ Module\ 5) ]]; then
        die "RPi.GPIO does not work on the $model. Use a Pi 3 or 4."
    fi
    command -v raspi-config >/dev/null || die "raspi-config not found. This needs Raspberry Pi OS."
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' \
        || die "Python 3.10 or newer is needed (Raspberry Pi OS Bookworm or newer)."

    say "Installing system packages"
    sudo apt-get update -qq
    sudo apt-get install -y git python3-venv python3-dev gcc i2c-tools

    local self="${BASH_SOURCE[0]:-}" dir=""
    if [[ -n $self && -f $self ]]; then
        dir=$(cd "$(dirname "$self")/.." && pwd)
    fi
    if [[ -n $dir && -f $dir/station/rig_hat.py ]]; then
        say "Using the checkout in $dir"
    else
        dir=$HOME/polykybd-ctnd
        if [[ -d $dir/.git ]]; then
            say "Updating $dir"
            git -C "$dir" pull --ff-only || die "could not update $dir. Fix or remove it, then run this again."
        else
            say "Cloning into $dir"
            git clone "$REPO_URL" "$dir"
        fi
    fi
    cd "$dir"

    say "Installing the Python packages"
    python3 -m venv venv
    # only what station/rig_hat.py imports, at the versions requirements.txt asks for
    grep -iE '^(RPi\.GPIO|pyyaml)\b' requirements.txt > venv/hat-requirements.txt
    venv/bin/pip install -q -r venv/hat-requirements.txt

    enable_hat

    say "Turning I2C on"
    sudo raspi-config nonint do_i2c 0
    sudo usermod -aG gpio,i2c "$(id -un)"

    say "Checking the driver"
    venv/bin/python -m station.rig_hat check left:1:1

    echo
    echo "Installed in $dir."
    if [[ ! -e /dev/i2c-1 ]]; then
        echo "I2C starts after a reboot: sudo reboot"
    elif ! [[ -r /dev/i2c-1 && -w /dev/i2c-1 ]]; then
        echo "Log out and in again: your user joined the gpio and i2c groups."
    elif grep -qE '(^|[[:space:]])48([[:space:]]|$)' <<< "$(sudo i2cdetect -y 1 0x48 0x48)"; then
        echo "HAT found (ADS1115 at 0x48). Supply voltages, about 0 V without a keyboard:"
        venv/bin/python -m station.rig_hat supplies
    else
        echo "No HAT found (no ADS1115 at 0x48). Switch the Pi off before you plug it on."
    fi
    echo
    echo "Before each bench test session:"
    echo "  cd $dir && source venv/bin/activate"
    echo "  python3 -m station.rig_hat supplies"
    echo "The test steps are in hardware/rig-hat/README.md, 'Bench test when the board arrives'."
}

# Called on the last line, so a download that stops halfway runs nothing. Stdin is the
# script itself under `curl | bash`: no command may read from it.
main "$@" </dev/null
