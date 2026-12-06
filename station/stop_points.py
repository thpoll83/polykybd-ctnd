"""Sections that a "Stop run" of the UI must not cut.

The UI stops a run at a log line (station/ui/app.py, _stop_point()). A log
line inside the restore code of a test would then skip the rest of that
restore, and the keyboard would keep a test setting in EEPROM. Code that puts
the rig back wraps itself in ``with stop_points.held():``. The stop request
stays set and is delivered at the first log line after the section.

Outside the UI (CI, the command line) this module has no effect.
"""
import threading
from contextlib import contextmanager

_local = threading.local()


@contextmanager
def held():
    """No stop is delivered to this thread inside the block. Can be nested."""
    _local.depth = getattr(_local, "depth", 0) + 1
    try:
        yield
    finally:
        _local.depth -= 1


def is_held() -> bool:
    """True when the calling thread is inside a held() block."""
    return getattr(_local, "depth", 0) > 0
