"""Platform-specific options for quiet background subprocesses."""

from __future__ import annotations

import subprocess
import sys


def no_window_kwargs() -> dict:
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}
