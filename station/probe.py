# SPDX-License-Identifier: GPL-2.0-only
"""Load an ad-hoc HIL *probe* committed on the firmware branch.

A probe answers a one-off question on the rig ("flash this build, send these
commands, show what the firmware printed"). It is a Python file in the firmware
repo under ``keyboards/polykybd/dev/tools/hil_probes/``, on the branch it
investigates::

    NAME = "what this is looking for"      # optional, defaults to the filename
    MIN_PROTOCOL = 15                      # optional, same gate keys as a test
    NEEDS_CONSOLE = True                   # optional

    def probe(raw, log):
        reply = raw.send(bytes([0x50, 0x06]))
        log(f"GET_ID -> {reply!r}")
        return reply is not None

:func:`load_probe` turns it into a suite test dict, so it uses the runner's
flash, readiness gates, console tap, capability gates and reporting.

⚠️ **The containment check below is not a security boundary.** CI has already
run code from the firmware checkout before this point. The fork gate in
``qmk-test.yml`` (HIL-2 in ``docs/SECURITY_AUDIT.md``) keeps untrusted branches
off the rig. This check only stops a mistyped path importing an unrelated module.
"""

import importlib.util
import os
import sys
from typing import Callable, Optional

# Where a probe must live, relative to the firmware checkout root. The firmware moved
# tools/ to dev/tools/ in 2026-11; the rig flashes branches of either age, so the
# older place is tried when the current one does not exist.
PROBE_SUBDIR = os.path.join("keyboards", "polykybd", "dev", "tools", "hil_probes")
PROBE_SUBDIRS = (PROBE_SUBDIR, os.path.join("keyboards", "polykybd", "tools", "hil_probes"))


class ProbeError(Exception):
    """A probe could not be located or does not present the expected shape."""


def probe_root(firmware_dir: str) -> str:
    """Absolute path of the directory probes are read from: the first of
    :data:`PROBE_SUBDIRS` that exists in ``firmware_dir``, else the current one."""
    for sub in PROBE_SUBDIRS:
        path = os.path.realpath(os.path.join(firmware_dir, sub))
        if os.path.isdir(path):
            return path
    return os.path.realpath(os.path.join(firmware_dir, PROBE_SUBDIR))


def resolve_probe(name: str, firmware_dir: str) -> str:
    """Resolve ``name`` to a probe file inside ``firmware_dir``.

    ``name`` may be a bare probe name (``fw_apply``), a filename
    (``fw_apply.py``) or a path relative to the checkout. It must resolve inside
    :func:`probe_root`; ``..``, absolute paths elsewhere and outward symlinks are
    refused.
    """
    if not name:
        raise ProbeError("no probe name given")
    root = probe_root(firmware_dir)
    if not os.path.isdir(root):
        raise ProbeError(f"no probe directory at {root} — is --firmware-dir right?")

    candidate = name if name.endswith(".py") else name + ".py"
    # A path relative to the checkout root is accepted too, so a caller can paste
    # the path as it appears in the repo.
    if os.path.isabs(candidate):
        target = candidate
    elif any(candidate.replace("\\", "/").startswith(sub.replace("\\", "/"))
             for sub in PROBE_SUBDIRS):
        target = os.path.join(firmware_dir, candidate)
        # The containment check below uses the folder the path names, so a path
        # into the older folder also resolves when both folders exist.
        for sub in PROBE_SUBDIRS:
            if candidate.replace("\\", "/").startswith(sub.replace("\\", "/")):
                root = os.path.realpath(os.path.join(firmware_dir, sub))
                break
        if not os.path.isdir(root):
            raise ProbeError(f"no probe directory at {root} — is the path right?")
    else:
        target = os.path.join(root, candidate)

    # realpath BEFORE the containment test, so a symlink cannot escape it.
    target = os.path.realpath(target)
    if target != root and not target.startswith(root + os.sep):
        raise ProbeError(f"probe {name!r} resolves outside {root} — refusing")
    if not os.path.isfile(target):
        avail = sorted(f[:-3] for f in os.listdir(root)
                       if f.endswith(".py") and not f.startswith("_"))
        raise ProbeError(f"no probe {name!r} in {root} "
                         f"(available: {', '.join(avail) or 'none'})")
    return target


def load_probe(path: str, log: Optional[Callable[[str], None]] = None) -> dict:
    """Import the probe at ``path`` and return it as a suite test dict.

    Raises :class:`ProbeError` when the module has no ``probe`` callable, rather
    than letting the runner start a flash for a probe that cannot run.
    """
    stem = os.path.splitext(os.path.basename(path))[0]
    spec = importlib.util.spec_from_file_location(f"hil_probe_{stem}", path)
    if spec is None or spec.loader is None:
        raise ProbeError(f"cannot import a probe from {path}")
    module = importlib.util.module_from_spec(spec)
    # ⚠️ Register BEFORE exec_module, and unregister if it raises (the importlib
    # idiom). Code that looks up its own module in sys.modules during import
    # (`from __future__ import annotations` + @dataclass, pickling) fails
    # otherwise, at LOAD time, before the flash.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:                       # noqa: BLE001 - reported, not swallowed
        sys.modules.pop(spec.name, None)
        raise ProbeError(f"probe {stem!r} failed to import: {exc}") from exc

    fn = getattr(module, "probe", None)
    if not callable(fn):
        raise ProbeError(f"probe {stem!r} defines no probe(raw, log) function")

    test = {"name": getattr(module, "NAME", None) or f"probe: {stem}", "fn": fn}
    # Reuse the suite's own gate keys, so a probe for an unreleased command SKIPs
    # on an older board instead of failing and reading as a firmware fault.
    for attr, key in (("MIN_PROTOCOL", "min_protocol"),
                      ("MIN_FW", "min_fw"),
                      ("NEEDS_CONSOLE", "needs_console"),
                      ("XFAIL", "xfail")):
        value = getattr(module, attr, None)
        if value is not None:
            test[key] = value
    if log:
        log(f"[runner] loaded probe {stem!r} from {path}")
    return test
