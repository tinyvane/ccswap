import json
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ccswap import windows_service as service
from ccswap.exceptions import ClaudeSwitchError


@pytest.fixture
def win(monkeypatch, tmp_path):
    values = {}

    @contextmanager
    def open_key(root, path, *args):
        yield path

    def query(key, name):
        if (key, name) not in values:
            raise FileNotFoundError
        return values[key, name], 1

    def delete(key, name):
        if (key, name) not in values:
            raise FileNotFoundError
        del values[key, name]

    fake = SimpleNamespace(HKEY_CURRENT_USER=1, REG_SZ=1, KEY_SET_VALUE=2,
        OpenKey=open_key, CreateKey=open_key, QueryValueEx=query, DeleteValue=delete,
        SetValueEx=lambda key, name, reserved, kind, value: values.__setitem__((key, name), value))
    monkeypatch.setitem(sys.modules, 'winreg', fake)
    monkeypatch.setattr(sys, 'platform', 'win32')
    for name, value in [('CREATE_NO_WINDOW', 0x08000000), ('DETACHED_PROCESS', 8), ('CREATE_NEW_PROCESS_GROUP', 512)]:
        monkeypatch.setattr(subprocess, name, value, raising=False)
    monkeypatch.setattr(service, '_process_identity', lambda pid: {'pid': pid, 'created': pid * 10, 'image': 'tray.exe'})
    monkeypatch.setattr(service, '_StopEvent', lambda record: SimpleNamespace(wait=lambda seconds: False, close=Mock()))
    monkeypatch.setattr(service, '_signal_event', Mock(return_value=True))
    monkeypatch.setattr(service, '_NamedEvent', Mock(return_value=Mock()))
    monkeypatch.setattr(service, '_Job', Mock(return_value=Mock()))
    monkeypatch.setattr(service, '_resume_process', Mock())
    terminated = set()
    kernel = SimpleNamespace(
        OpenProcess=Mock(side_effect=lambda access, inherit, pid: pid + 10000),
        CloseHandle=Mock(),
        WaitForSingleObject=Mock(side_effect=lambda handle, ms: 0 if handle in terminated else 258),
        TerminateProcess=Mock(side_effect=lambda handle, code: terminated.add(handle) or True),
    )
    monkeypatch.setattr(service, '_kernel32', lambda: kernel)
    monkeypatch.setattr(service, '_identity_from_handle',
                        lambda kernel, handle, pid: service._process_identity(pid))
    monkeypatch.setattr(service, '_tray_running', lambda: False)
    monkeypatch.setattr(service, 'acquire_mutex', Mock(return_value=42))
    monkeypatch.setattr(service, 'release_mutex', Mock())
    return values


def test_install_quotes_spaced_path_and_starts_detached(win, monkeypatch, tmp_path):
    program = [str(tmp_path / 'tool space' / 'ccswap-tray.exe')]
    monkeypatch.setattr(service, 'resolve_gui_program', lambda **kw: program)
    def start(*args, **kwargs):
        service._write_pids(service._paths(tmp_path)[0], 321)
        return SimpleNamespace(pid=321, poll=lambda: None)
    popen = Mock(side_effect=start)
    monkeypatch.setattr(service.subprocess, 'Popen', popen)
    result = service.install(home=tmp_path)
    assert win[service.RUN_KEY, service.LABEL] == subprocess.list2cmdline([*program, '--supervise'])
    assert result['loaded'] and result['pid'] == 321
    assert result['log'] == str(tmp_path / '.claude-swap-backup' / 'tray.log')
    assert popen.call_args.args[0] == [*program, '--supervise']
    assert popen.call_args.kwargs['close_fds'] is True
    assert popen.call_args.kwargs['creationflags'] == (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW)


def test_install_no_double_start(win, monkeypatch, tmp_path):
    monkeypatch.setattr(service, 'resolve_gui_program', lambda **kw: ['C:/tools/ccswap-tray.exe'])
    service._write_pids(service._paths(tmp_path)[0], 100, 200)
    popen = Mock()
    monkeypatch.setattr(service.subprocess, 'Popen', popen)
    result = service.install(home=tmp_path)
    assert result['was_loaded'] and result['loaded']
    popen.assert_not_called()


def test_uninstall_missing_and_existing(win, monkeypatch, tmp_path):
    run = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(service.subprocess, 'run', run)
    assert service.uninstall(home=tmp_path)['removed_plist'] is False
    run.assert_not_called()
    win[service.RUN_KEY, service.LABEL] = 'command'
    pid_path = service._paths(tmp_path)[0]
    service._write_pids(pid_path, 100, 200)
    result = service.uninstall(home=tmp_path)
    assert result['was_loaded'] and result['removed_plist']
    assert not result['installed'] and not result['loaded'] and not pid_path.exists()
    run.assert_not_called()
    service._kernel32().TerminateProcess.assert_called_once_with(10100, 1)


def test_startup_approved_disabled(win, tmp_path):
    win[service.APPROVED_KEY, service.LABEL] = b'\x03' + bytes(11)
    assert service.status(home=tmp_path)['startup_disabled'] is True
    win[service.APPROVED_KEY, service.LABEL] = b'\x02' + bytes(11)
    assert service.status(home=tmp_path)['startup_disabled'] is False


def test_supervise_restarts_then_clean_exit(win, tmp_path):
    codes = iter([1, 1, 0])
    observed = []

    def wait(**kwargs):
        observed.append(json.loads(service._paths(tmp_path)[0].read_text()))
        return next(codes)

    popen = Mock(side_effect=lambda *a, **kw: SimpleNamespace(pid=999, wait=wait))
    sleep = Mock()
    assert service.supervise(['tray.exe'], popen=popen, sleep=sleep, clock=lambda: 0, home=tmp_path) == 0
    assert popen.call_count == 3
    assert [c.args[0] for c in sleep.call_args_list] == [2, 4]
    assert all(p['child']['pid'] == 999 and p['child']['created'] == 9990 and p['supervisor']['pid'] > 1 for p in observed)
    assert not service._paths(tmp_path)[0].exists()
    service.release_mutex.assert_called_once_with(42)


def test_supervise_crash_cap(win, monkeypatch, tmp_path):
    popen = Mock(return_value=SimpleNamespace(pid=999, wait=lambda **kw: 1))
    sleep, alert = Mock(), Mock()
    monkeypatch.setattr(service, '_crash_alert', alert)
    result = service.supervise(['tray.exe'], popen=popen, sleep=sleep, clock=lambda: 0, home=tmp_path)
    assert result == 1 and popen.call_count == 6
    assert [c.args[0] for c in sleep.call_args_list] == [2, 4, 8, 16, 32]
    alert.assert_called_once_with()


def test_supervisor_mutex_taken_does_not_spawn(win, monkeypatch, tmp_path):
    monkeypatch.setattr(service, 'acquire_mutex', lambda name: None)
    popen = Mock()
    assert service.supervise(['tray.exe'], popen=popen, home=tmp_path) == 0
    popen.assert_not_called()


@pytest.mark.parametrize('name,args', [('install', ()), ('uninstall', ()), ('status', ()),
                                       ('resolve_gui_program', ()), ('supervise', ([],))])
def test_non_windows_refuses(monkeypatch, name, args):
    monkeypatch.setattr(sys, 'platform', 'linux')
    with pytest.raises(ClaudeSwitchError, match='Windows'):
        getattr(service, name)(*args)


def test_resolve_fallback(win, monkeypatch, tmp_path):
    monkeypatch.setattr(service.shutil, 'which', lambda name: None)
    monkeypatch.setattr(sys, 'executable', str(tmp_path / 'python.exe'))
    assert service.resolve_gui_program(allow_source_tree=True) == [
        str(tmp_path / 'pythonw.exe'), '-m', 'ccswap.tray_windows']


def test_resolve_preserves_launcher(win, monkeypatch, tmp_path):
    launcher = str(tmp_path / 'tool space' / 'ccswap-tray.exe')
    monkeypatch.setattr(service.shutil, 'which', lambda name: launcher)
    assert service.resolve_gui_program(allow_source_tree=True) == [launcher]


def test_editable_guard_prevents_registry_write(win, monkeypatch, tmp_path):
    import ccswap
    monkeypatch.setattr(ccswap, '__file__', str(tmp_path / 'checkout' / 'src' / 'ccswap' / '__init__.py'))
    monkeypatch.setattr(service.shutil, 'which', lambda name: str(tmp_path / 'ccswap-tray.exe'))
    popen = Mock()
    monkeypatch.setattr(service.subprocess, 'Popen', popen)
    with pytest.raises(ClaudeSwitchError, match='non-editable'):
        service.install(home=tmp_path)
    assert not win
    popen.assert_not_called()


@pytest.mark.parametrize('on_h', ['runtime', 'launcher', 'package'])
def test_installed_guard_rejects_h_drive(win, monkeypatch, on_h):
    import ccswap
    import ntpath
    package = ('H:' if on_h == 'package' else 'C:') + '/tools/Lib/site-packages/ccswap/__init__.py'
    launcher = ('H:' if on_h == 'launcher' else 'C:') + '/Users/test/.local/bin/ccswap-tray.exe'
    runtime = ('H:' if on_h == 'runtime' else 'C:') + '/tools/Scripts/python.exe'
    monkeypatch.setattr(ccswap, '__file__', package)
    # A POSIX abspath would prepend the working directory to H:/... .
    monkeypatch.setattr(service, 'os', SimpleNamespace(path=ntpath))
    monkeypatch.setattr(service.shutil, 'which', lambda name: launcher)
    monkeypatch.setattr(sys, 'executable', runtime)
    with pytest.raises(ClaudeSwitchError, match='H:'):
        service.resolve_gui_program()


def test_installed_tool_environment_allowed(win, monkeypatch, tmp_path):
    import ccswap
    monkeypatch.setattr(ccswap, '__file__', str(tmp_path / 'Lib' / 'site-packages' / 'ccswap' / '__init__.py'))
    launcher = str(tmp_path / 'local' / 'bin' / 'ccswap-tray.exe')
    monkeypatch.setattr(service.shutil, 'which', lambda name: launcher)
    monkeypatch.setattr(sys, 'executable', str(tmp_path / 'Scripts' / 'python.exe'))
    assert service.resolve_gui_program() == [launcher]


@pytest.mark.parametrize('record', [100, {'pid': 100, 'created': 999},
    {'pid': 100, 'created': 1000, 'image': 'other.exe'}, {'pid': True, 'created': 10}])
def test_unverified_pid_never_running_or_killed(win, monkeypatch, tmp_path, record):
    path = service._paths(tmp_path)[0]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'supervisor': record, 'child': record}))
    run, signal = Mock(), Mock()
    monkeypatch.setattr(service.subprocess, 'run', run)
    monkeypatch.setattr(service, '_signal_event', signal)
    assert not service.status(home=tmp_path)['loaded']
    service.uninstall(home=tmp_path)
    run.assert_not_called()
    signal.assert_not_called()


def test_verified_image_basename_case_insensitive(win):
    assert service._verified({'pid': 100, 'created': 1000, 'image': 'C:/Tools/TRAY.EXE'})


def test_dead_process_not_running(win, monkeypatch, tmp_path):
    service._write_pids(service._paths(tmp_path)[0], 100, 200)
    monkeypatch.setattr(service, '_process_identity', lambda pid: None)
    assert not service.status(home=tmp_path)['loaded']


def test_graceful_uninstall_does_not_taskkill(win, monkeypatch, tmp_path):
    service._write_pids(service._paths(tmp_path)[0], 100, 200)
    kernel = service._kernel32()
    kernel.WaitForSingleObject.side_effect = None
    kernel.WaitForSingleObject.return_value = 0
    run = Mock()
    monkeypatch.setattr(service.subprocess, 'run', run)
    assert service.uninstall(home=tmp_path)['was_loaded']
    service._signal_event.assert_called_once_with(r'Local\ccswap-tray-stop-100-1000')
    kernel.WaitForSingleObject.assert_called_once_with(10100, (service.CHILD_SHUTDOWN_GRACE_SECONDS + 15) * 1000)
    kernel.TerminateProcess.assert_not_called()
    kernel.CloseHandle.assert_called_once_with(10100)
    run.assert_not_called()


def test_pid_reused_during_wait_retains_original_handle(win, monkeypatch, tmp_path):
    service._write_pids(service._paths(tmp_path)[0], 100)
    kernel = service._kernel32()
    def wait(handle, ms):
        # The original process has exited; the replacement PID must not be opened.
        monkeypatch.setattr(service, '_process_identity', lambda pid: {'pid': pid, 'created': 9999})
        return 0
    kernel.WaitForSingleObject.side_effect = wait
    service.uninstall(home=tmp_path)
    kernel.OpenProcess.assert_called_once_with(0x101001, False, 100)
    kernel.TerminateProcess.assert_not_called()
    kernel.CloseHandle.assert_called_once_with(10100)


def test_verified_supervisor_forced_only_after_grace_period(win, monkeypatch, tmp_path):
    service._write_pids(service._paths(tmp_path)[0], 100)
    kernel = service._kernel32()
    order = []
    def identity(kernel, handle, pid):
        order.append(('verify', handle))
        return {'pid': pid, 'created': 1000, 'image': 'tray.exe'}
    monkeypatch.setattr(service, '_identity_from_handle', identity)
    def wait(handle, ms):
        order.append(('wait', handle, ms))
        return 258 if ms == (service.CHILD_SHUTDOWN_GRACE_SECONDS + 15) * 1000 else 0
    kernel.WaitForSingleObject.side_effect = wait
    kernel.TerminateProcess.side_effect = lambda handle, code: order.append(('kill', handle)) or True
    run = Mock()
    monkeypatch.setattr(service.subprocess, 'run', run)
    service.uninstall(home=tmp_path)
    assert order == [('verify', 10100), ('wait', 10100, (service.CHILD_SHUTDOWN_GRACE_SECONDS + 15) * 1000),
                     ('kill', 10100), ('wait', 10100, 5000)]
    kernel.OpenProcess.assert_called_once_with(0x101001, False, 100)
    kernel.CloseHandle.assert_called_once_with(10100)
    run.assert_not_called()


def test_install_rejects_missing_ack(win, monkeypatch, tmp_path):
    monkeypatch.setattr(service, 'resolve_gui_program', lambda **kw: ['tray.exe'])
    monkeypatch.setattr(service.subprocess, 'Popen', Mock(return_value=SimpleNamespace(pid=123, poll=lambda: None)))
    clock = iter([0, 0, 5])
    with pytest.raises(ClaudeSwitchError, match='failed to start.*tray.log.*tray.stdout.log'):
        service.install(home=tmp_path, sleep=lambda seconds: None, clock=lambda: next(clock))
    assert not service.status(home=tmp_path)['loaded']


def test_install_replaces_stale_pid_and_reports_manual_ack(win, monkeypatch, tmp_path):
    path = service._paths(tmp_path)[0]
    service._write_pids(path, {'pid': 100, 'created': 9999})
    monkeypatch.setattr(service, 'resolve_gui_program', lambda **kw: ['tray.exe'])
    def start(*args, **kwargs):
        service._write_pids(path, 321, waiting=True)
        return SimpleNamespace(pid=321, poll=lambda: None)
    popen = Mock(side_effect=start)
    monkeypatch.setattr(service.subprocess, 'Popen', popen)
    result = service.install(home=tmp_path)
    assert result['state'] == 'running (manual instance, supervisor waiting)'
    assert result['manual_waiting'] and not result['was_loaded']
    popen.assert_called_once()


def test_supervisor_code_three_waits_then_hands_over(win, monkeypatch, tmp_path):
    # A manual instance can win the mutex after the supervisor's initial probe.
    running = iter([False, True, False])
    monkeypatch.setattr(service, '_tray_running', lambda: next(running))
    codes = iter([service.EXIT_ALREADY_RUNNING, 0])
    popen = Mock(side_effect=lambda *a, **kw: SimpleNamespace(pid=999, wait=lambda **kw: next(codes)))
    def sleep(seconds):
        assert seconds == 5
        assert service.status(home=tmp_path)['manual_waiting']
    alert = Mock()
    monkeypatch.setattr(service, '_crash_alert', alert)
    assert service.supervise(['tray.exe'], popen=popen, sleep=sleep, home=tmp_path) == 0
    assert popen.call_count == 2
    alert.assert_not_called()


def test_waiting_manual_supervisor_honors_stop(win, monkeypatch, tmp_path):
    monkeypatch.setattr(service, '_tray_running', lambda: True)
    stop = SimpleNamespace(wait=lambda seconds: seconds == 5, close=Mock())
    monkeypatch.setattr(service, '_StopEvent', lambda identity: stop)
    popen = Mock()
    assert service.supervise(['tray.exe'], popen=popen, home=tmp_path) == 0
    popen.assert_not_called()
    stop.close.assert_called_once()
    assert not service._paths(tmp_path)[0].exists()


def test_stop_terminates_owned_child(win, monkeypatch, tmp_path):
    stopped = False
    child = Mock(pid=999)
    run = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(service.subprocess, 'run', run)
    def start(*args, **kwargs):
        nonlocal stopped
        stopped = True
        return child
    monkeypatch.setattr(service, '_StopEvent', lambda identity: SimpleNamespace(wait=lambda seconds: stopped, close=Mock()))
    assert service.supervise(['tray.exe'], popen=start, home=tmp_path) == 0
    child.terminate.assert_not_called()
    run.assert_not_called()
    service._NamedEvent.return_value.set.assert_called_once_with()
    service._Job.return_value.terminate.assert_not_called()
    child.wait.assert_called_once_with(timeout=service.CHILD_SHUTDOWN_GRACE_SECONDS)


def test_stop_interrupts_crash_backoff(win, monkeypatch, tmp_path):
    monkeypatch.setattr(service, '_StopEvent', lambda identity: SimpleNamespace(wait=lambda seconds: seconds == 2, close=Mock()))
    popen = Mock(return_value=SimpleNamespace(pid=999, wait=lambda **kw: 1))
    assert service.supervise(['tray.exe'], popen=popen, home=tmp_path) == 0
    popen.assert_called_once()


def test_supervisor_rotates_stdout_separately(win, tmp_path):
    pid_path, log = service._paths(tmp_path)
    log.parent.mkdir(parents=True)
    log.write_text('child application log')
    stdout = service._stdout_log(log)
    stdout.write_bytes(b'x' * (5 * 1024 * 1024 + 1))
    popen = Mock(return_value=SimpleNamespace(pid=999, wait=lambda **kw: 0))
    assert service.supervise(['tray.exe'], popen=popen, home=tmp_path) == 0
    assert stdout.with_name('tray.stdout.log.1').stat().st_size == 5 * 1024 * 1024 + 1
    assert popen.call_args.kwargs['stdout'].name == str(stdout)
    assert popen.call_args.kwargs['stdout'] is popen.call_args.kwargs['stderr']
    assert log.read_text() == 'child application log'


def test_process_identity_uses_creation_time_and_closes_handle(monkeypatch):
    import ctypes
    from ctypes import wintypes
    def times(handle, created, *rest):
        value = ctypes.cast(created, ctypes.POINTER(wintypes.FILETIME)).contents
        value.dwHighDateTime, value.dwLowDateTime = 2, 42
        return True
    def exit_code(handle, code):
        ctypes.cast(code, ctypes.POINTER(wintypes.DWORD)).contents.value = 259
        return True
    def image(handle, flags, buffer, size):
        buffer.value = 'C:/Tools/pythonw.exe'
        return True
    kernel = SimpleNamespace(OpenProcess=Mock(return_value=123), CloseHandle=Mock(),
        GetProcessTimes=times, GetExitCodeProcess=exit_code, QueryFullProcessImageNameW=image)
    monkeypatch.setattr(service, '_kernel32', lambda: kernel)
    assert service._process_identity(100) == {'pid': 100, 'created': (2 << 32) | 42, 'image': 'C:/Tools/pythonw.exe'}
    kernel.OpenProcess.assert_called_once_with(0x1000, False, 100)
    kernel.CloseHandle.assert_called_once_with(123)


def test_stop_event_is_bound_to_verified_identity(monkeypatch):
    monkeypatch.setattr(service, '_process_identity', lambda pid: {'pid': pid, 'created': 1000})
    record = {'pid': 100, 'created': 1000}
    kernel = SimpleNamespace(CreateEventW=Mock(return_value=123), OpenEventW=Mock(return_value=456),
        SetEvent=Mock(return_value=True), WaitForSingleObject=Mock(return_value=0), CloseHandle=Mock())
    monkeypatch.setattr(service, '_kernel32', lambda: kernel)
    stop = service._StopEvent(record)
    assert stop.wait(5)
    stop.close()
    assert service._event_name(record) == r'Local\ccswap-tray-stop-100-1000'
    kernel.CreateEventW.assert_called_once_with(None, True, False, service._event_name(record))
    kernel.WaitForSingleObject.assert_called_once_with(123, 5000)
    kernel.CloseHandle.assert_called_once_with(123)


def test_signal_stop_requires_matching_identity(monkeypatch):
    identity = {'pid': 100, 'created': 1000}
    monkeypatch.setattr(service, '_process_identity', lambda pid: identity)
    kernel = SimpleNamespace(OpenEventW=Mock(return_value=123), SetEvent=Mock(return_value=True), CloseHandle=Mock())
    monkeypatch.setattr(service, '_kernel32', lambda: kernel)
    assert not service._signal_stop({'pid': 100, 'created': 2000})
    kernel.OpenEventW.assert_not_called()
    assert service._signal_stop(identity)
    kernel.OpenEventW.assert_called_once_with(0x0002, False, service._event_name(identity))
    kernel.SetEvent.assert_called_once_with(123)
    kernel.CloseHandle.assert_called_once_with(123)


def test_stdout_rotation_truncates_when_manual_tray_holds_file(win, monkeypatch, tmp_path):
    log = tmp_path / 'tray.stdout.log'
    log.write_bytes(b'x' * (5 * 1024 * 1024 + 1))
    monkeypatch.setattr(Path, 'replace', Mock(side_effect=PermissionError('open handle')))
    service._rotate_stdout(log)
    assert log.stat().st_size == 0


def test_install_spawn_error_reports_log_path(win, monkeypatch, tmp_path):
    monkeypatch.setattr(service, 'resolve_gui_program', lambda **kw: ['missing.exe'])
    monkeypatch.setattr(service.subprocess, 'Popen', Mock(side_effect=FileNotFoundError('missing')))
    with pytest.raises(ClaudeSwitchError, match='failed to start.*tray.log.*tray.stdout.log'):
        service.install(home=tmp_path)


@pytest.mark.parametrize('timeout', [False, True])
def test_cooperative_stop_waits_before_job_force(win, monkeypatch, tmp_path, timeout):
    order = []
    stop = Mock(wait=Mock(return_value=False))
    monkeypatch.setattr(service, '_StopEvent', lambda record: stop)
    quit_event = service._NamedEvent.return_value
    quit_event.set.side_effect = lambda: order.append('signal')
    job = service._Job.return_value
    job.terminate.side_effect = lambda: order.append('terminate')
    def wait(timeout=None):
        order.append(('wait', timeout))
        if timeout == service.CHILD_SHUTDOWN_GRACE_SECONDS and timeout_expired:
            raise subprocess.TimeoutExpired('tray', timeout)
        return 0
    timeout_expired = timeout
    child = Mock(pid=999, wait=Mock(side_effect=wait))
    def spawn(*args, **kwargs):
        stop.wait.return_value = True
        return child
    assert service.supervise(['tray'], popen=spawn, home=tmp_path) == 0
    assert service.CHILD_SHUTDOWN_GRACE_SECONDS == 150
    assert order == (['signal', ('wait', service.CHILD_SHUTDOWN_GRACE_SECONDS), 'terminate', ('wait', None)] if timeout
                     else ['signal', ('wait', service.CHILD_SHUTDOWN_GRACE_SECONDS)])
    assert job.terminate.call_count == int(timeout)
    job.close.assert_called_once_with()
    quit_event.close.assert_called_once_with()


def test_child_is_suspended_then_assigned_then_resumed(win, monkeypatch, tmp_path):
    order = []
    child = Mock(pid=999, wait=Mock(return_value=0))
    job = service._Job.return_value
    job.assign.side_effect = lambda proc: order.append(('assign', proc))
    service._resume_process.side_effect = lambda proc: order.append(('resume', proc))
    def spawn(argv, **kwargs):
        assert kwargs['creationflags'] == service.CREATE_SUSPENDED | subprocess.CREATE_NO_WINDOW
        assert kwargs['env'][service.QUIT_EVENT_ENV] == service._quit_event_name(
            service._process_identity(service.os.getpid()))
        order.append(('spawn', child))
        return child
    assert service.supervise(['tray'], popen=spawn, home=tmp_path) == 0
    assert order == [('spawn', child), ('assign', child), ('resume', child)]
    service._Job.assert_called_once_with()
    job.close.assert_called_once_with()


def test_assign_failure_kills_suspended_child_and_counts_crashes(win, monkeypatch, tmp_path):
    job = service._Job.return_value
    job.assign.side_effect = ClaudeSwitchError('assignment failed')
    child = Mock(pid=999)
    spawn = Mock(return_value=child)
    sleep = Mock()
    alert = Mock()
    monkeypatch.setattr(service, '_crash_alert', alert)
    assert service.supervise(['tray'], popen=spawn, sleep=sleep, clock=lambda: 0, home=tmp_path) == 1
    assert child.kill.call_count == child.wait.call_count == spawn.call_count == 6
    assert [c.args[0] for c in sleep.call_args_list] == [2, 4, 8, 16, 32]
    service._resume_process.assert_not_called()
    alert.assert_called_once_with()
    job.close.assert_called_once_with()
    assert not service._paths(tmp_path)[0].exists()


def test_supervisor_exception_after_launch_closes_job_before_pid_cleanup(win, monkeypatch, tmp_path):
    child = Mock(pid=999, wait=Mock(side_effect=RuntimeError('unexpected wait failure')))
    job = service._Job.return_value
    pid_path = service._paths(tmp_path)[0]
    def close():
        assert json.loads(pid_path.read_text())['child']['pid'] == 999
    job.close.side_effect = close
    with pytest.raises(RuntimeError, match='unexpected wait failure'):
        service.supervise(['tray'], popen=Mock(return_value=child), home=tmp_path)
    job.close.assert_called_once_with()
    assert not pid_path.exists()
    service.release_mutex.assert_called_once_with(42)


@pytest.mark.parametrize('recover', [False, True])
def test_pid_publication_retries_after_launch_and_stops_on_failure(win, monkeypatch, tmp_path, recover):
    child = Mock(pid=999)
    alive = False
    attempts = 0
    real_replace = service.os.replace
    def replace(src, dst):
        nonlocal attempts
        if alive:
            attempts += 1
            if not recover or attempts < 3:
                raise PermissionError('publication contention')
        return real_replace(src, dst)
    monkeypatch.setattr(service.os, 'replace', replace)
    sleep = Mock()
    monkeypatch.setattr(service.time, 'sleep', sleep)
    def spawn(*args, **kwargs):
        nonlocal alive
        alive = True
        return child
    def wait(**kwargs):
        nonlocal alive
        if not recover:
            assert kwargs == {'timeout': service.CHILD_SHUTDOWN_GRACE_SECONDS}
            service._NamedEvent.return_value.set.assert_called_once_with()
        alive = False
        return 0
    child.wait.side_effect = wait
    job = service._Job.return_value
    # Closing the fake job is the final safety net; the graceful path already exited.
    job.close.side_effect = lambda: None
    assert service.supervise(['tray'], popen=spawn, home=tmp_path) == (0 if recover else 1)
    assert attempts == (3 if recover else 5)
    assert [c.args[0] for c in sleep.call_args_list] == [0.1] * (2 if recover else 4)
    assert not alive
    job.terminate.assert_not_called()
    job.close.assert_called_once_with()
    assert not service._paths(tmp_path)[0].exists()
    assert not service._paths(tmp_path)[0].with_suffix('.tmp').exists()


@pytest.mark.parametrize('supervisor', [None, {'pid': 100, 'created': 999}])
def test_orphan_shutdown_uses_verified_child_handle(win, monkeypatch, tmp_path, supervisor):
    service._write_pids(service._paths(tmp_path)[0], supervisor, 200)
    run = Mock()
    monkeypatch.setattr(service.subprocess, 'run', run)
    service.uninstall(home=tmp_path)
    kernel = service._kernel32()
    kernel.TerminateProcess.assert_called_once_with(10200, 1)
    assert kernel.WaitForSingleObject.call_args_list[0].args == (10200, (service.CHILD_SHUTDOWN_GRACE_SECONDS + 15) * 1000)
    if supervisor:
        service._signal_event.assert_called_once_with(r'Local\ccswap-tray-quit-100-999')
    else:
        service._signal_event.assert_not_called()
    assert kernel.CloseHandle.call_args.args == (10200,)
    run.assert_not_called()


def test_job_native_flags_assignment_and_handle_cleanup(monkeypatch):
    import ctypes
    def configure(handle, info_class, pointer, size):
        assert handle == 77 and info_class == 9
        limits = pointer._obj
        assert limits.BasicLimitInformation.LimitFlags == 0x2000
        assert size == ctypes.sizeof(limits)
        assert limits.ProcessMemoryLimit == 0
        return True
    kernel = SimpleNamespace(CreateJobObjectW=Mock(return_value=77),
        SetInformationJobObject=Mock(side_effect=configure),
        AssignProcessToJobObject=Mock(return_value=True),
        TerminateJobObject=Mock(return_value=True), CloseHandle=Mock())
    monkeypatch.setattr(service, '_kernel32', lambda: kernel)
    job = service._Job()
    kernel.CreateJobObjectW.assert_called_once_with(None, None)
    job.assign(SimpleNamespace(_handle=123))
    kernel.AssignProcessToJobObject.assert_called_once_with(77, 123)
    job.terminate()
    kernel.TerminateJobObject.assert_called_once_with(77, 1)
    job.close()
    kernel.CloseHandle.assert_called_once_with(77)
    kernel.SetInformationJobObject.side_effect = None
    kernel.SetInformationJobObject.return_value = False
    with pytest.raises(ClaudeSwitchError, match='configure'):
        service._Job()
    assert kernel.CloseHandle.call_count == 2


def test_resume_uses_retained_popen_handle(monkeypatch):
    import ctypes
    resume = Mock(return_value=0)
    monkeypatch.setattr(ctypes, 'windll', SimpleNamespace(ntdll=SimpleNamespace(NtResumeProcess=resume)), raising=False)
    service._resume_process(SimpleNamespace(_handle=123))
    resume.assert_called_once_with(123)
    resume.return_value = -1
    with pytest.raises(ClaudeSwitchError, match='resume'):
        service._resume_process(SimpleNamespace(_handle=123))


@pytest.mark.parametrize('created,image,expected', [(1000, 'C:/Tools/TRAY.EXE', True),
    (9999, 'tray.exe', False), (1000, 'different.exe', False), (1000, '', False)])
def test_open_verified_checks_identity_on_retained_native_handle(monkeypatch, created, image, expected):
    import ctypes
    from ctypes import wintypes
    def times(handle, stamp, *rest):
        assert handle == 567
        ctypes.cast(stamp, ctypes.POINTER(wintypes.FILETIME)).contents.dwLowDateTime = created
        return True
    def code(handle, pointer):
        assert handle == 567
        ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD)).contents.value = 259
        return True
    def query(handle, flags, buffer, size):
        assert handle == 567
        buffer.value = image
        return bool(image)
    kernel = SimpleNamespace(OpenProcess=Mock(return_value=567), CloseHandle=Mock(),
        GetProcessTimes=times, GetExitCodeProcess=code, QueryFullProcessImageNameW=query)
    monkeypatch.setattr(service, '_kernel32', lambda: kernel)
    assert service._open_verified({'pid': 100, 'created': 1000, 'image': 'tray.exe'}) == (567 if expected else None)
    kernel.OpenProcess.assert_called_once_with(0x101001, False, 100)
    assert kernel.CloseHandle.call_count == int(not expected)


def test_quit_event_open_wait_signal_and_close(monkeypatch):
    kernel = SimpleNamespace(OpenEventW=Mock(return_value=111), CreateEventW=Mock(return_value=222),
        SetEvent=Mock(return_value=True), WaitForSingleObject=Mock(return_value=0), CloseHandle=Mock())
    monkeypatch.setattr(service, '_kernel32', lambda: kernel)
    name = service._quit_event_name({'pid': 100, 'created': 1000})
    assert name == r'Local\ccswap-tray-quit-100-1000'
    owner = service._NamedEvent(name)
    reader = service._NamedEvent(name, open_existing=True)
    owner.set()
    assert reader.wait(0)
    owner.close()
    reader.close()
    kernel.CreateEventW.assert_called_once_with(None, True, False, name)
    kernel.OpenEventW.assert_called_once_with(0x100000, False, name)
    kernel.SetEvent.assert_called_once_with(222)
    kernel.WaitForSingleObject.assert_called_once_with(111, 0)
    assert [c.args for c in kernel.CloseHandle.call_args_list] == [(222,), (111,)]


def test_service_has_no_pid_based_taskkill():
    assert 'taskkill' not in Path(service.__file__).read_text(encoding='utf-8').lower()
