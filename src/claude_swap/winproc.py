"""Subprocess flags for background Windows work; import-safe elsewhere."""
import subprocess
import sys


def no_window_kwargs() -> dict:
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
