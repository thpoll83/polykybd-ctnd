#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
#
# Self-update the deployed station: fetch the tracked branch (default `main`),
# and if the checkout is behind, fast-forward to it, reinstall Python deps when
# requirements.txt changed, and restart the polykybd-ctnd service.
#
# Design notes:
#  - This is the actuator behind both the `polykybd-update.timer` (periodic,
#    unattended) and the "Update now" button in the touch UI (which triggers
#    `polykybd-update.service`). It runs in its OWN systemd unit / cgroup, so the
#    `systemctl restart polykybd-ctnd` at the end does NOT kill this script.
#  - "Defer until idle": before applying, it asks the running station whether it
#    is mid flash/test via GET /status. If busy, it logs and exits 0 WITHOUT
#    pulling — so the apply stays atomic (pull + restart together) and simply
#    retries on the next timer tick once the rig is idle. Never aborts a HIL run.
#    A CI job is a separate process that /status does not report, so the script
#    also defers while the rig lock (var/rig.lock, station/rig_lock.py) is held,
#    and holds that lock itself while it applies. A CI job does not hold the
#    lock between two of its steps, so the script also defers while the runner
#    has a job process (Runner.Worker).
#  - Every git, pip and systemctl call has a time limit (the constants below),
#    so a call that hangs ends this run and the next timer tick starts again.
#  - config.yaml is gitignored, so the fast-forward never clobbers local config.
#  - The whole body is wrapped in a `{ ... }` group with an explicit exit so bash
#    parses the entire file before executing: a fast-forward that rewrites *this*
#    script mid-run can't make bash resume at a shifted file offset.
{
set -euo pipefail

REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
SERVICE=polykybd-ctnd.service
PY="$REPO_DIR/venv/bin/python"

CHECK_ONLY=false
NO_RESTART=false
for arg in "$@"; do
    case "$arg" in
        --check)      CHECK_ONLY=true ;;
        --no-restart) NO_RESTART=true ;;
        *) echo "Unknown argument: $arg" >&2; exit 64 ;;
    esac
done

log() { printf '[self-update] %s\n' "$*"; }

# Time limits in seconds. The same values as station/timeouts.py, which has
# the reason for each; tests/timeouts_test.py compares the two files.
GIT_LOCAL_TIMEOUT_S=20
GIT_FETCH_TIMEOUT_S=60
GIT_CHECKOUT_TIMEOUT_S=60
PIP_INSTALL_TIMEOUT_S=900
SERVICE_RESTART_TIMEOUT_S=120
SYSTEMCTL_QUERY_TIMEOUT_S=10
LINGER_POLL_S=5
UPDATE_FETCH_ATTEMPTS=4

# A local git call (rev-parse, rev-list, log) with its time limit.
git_local() { timeout "$GIT_LOCAL_TIMEOUT_S" git "$@"; }

# Where the processes are listed. Only the tests set another directory.
PROC_DIR=${CTND_PROC_DIR:-/proc}

# run_bounded <seconds> <command…>: run the command and wait at most that long.
# Returns the command's exit code, or 124 when the time is over. This is for
# the sudo call: the command then runs as root, a kill from this user can be
# refused, and `timeout sudo …` would wait for it without end. Here the script
# continues and leaves the command running when it cannot be killed. The kill
# is SIGTERM, which sudo passes on to the command. RUN_BOUNDED_PID is the pid.
run_bounded() {
    local limit=$1 pid start
    shift
    # 9>&-: the command does not inherit the rig lock (fd 9). A command that is
    # left running after its time is over would otherwise keep the lock.
    "$@" 9>&- &
    pid=$!
    RUN_BOUNDED_PID=$pid
    start=$SECONDS
    while [[ -e /proc/$pid ]]; do
        if (( SECONDS - start >= limit )); then
            kill "$pid" 2>/dev/null || true
            return 124
        fi
        sleep 0.2
    done
    wait "$pid"
}

# True while a restart that reached its time limit can still happen: the sudo
# command ($1 = its pid) still runs, or systemd has a job for the service, or
# systemd does not answer. False where there is no systemctl.
restart_still_possible() {
    local job
    [[ -e /proc/$1 ]] && return 0
    command -v systemctl >/dev/null 2>&1 || return 1
    job=$(timeout "$SYSTEMCTL_QUERY_TIMEOUT_S" systemctl show -p Job --value "$SERVICE" 2>/dev/null) || return 0
    [[ -n "$job" && "$job" != "0" ]]
}

# True while the self-hosted runner executes a job (it starts one
# Runner.Worker process per job). The same test as _ci_job_on_rig() in
# station/ui/app.py.
ci_job_running() {
    grep -qsa 'Runner\.Worker' "$PROC_DIR"/[0-9]*/cmdline
}

# Read the tracked branch and UI port from config.yaml (single source of truth).
# Falls back to sane defaults if the venv/yaml/keys are missing.
BRANCH=main
PORT=5000
if [[ -x "$PY" ]]; then
    _cfg=$(cd "$REPO_DIR" && PYTHONPATH="$REPO_DIR" timeout "$GIT_LOCAL_TIMEOUT_S" "$PY" -c \
        'from station.config import UPDATE_BRANCH, UI_PORT; print(UPDATE_BRANCH or "main"); print(UI_PORT or 5000)' \
        2>/dev/null) || _cfg=""
    if [[ -n "$_cfg" ]]; then
        BRANCH=$(printf '%s\n' "$_cfg" | sed -n 1p)
        PORT=$(printf '%s\n' "$_cfg" | sed -n 2p)
    fi
fi
[[ -n "$BRANCH" ]] || BRANCH=main
[[ -n "$PORT"   ]] || PORT=5000

cd "$REPO_DIR"

# ── Fetch the tracked branch (retry on transient network errors) ──────────────
fetched=false
for (( attempt = 1; attempt <= UPDATE_FETCH_ATTEMPTS; attempt++ )); do
    rc=0
    timeout "$GIT_FETCH_TIMEOUT_S" git fetch --quiet origin "$BRANCH" 2>/dev/null || rc=$?
    if [[ $rc -eq 0 ]]; then
        fetched=true
        break
    fi
    if [[ $rc -eq 124 ]]; then
        log "git fetch gave no answer within ${GIT_FETCH_TIMEOUT_S} s (attempt $attempt)"
    else
        log "git fetch failed (attempt $attempt)"
    fi
    (( attempt < UPDATE_FETCH_ATTEMPTS )) && sleep $(( attempt * 2 ))
done
if ! $fetched; then
    log "could not fetch origin/$BRANCH after retries — giving up this cycle"
    exit 0
fi

LOCAL=$(git_local rev-parse HEAD)
# The remote-tracking ref this fetch updated. FETCH_HEAD is one file for the
# whole checkout: a fetch of another branch by another process (the CI sync
# fetches main) can replace it before the next line reads it. FETCH_HEAD is
# only the fallback for a clone whose fetch refspec does not have the branch.
REMOTE=$(git_local rev-parse --verify --quiet "refs/remotes/origin/$BRANCH") \
    || REMOTE=$(git_local rev-parse FETCH_HEAD)

# The requirements.txt blob id of the last pip install that succeeded. pip
# runs whenever the checked-out file differs from it, so an install that failed
# is done again on a later run. station/ci_sync.py uses the same file
# (REQ_INSTALLED) and station/ui/app.py reads it.
REQ_INSTALLED="$REPO_DIR/var/requirements-installed"

# A failed checkout wrote this file (station/ci_sync.py, or the fast-forward
# below): the files can be a mix of two commits. station/ui/app.py reads it.
CHECKOUT_BROKEN="$REPO_DIR/var/checkout-broken"

# True when the checked-out requirements.txt is not the installed one. git
# answers with exit 1 when the commit has no requirements.txt: then nothing is
# to install. Any other failure (the time limit, a damaged repository) is not
# "no file": the script ends without a restart and the next run asks again.
requirements_differ() {
    local want have="" rc=0
    [[ -x "$REPO_DIR/venv/bin/pip" ]] || return 1
    want=$(git_local rev-parse --verify --quiet "HEAD:requirements.txt") || rc=$?
    if [[ $rc -eq 1 ]]; then
        return 1
    elif [[ $rc -ne 0 ]]; then
        $CHECK_ONLY && return 1
        log "git could not read requirements.txt of the checkout (exit $rc) — not restarting $SERVICE; the next run checks again"
        exit 1
    fi
    [[ -r "$REQ_INSTALLED" ]] && have=$(head -1 "$REQ_INSTALLED")
    [[ "$want" != "$have" ]]
}

# Call with the rig lock held (after defer_if_busy). Ends the script while the
# checkout is marked incomplete: no install from these files and no restart on
# them. A CI sync that succeeds repairs the checkout and removes the file.
defer_if_checkout_broken() {
    [[ -e "$CHECKOUT_BROKEN" ]] || return 0
    log "the checkout is marked incomplete ($CHECKOUT_BROKEN) — not installing and not restarting."
    log "the next CI job repairs it, or on the Pi: cd $REPO_DIR && venv/bin/python -m station.ci_sync"
    exit 0
}

# Install requirements.txt into the venv and record it. Returns pip's result.
install_requirements() {
    local rc=0 want file
    want=$(git_local rev-parse --verify --quiet "HEAD:requirements.txt") || return 1
    # pip reads the file, and the record gets the id of the committed one. So
    # the two must be the same: a local edit of the file is not installed.
    file=$(git_local hash-object -- "$REPO_DIR/requirements.txt") || return 1
    if [[ "$file" != "$want" ]]; then
        log "requirements.txt has a local change — not installing it. Undo it on the Pi: git -C $REPO_DIR checkout -- requirements.txt"
        return 1
    fi
    # Remove the record before pip starts. A pip that changed some packages
    # and then failed leaves a venv that matches no requirements.txt, also not
    # the one of the old record.
    if ! rm -f "$REQ_INSTALLED" 2>/dev/null; then
        log "cannot remove $REQ_INSTALLED — not installing over a record that would stay valid"
        return 1
    fi
    timeout "$PIP_INSTALL_TIMEOUT_S" "$REPO_DIR/venv/bin/pip" install -q -r "$REPO_DIR/requirements.txt" \
        2>&1 | sed 's/^/[self-update]   /' || rc=$?
    if [[ $rc -eq 0 ]]; then
        # Not a success without the record: the UI refuses runs without it,
        # and every later run would install and restart again.
        if ! { mkdir -p "$REPO_DIR/var" 2>/dev/null && printf '%s\n' "$want" > "$REQ_INSTALLED"; } 2>/dev/null; then
            log "pip succeeded, but $REQ_INSTALLED cannot be written — the install is not recorded. Make $REPO_DIR/var writable for the station user."
            return 1
        fi
    elif [[ $rc -eq 124 ]]; then
        log "pip install did not end within ${PIP_INSTALL_TIMEOUT_S} s"
    else
        log "pip install failed (exit $rc)"
    fi
    return "$rc"
}

# Install, or end the script without a restart: the service must not start on
# code whose dependencies are not installed. The next run installs again.
install_or_exit() {
    install_requirements && return 0
    log "the dependencies do NOT match requirements.txt — not restarting $SERVICE; the next run installs again"
    exit 1
}

# The rig lock of station/rig_lock.py (fcntl.flock, so flock(1) sees it). A CI
# job (`python -m station.test_runner`, `station.perf_runner`) holds it for the
# whole run. The CI job is a separate process, so /status does not report it.
# station/rig_lock.py builds the path from the physical location of the
# checkout (Path.resolve()), so use the physical path here too, not the
# logical $REPO_DIR, which can contain a symlink.
REPO_PHYS=$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
LOCK_FILE="$REPO_PHYS/var/rig.lock"

# Exit 0 when the rig is in use. On return the script holds the rig lock on
# fd 9 until it exits, so a CI job that starts now waits until this script has
# ended (with --no-restart that is before the caller restarts the service).
defer_if_busy() {
    local status state rc
    status=$(curl -fsS --max-time 3 "http://127.0.0.1:${PORT}/status" 2>/dev/null || true)
    # crude JSON scrape — avoids a python dependency on this hot path. `|| true`:
    # with no answer from the UI grep matches nothing, and under `pipefail` plus
    # `set -e` that would end the script here with exit 1.
    state=$(printf '%s' "$status" | grep -o '"status"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed 's/.*"\([^"]*\)"$/\1/') || true
    if [[ -n "$state" && "$state" != "idle" && "$state" != "error" ]]; then
        log "station busy (status='$state') — deferring update until idle (will retry next cycle)"
        exit 0
    fi
    # A manual control of the UI (USB power, BOOTSEL, reset, handedness) sets
    # no status and takes no lock; /status reports it in this field.
    if printf '%s' "$status" | grep -q '"manual_action"[[:space:]]*:[[:space:]]*true'; then
        log "a manual control of the station UI is at work — deferring (will retry next cycle)"
        exit 0
    fi
    if ci_job_running; then
        log "a CI job is running on the rig — deferring update until it has ended (will retry next cycle)"
        exit 0
    fi
    # The three failures below do not defer: the script continues without the
    # rig lock and says so. Deferring would stop every update on a rig where
    # the lock can never be taken.
    if ! command -v flock >/dev/null 2>&1; then
        log "WARNING: flock is not installed — the rig lock is NOT checked; continuing without it"
        return 0
    fi
    # Append mode creates the file and keeps the holder text the station wrote.
    if ! mkdir -p "$REPO_PHYS/var" 2>/dev/null || ! { exec 9>>"$LOCK_FILE"; } 2>/dev/null; then
        log "WARNING: cannot open $LOCK_FILE — the rig lock is NOT checked; continuing without it"
        return 0
    fi
    rc=0
    flock -n -E 9 9 || rc=$?
    if [[ $rc -eq 9 ]]; then
        log "rig lock held ($(head -c 120 "$LOCK_FILE" 2>/dev/null | head -1)) — deferring until it is free (will retry next cycle)"
        exit 0
    elif [[ $rc -ne 0 ]]; then
        log "WARNING: flock on $LOCK_FILE failed (exit $rc) — the rig lock is NOT held; continuing without it"
    else
        RIG_LOCK_HELD=true
    fi
    return 0
}
RIG_LOCK_HELD=false

# Nothing to pull, but the installed dependencies are not those of the
# checkout (an install failed, in this script or in the CI sync): install,
# then restart like after an update.
retry_pending_install() {
    requirements_differ || return 0
    $CHECK_ONLY && return 0
    defer_if_busy
    defer_if_checkout_broken
    # Again, now with the rig lock: a CI sync or another run of this script
    # can have installed them while this run waited for the answers above.
    if ! requirements_differ; then
        log "the dependencies were installed in the meantime — nothing to do"
        return 0
    fi
    log "requirements.txt is not the one that was last installed — installing"
    install_or_exit
    PENDING_INSTALLED=true
}
PENDING_INSTALLED=false

# An earlier run updated the code or the dependencies and did not restart,
# because a manual control of the UI was at work (see the restart below). This
# file keeps that fact for the next run.
RESTART_PENDING="$REPO_DIR/var/restart-pending"

# True when the restart of an earlier run is still to do. Takes the rig lock.
restart_is_pending() {
    $CHECK_ONLY && return 1
    [[ -e "$RESTART_PENDING" ]] || return 1
    log "an earlier run did not restart $SERVICE (a manual control was at work) — restarting now"
    defer_if_busy
    defer_if_checkout_broken
    # The file was read before the rig lock was taken. A CI sync can have
    # checked out another commit and failed its pip install since then.
    if requirements_differ; then
        log "requirements.txt is not the one that was last installed — installing"
        install_or_exit
        PENDING_INSTALLED=true
    fi
    return 0
}

# True while a manual control of the UI is at work or waits in its queue, and
# true when the UI gave no usable answer (MANUAL_WHY says which).
#   curl exit 7 (connection refused): the UI service does not run, so no
#     control can run. False: the restart starts the service.
#   any other curl failure (time limit, HTTP error): the service runs and did
#     not answer. A control can be at work, so true.
#   an answer without the field: a UI from before this field. False.
manual_control_at_work() {
    local status rc=0
    status=$(curl -fsS --max-time 3 "http://127.0.0.1:${PORT}/status" 2>/dev/null) || rc=$?
    if [[ $rc -eq 7 ]]; then
        return 1
    elif [[ $rc -ne 0 ]]; then
        MANUAL_WHY="the station UI did not answer the /status request (curl exit $rc), so a manual control can be at work"
        return 0
    fi
    MANUAL_WHY="a manual control of the station UI is at work"
    printf '%s' "$status" | grep -q '"manual_action"[[:space:]]*:[[:space:]]*true'
}
MANUAL_WHY=""

BEHIND=0
if [[ "$LOCAL" == "$REMOTE" ]]; then
    log "up to date with origin/$BRANCH ($(git_local rev-parse --short HEAD))"
    retry_pending_install
    $PENDING_INSTALLED || restart_is_pending || exit 0
else
    BEHIND=$(git_local rev-list --count "HEAD..$REMOTE" 2>/dev/null || echo "?")
    if [[ "$BEHIND" == "0" ]]; then
        # LOCAL != REMOTE but nothing to pull ⇒ the checkout is ahead of (or has
        # diverged from) origin/$BRANCH. Don't fast-forward/restart in that case.
        log "local checkout is at or ahead of origin/$BRANCH; nothing to apply"
        retry_pending_install
        $PENDING_INSTALLED || restart_is_pending || exit 0
    fi
fi

if [[ "$BEHIND" != "0" ]]; then
log "behind origin/$BRANCH by $BEHIND commit(s):"
git_local --no-pager log --oneline --no-decorate "HEAD..$REMOTE" 2>/dev/null | sed 's/^/[self-update]   /' || true

if $CHECK_ONLY; then
    exit 10   # behind — distinct from 0 (up to date) for callers/scripts
fi

# ── Defer until idle: don't reboot the rig mid flash/test ─────────────────────
defer_if_busy
defer_if_checkout_broken

# Read again, now with the rig lock: a CI sync can have moved the checkout
# since LOCAL was read. This is the commit the files go back to when the
# fast-forward below is cut off.
LOCAL=$(git_local rev-parse HEAD)
# Whether tracked files have local edits (exit 1), which a fast-forward keeps.
# Anything but exit 0 counts as "has edits": then nothing is reset.
TREE_CLEAN=true
git_local diff --quiet HEAD -- 2>/dev/null || TREE_CLEAN=false
# The same for staged edits: the index against HEAD.
git_local diff --cached --quiet HEAD -- 2>/dev/null || TREE_CLEAN=false

# ── Apply ─────────────────────────────────────────────────────────────────────
# pipefail is set, so the pipeline has git's (or timeout's) exit code.
rc=0
timeout "$GIT_CHECKOUT_TIMEOUT_S" git merge --ff-only "$REMOTE" 2>&1 | sed 's/^/[self-update]   /' || rc=$?
if [[ $rc -eq 124 ]]; then
    log "fast-forward gave no answer within ${GIT_CHECKOUT_TIMEOUT_S} s and was stopped."
    # git can have written some of the new files and not moved HEAD. Put the
    # files of the old commit back while this script still holds the rig lock.
    # When that fails too, mark the checkout like a failed CI sync does: the
    # UI then refuses runs and does not restart until a sync has repaired it.
    # A reset would also remove local edits of tracked files, which the
    # fast-forward keeps: with such edits there is no reset, only the mark.
    # The same without the rig lock (see defer_if_busy): LOCAL and TREE_CLEAN
    # are then not protected against another process that changes the checkout.
    if ! $RIG_LOCK_HELD; then
        mkdir -p "$REPO_DIR/var" 2>/dev/null \
            && printf 'the fast-forward reached its time limit without the rig lock; the files can be a mix of two commits\n' > "$CHECKOUT_BROKEN" 2>/dev/null \
            || log "cannot write $CHECKOUT_BROKEN"
        log "the rig lock is not held, so the files are not reset. $CHECKOUT_BROKEN marks the checkout: the station UI refuses runs until a CI sync has repaired it."
    elif ! $TREE_CLEAN; then
        mkdir -p "$REPO_DIR/var" 2>/dev/null \
            && printf 'the fast-forward reached its time limit in a checkout with local edits; the files can be a mix of two commits\n' > "$CHECKOUT_BROKEN" 2>/dev/null \
            || log "cannot write $CHECKOUT_BROKEN"
        log "tracked files have local edits, so the files are not reset. $CHECKOUT_BROKEN marks the checkout: the station UI refuses runs until a CI sync has repaired it (that sync discards the edits)."
    elif timeout "$GIT_CHECKOUT_TIMEOUT_S" git reset -q --hard "$LOCAL" 2>&1 | sed 's/^/[self-update]   /'; then
        log "the files of $(git_local rev-parse --short HEAD 2>/dev/null || echo "$LOCAL") are restored. Not touching the service."
    else
        mkdir -p "$REPO_DIR/var" 2>/dev/null \
            && printf 'the fast-forward reached its time limit and the reset failed; the files can be a mix of two commits\n' > "$CHECKOUT_BROKEN" 2>/dev/null \
            || log "cannot write $CHECKOUT_BROKEN"
        log "could not restore the files. $CHECKOUT_BROKEN marks the checkout: the station UI refuses runs until a CI sync has repaired it."
    fi
    exit 75
elif [[ $rc -ne 0 ]]; then
    log "fast-forward failed — local checkout has diverged from origin/$BRANCH."
    log "resolve manually on the Pi (git -C $REPO_DIR status). Not touching the service."
    exit 75   # EX_TEMPFAIL — surfaces in journald without crash-looping the unit
fi
log "fast-forwarded to $(git_local rev-parse --short HEAD)"

if requirements_differ; then
    log "requirements.txt is not the one that was last installed — installing Python dependencies"
    install_or_exit
fi
fi   # BEHIND != 0

if $NO_RESTART; then
    log "updated; --no-restart given, leaving $SERVICE running the old code"
    exit 0
fi

# Ask again directly before the restart: the fetch, the fast-forward and pip
# can take minutes, and a manual control can have started since the first
# request. The restart is then left to the next run (RESTART_PENDING).
if manual_control_at_work; then
    if ! { mkdir -p "$REPO_DIR/var" 2>/dev/null && : > "$RESTART_PENDING"; } 2>/dev/null; then
        # Without the file a later run on an up-to-date checkout has nothing
        # to do, and the service would keep the old code.
        log "$MANUAL_WHY — not restarting $SERVICE now, and $RESTART_PENDING cannot be written: no later run restarts it. Restart by hand when the control has ended: sudo systemctl restart $SERVICE"
        exit 1
    fi
    log "$MANUAL_WHY — not restarting $SERVICE now; the next run restarts it"
    exit 0
fi

log "restarting $SERVICE"
rc=0
run_bounded "$SERVICE_RESTART_TIMEOUT_S" sudo -n systemctl restart "$SERVICE" 2>/dev/null || rc=$?
if [[ $rc -eq 0 ]]; then
    rm -f "$RESTART_PENDING" 2>/dev/null || true
    log "done — $SERVICE restarted on $(git_local rev-parse --short HEAD)"
elif [[ $rc -eq 124 ]]; then
    log "systemctl restart $SERVICE gave no answer within ${SERVICE_RESTART_TIMEOUT_S} s."
    log "code is updated; check the service on the Pi (systemctl status $SERVICE)."
    # The restart can still happen: systemd keeps the queued job also when
    # systemctl has ended. This script holds the rig lock until it exits, so it
    # stays here until systemd has no job for the service and the command has
    # ended. A run that started earlier could be stopped by the late restart.
    said=false
    while restart_still_possible "$RUN_BOUNDED_PID"; do
        $said || log "the rig lock stays held until systemd has no restart job for $SERVICE"
        said=true
        sleep "$LINGER_POLL_S"
    done
    exit 1
else
    log "could not restart $SERVICE (need NOPASSWD sudo for 'systemctl restart $SERVICE')."
    log "code is updated; it will run after the next manual restart/reboot."
    exit 1
fi
exit 0
}
