"""Whether there is a person at a console to answer ``input()``."""
from __future__ import annotations

import sys


def is_interactive(stream=None) -> bool:
    """True when ``stream`` (default: stdin) is a console someone can type into.

    ``isatty()`` alone isn't enough on Windows: the NUL device (what the Manager gives the
    commands it runs, and what ``< NUL`` gives) also claims to be a TTY. A real console
    handle is the one Windows reports a console mode for.
    """
    stream = sys.stdin if stream is None else stream
    try:
        if stream is None or not stream.isatty():
            return False
    except (AttributeError, ValueError):  # closed or not a stream
        return False
    if sys.platform != "win32":
        return True
    try:
        fd = stream.fileno()
    except (OSError, ValueError, AttributeError):
        return True  # not backed by a file handle (e.g. a stand-in stream): trust isatty()
    import ctypes
    import msvcrt

    try:
        handle = msvcrt.get_osfhandle(fd)
    except OSError:
        return False
    mode = ctypes.c_uint32()
    return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
