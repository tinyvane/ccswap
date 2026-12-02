"""Windows login startup and crash supervision for the installed tray app."""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path, PureWindowsPath

from ccswap.exceptions import ClaudeSwitchError

EXIT_ALREADY_RUNNING = 3
EXIT_QUIT_INCOMPLETE = 4
CHILD_SHUTDOWN_GRACE_SECONDS = 150
CREATE_SUSPENDED = 0x00000004
QUIT_EVENT_ENV = "CCSWAP_TRAY_QUIT_EVENT"
LABEL = "ccswap-tray"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
logger = logging.getLogger("ccswap.tray")


def _require_windows():
    if sys.platform != "win32":
        raise ClaudeSwitchError("The tray service is only available on Windows.")


def _paths(home=None):
    root = (home or Path.home()) / ".claude-swap-backup"
    return root / "tray.pid", root / "tray.log"


def _kernel32():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.windll.kernel32
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.GetLastError.restype = wintypes.DWORD
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateEventW.restype = wintypes.HANDLE
    kernel.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenEventW.restype = wintypes.HANDLE
    kernel.SetEvent.argtypes = [wintypes.HANDLE]
    kernel.SetEvent.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateJobObject.restype = wintypes.BOOL
    return kernel


class _Job:
    """The supervisor alone owns this non-inheritable kill-on-close handle."""
    def __init__(self):
        import ctypes
        from ctypes import wintypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                        ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BasicLimits),
                        ("IoInfo", ctypes.c_ulonglong * 6),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        self.kernel = _kernel32()
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ClaudeSwitchError("Could not create tray Job Object.")
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.close()
            raise ClaudeSwitchError("Could not configure tray Job Object.")

    def assign(self, child):
        if not self.kernel.AssignProcessToJobObject(self.handle, int(child._handle)):
            raise ClaudeSwitchError("Could not assign suspended tray child to Job Object.")

    def terminate(self):
        if not self.kernel.TerminateJobObject(self.handle, 1):
            raise ClaudeSwitchError("Could not terminate tray Job Object.")

    def close(self):
        self.kernel.CloseHandle(self.handle)


def _resume_process(child):
    import ctypes
    from ctypes import wintypes

    # Popen closes the primary thread handle; its process handle stays open.
    resume = ctypes.windll.ntdll.NtResumeProcess
    resume.argtypes = [wintypes.HANDLE]
    resume.restype = wintypes.LONG
    if resume(int(child._handle)) != 0:
        raise ClaudeSwitchError("Could not resume suspended tray child.")


def acquire_mutex(name):
    _require_windows()
    kernel = _kernel32()
    handle = kernel.CreateMutexW(None, False, name)
    if not handle:
        raise ClaudeSwitchError(f"Could not create tray mutex (Windows error {kernel.GetLastError()}).")
    if kernel.GetLastError() == 183:
        kernel.CloseHandle(handle)
        return None
    return handle


def release_mutex(handle):
    _require_windows()
    _kernel32().CloseHandle(handle)


def _guard_program(program, *, allow_source_tree=False):
    if allow_source_tree:  # Test-only escape hatch, never exposed by the CLI.
        return
    import ccswap

    package = Path(ccswap.__file__).resolve()
    installed = any(part.lower() == "site-packages" for part in package.parts)
    targets = [program[0], sys.executable, ccswap.__file__]
    targets += [str(Path(target).resolve()) for target in targets]
    # An editable import is itself sufficient evidence: an external launcher
    # can still import its code from the checkout on a removable/sync drive.
    if not installed or any(
        PureWindowsPath(target).drive.lower() == "h:" for target in targets
    ):
        raise ClaudeSwitchError(
            "Tray startup requires a non-editable installation outside the source tree and H: drive. "
            'Reinstall non-editable with: uv tool install "ccswap[menubar]" (without -e).'
        )


def resolve_gui_program(*, allow_source_tree=False):
    _require_windows()
    found = shutil.which("ccswap-tray")
    if found:
        program = [os.path.abspath(found)]  # Preserve the stable launcher, not its symlink target.
    else:
        program = [str(Path(sys.executable).absolute().with_name("pythonw.exe")),
                   "-m", "ccswap.tray_windows"]
    _guard_program(program, allow_source_tree=allow_source_tree)
    return program


def _registry_value(key):
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as opened:
            return winreg.QueryValueEx(opened, LABEL)[0]
    except FileNotFoundError:
        return None


def _identity_from_handle(kernel, handle, pid):
    """Read liveness and creation time without reopening a reusable PID."""
    import ctypes
    from ctypes import wintypes

    created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
    code = wintypes.DWORD()
    if (not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259
            or not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                          ctypes.byref(system), ctypes.byref(user))):
        return None
    record = {"pid": pid, "created": (created.dwHighDateTime << 32) | created.dwLowDateTime}
    image = ctypes.create_unicode_buffer(32768)
    size = wintypes.DWORD(len(image))
    if kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(size)):
        record["image"] = image.value
    return record


def _process_identity(pid):
    kernel = _kernel32()
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        return _identity_from_handle(kernel, handle, pid)
    finally:
        kernel.CloseHandle(handle)


def _valid_record(record):
    if not isinstance(record, dict):
        return False  # Old bare-PID files cannot establish ownership.
    pid, created = record.get("pid"), record.get("created")
    return type(pid) is int and pid > 1 and type(created) is int and created > 0


def _identity_matches(record, current):
    if not current or current["created"] != record["created"]:
        return False
    image = record.get("image")
    return not image or (isinstance(image, str) and
        PureWindowsPath(current.get("image", "")).name.lower() == PureWindowsPath(image).name.lower())


def _verified(record):
    return _valid_record(record) and _identity_matches(record, _process_identity(record["pid"]))


def _open_verified(record):
    """Return a retained handle, authorized for waiting and termination."""
    if not _valid_record(record):
        return None
    kernel = _kernel32()
    handle = kernel.OpenProcess(0x1000 | 0x0001 | 0x00100000, False, record["pid"])
    if not handle:
        return None
    try:
        if _identity_matches(record, _identity_from_handle(kernel, handle, record["pid"])):
            return handle
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    kernel.CloseHandle(handle)
    return None


def _event_name(record):
    # Tie shutdown to the verified supervisor incarnation, not a reusable PID.
    return rf"Local\ccswap-tray-stop-{record['pid']}-{record['created']}"


def _quit_event_name(record):
    return rf"Local\ccswap-tray-quit-{record['pid']}-{record['created']}"


class _NamedEvent:
    def __init__(self, name, *, open_existing=False):
        self.kernel = _kernel32()
        self.handle = (self.kernel.OpenEventW(0x00100000, False, name) if open_existing else
                       self.kernel.CreateEventW(None, True, False, name))
        if not self.handle:
            raise ClaudeSwitchError("Could not create tray shutdown event.")

    def wait(self, seconds):
        result = self.kernel.WaitForSingleObject(self.handle, int(seconds * 1000))
        if result == 0xFFFFFFFF:
            raise ClaudeSwitchError("Could not wait for tray shutdown event.")
        return result == 0

    def close(self):
        self.kernel.CloseHandle(self.handle)

    def set(self):
        if not self.kernel.SetEvent(self.handle):
            raise ClaudeSwitchError("Could not signal tray shutdown event.")


class _StopEvent(_NamedEvent):
    def __init__(self, record):
        super().__init__(_event_name(record))


def _signal_event(name):
    kernel = _kernel32()
    handle = kernel.OpenEventW(0x0002, False, name)  # EVENT_MODIFY_STATE
    if not handle:
        return False
    try:
        return bool(kernel.SetEvent(handle))
    finally:
        kernel.CloseHandle(handle)


def _signal_stop(record):
    if not _verified(record):
        return False
    return _signal_event(_event_name(record))


def _tray_running():
    handle = acquire_mutex(r"Local\ccswap-tray")
    if handle is None:
        return True
    release_mutex(handle)
    return False


def _read_pids(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_pids(path, supervisor, child=None, *, waiting=False):
    temp = path.with_suffix(".tmp")
    def record(pid):
        return pid if isinstance(pid, dict) else _process_identity(pid) if pid else None
    data = json.dumps({"supervisor": record(supervisor), "child": record(child), "waiting": waiting})
    # Retry the whole publication, including opening the temporary file.
    for attempt in range(5):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(data, encoding="utf-8")
            os.replace(temp, path)
            return
        except OSError:
            if attempt == 4:
                raise
            time.sleep(0.1)


def _stdout_log(log):
    return log.with_name("tray.stdout.log")


def _rotate_stdout(log):
    if log.exists() and log.stat().st_size > 5 * 1024 * 1024:
        try:
            log.replace(log.with_name(log.name + ".1"))
        except PermissionError:
            # A manual pythonw tray may still have stdout open on Windows.
            # Truncation is permitted by the append handles' sharing mode.
            with log.open("w", encoding="utf-8"):
                pass


def status(*, home=None):
    _require_windows()
    pid_path, log = _paths(home)
    command = _registry_value(RUN_KEY)
    approved = _registry_value(APPROVED_KEY)
    pids = _read_pids(pid_path)
    sup = pids.get("supervisor")
    child = pids.get("child")
    sup_ok, child_ok = _verified(sup), _verified(child)
    running = sup_ok or child_ok
    waiting = sup_ok and pids.get("waiting") is True
    return {"label": LABEL, "installed": command is not None, "loaded": running,
            "state": "running (manual instance, supervisor waiting)" if waiting else "running" if running else "stopped",
            "pid": sup["pid"] if sup_ok else child["pid"] if child_ok else None,
            "supervised": sup_ok, "manual_waiting": waiting,
            "was_loaded": running, "removed_plist": False,
            "registry": f"HKCU\\{RUN_KEY}\\{LABEL}", "command": command, "log": str(log),
            "startup_disabled": isinstance(approved, bytes) and approved[:1] == b"\x03"}


def install(*, home=None, allow_source_tree=False, sleep=time.sleep, clock=time.monotonic):
    _require_windows()
    import winreg

    program = resolve_gui_program(allow_source_tree=allow_source_tree)
    argv = [*program, "--supervise"]
    command = subprocess.list2cmdline(argv)
    before = status(home=home)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        winreg.SetValueEx(key, LABEL, 0, winreg.REG_SZ, command)
    if not before["supervised"]:
        pid_path, log = _paths(home)
        log.parent.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.Popen(
                argv, creationflags=(subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP |
                                     subprocess.CREATE_NO_WINDOW), close_fds=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise ClaudeSwitchError(f"Tray service failed to start. See {log} and {_stdout_log(log)}: {exc}") from exc
        # The supervisor owns its PID file. Writing it here could overwrite a
        # child PID already published by a fast-starting supervisor.
        deadline = clock() + 5
        while True:
            result = status(home=home)
            if result["supervised"]:
                break
            if proc.poll() is not None or clock() >= deadline:
                raise ClaudeSwitchError(f"Tray service failed to start. See {log} and {_stdout_log(log)}.")
            sleep(0.1)
    else:
        result = status(home=home)
    result["was_loaded"] = before["loaded"]
    return result


def uninstall(*, home=None):
    _require_windows()
    import winreg

    before = status(home=home)
    removed = False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, LABEL)
            removed = True
    except FileNotFoundError:
        pass
    pid_path, _ = _paths(home)
    pids = _read_pids(pid_path)
    sup = pids.get("supervisor")
    kernel = _kernel32()
    retained = _open_verified(sup)
    if retained:
        try:
            _signal_event(_event_name(sup))
            _wait_or_terminate(kernel, retained, CHILD_SHUTDOWN_GRACE_SECONDS + 15)
        finally:
            kernel.CloseHandle(retained)
    else:
        # Old/stale supervisor records can still identify the orphan's quit
        # event. Only the independently verified child handle permits a kill.
        retained = _open_verified(pids.get("child"))
        if retained:
            try:
                if _valid_record(sup):
                    _signal_event(_quit_event_name(sup))
                _wait_or_terminate(kernel, retained, CHILD_SHUTDOWN_GRACE_SECONDS + 15)
            finally:
                kernel.CloseHandle(retained)
    pid_path.unlink(missing_ok=True)
    result = status(home=home)
    result.update(was_loaded=before["loaded"], removed_plist=removed)
    return result


def _wait_or_terminate(kernel, handle, seconds):
    result = kernel.WaitForSingleObject(handle, int(seconds * 1000))
    if result == 0:  # The retained process object has exited, even if its PID is reused.
        return
    if result != 258:  # WAIT_TIMEOUT
        raise ClaudeSwitchError("Could not wait for tray process shutdown.")
    if not kernel.TerminateProcess(handle, 1):
        raise ClaudeSwitchError("Could not terminate verified tray process.")
    if kernel.WaitForSingleObject(handle, 5000) != 0:
        raise ClaudeSwitchError("Tray process did not exit after termination.")


def _stop_child(child, quit_event, job):
    quit_event.set()
    try:
        child.wait(timeout=CHILD_SHUTDOWN_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        logger.warning("Tray child exceeded shutdown grace period; terminating Job Object")
        job.terminate()
        child.wait()


def _crash_alert():
    import ctypes

    ctypes.windll.user32.MessageBoxW(
        None, "ccswap tray stopped after repeated crashes. See ~/.claude-swap-backup/tray.log and tray.stdout.log.",
        "ccswap", 0x30 | 0x10000 | 0x40000,
    )


def supervise(child_argv, *, popen=None, sleep=None, clock=time.monotonic, home=None):
    _require_windows()
    handle = acquire_mutex(r"Local\ccswap-tray-supervisor")
    if handle is None:
        logger.info("Tray supervisor is already running")
        return 0
    popen = popen or subprocess.Popen
    pid_path, log = _paths(home)
    crashes = []
    stop = quit_event = job = None
    log_handler = log_stream = None
    old_level = logger.level

    def wait_stop(seconds):
        if sleep is not None:  # Deterministic backoff hook for tests.
            sleep(seconds)
            return stop.wait(0)
        return stop.wait(seconds)

    try:
        identity = _process_identity(os.getpid())
        if not identity:
            raise ClaudeSwitchError("Could not verify tray supervisor identity.")
        stop = _StopEvent(identity)
        quit_name = _quit_event_name(identity)
        quit_event = _NamedEvent(quit_name)
        job = _Job()
        log.parent.mkdir(parents=True, exist_ok=True)
        stdout_log = _stdout_log(log)
        _rotate_stdout(stdout_log)
        log_stream = stdout_log.open("a", encoding="utf-8", buffering=1)
        log_handler = logging.StreamHandler(log_stream)
        log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(log_handler)
        logger.setLevel(logging.INFO)
        waiting = _tray_running()
        # Readiness acknowledges a live, verified supervisor with a stop event.
        _write_pids(pid_path, identity, waiting=waiting)
        while not stop.wait(0):
            if waiting:
                logger.info("Manual tray is already running; supervisor waiting for handover")
                while _tray_running():
                    if wait_stop(5):
                        return 0
                waiting = False
                _write_pids(pid_path, identity)
            if stop.wait(0):
                return 0
            with stdout_log.open("a", encoding="utf-8") as stream:
                try:
                    child = popen(child_argv, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream,
                                  creationflags=CREATE_SUSPENDED | subprocess.CREATE_NO_WINDOW,
                                  env={**os.environ, QUIT_EVENT_ENV: quit_name})
                except OSError:
                    logger.exception("Could not start tray child")
                    code = 1
                else:
                    try:
                        job.assign(child)
                        _resume_process(child)
                    except Exception:
                        # Still suspended: no descendant can escape before assignment.
                        child.kill()
                        child.wait()
                        logger.exception("Could not assign/resume tray child")
                        code = 1
                    else:
                        child_identity = _process_identity(child.pid)
                        try:
                            _write_pids(pid_path, identity, child_identity)
                        except OSError:
                            logger.exception("Could not publish tray child identity")
                            _stop_child(child, quit_event, job)
                            return 1
                        while True:
                            if stop.wait(0):
                                _stop_child(child, quit_event, job)
                                return 0
                            try:
                                code = child.wait(timeout=0.2)
                                break
                            except subprocess.TimeoutExpired:
                                pass
            waiting = code == EXIT_ALREADY_RUNNING
            _write_pids(pid_path, identity, waiting=waiting)
            if code == 0:
                return 0
            if code == EXIT_QUIT_INCOMPLETE:
                logger.warning("Tray exited after user quit with incomplete drain; not restarting")
                return code
            if waiting:
                continue  # Neither a clean quit nor a crash.
            now = clock()
            crashes = [stamp for stamp in crashes if now - stamp < 300]
            crashes.append(now)
            logger.error("Tray child exited with code %s", code)
            if len(crashes) > 5:
                logger.error("Giving up after more than five tray crashes in five minutes")
                _crash_alert()
                return 1
            if wait_stop(min(2 ** len(crashes), 60)):
                return 0
        return 0
    except Exception:
        logger.exception("Tray supervisor failed")
        raise
    finally:
        # Close ownership first: even PID/log cleanup errors cannot orphan a tree.
        if job is not None:
            job.close()
        for path in (pid_path, pid_path.with_suffix(".tmp")):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.exception("Could not remove tray PID file %s", path)
        if log_handler is not None:
            logger.removeHandler(log_handler)
            log_handler.close()
            log_stream.close()
            logger.setLevel(old_level)
        if stop is not None:
            stop.close()
        if quit_event is not None:
            quit_event.close()
        release_mutex(handle)
