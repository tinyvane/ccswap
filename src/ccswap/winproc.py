"""Platform-specific options for quiet background subprocesses."""

from __future__ import annotations

import subprocess
import sys


def no_window_kwargs() -> dict:
    if sys.platform == "win32":
        # The constant exists only in Windows builds of Python; tests fake win32 elsewhere.
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}
