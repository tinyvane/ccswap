from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from claude_swap import dashboard_core as core
from claude_swap.exceptions import CredentialReadError


@pytest.fixture
def ctrl(tmp_path, request):
    switcher = Mock(backup_dir=tmp_path)
    switcher._get_claude_config_path.return_value = tmp_path / 'claude.json'
    codex = Mock(backup_dir=tmp_path, auth_file=tmp_path / 'auth.json')
    ui = Mock()
    result = core.DashboardController(switcher, ui, codex_factory=lambda: codex,
                                      spawn=Mock(), now=lambda: 1000, platform='win32',
                                      drain_seconds=getattr(request, 'param', core.SHUTDOWN_DRAIN_SECONDS))
    result._refreshing = False
    result._claude_busy = False
    return result


def test_worker_store_only_and_provider_failure_isolation(ctrl, monkeypatch):
    raw = SimpleNamespace(accounts=[])
    ctrl._snapshot_source = Mock()
    ctrl._snapshot_source.take.return_value = raw
    ctrl._codex_snapshot_source = Mock()
    ctrl._codex_snapshot_source.take.side_effect = RuntimeError('offline')
    ctrl._engine = Mock()
    ctrl._codex_engine = Mock()
    ctrl.snapshot = {'old': True}
    ctrl._worker(True)
    ctrl._snapshot_source.take.assert_called_once_with(full=True, store_only=True)
    ctrl._codex_snapshot_source.take.assert_called_once_with(full=True, store_only=True)
    assert ctrl.snapshot == core.EMPTY_SNAPSHOT
    assert ctrl._dirty and not ctrl._refreshing


def test_claude_refresh_requires_mtime_and_identity_change(ctrl):
    ctrl._config_path = Mock()
    ctrl._config_path.stat.return_value.st_mtime = 1
    ctrl.snapshot['active_email'] = 'old@example.com'
    ctrl.switcher._get_current_account.return_value = ('old@example.com', {})
    ctrl.refresh_async = Mock()
    ctrl._detect_active_change()
    ctrl.refresh_async.assert_not_called()
    ctrl.switcher._get_current_account.return_value = ('new@example.com', {})
    ctrl._detect_active_change()
    ctrl.refresh_async.assert_not_called()
    ctrl._config_path.stat.return_value.st_mtime = 2
    ctrl._detect_active_change()
    ctrl.refresh_async.assert_called_once_with()


def test_codex_refresh_requires_mtime_and_identity_change(ctrl):
    ctrl.codex_switcher.auth_file = Mock()
    ctrl.codex_switcher.auth_file.stat.return_value.st_mtime = 1
    ctrl.codex_snapshot['accounts'] = [(1, 'a@x', True, None, None, None, False, None)]
    ctrl.codex_switcher.current_account_number.return_value = 1
    ctrl.refresh_async = Mock()
    ctrl._detect_codex_active_change()
    ctrl.codex_switcher.current_account_number.return_value = 2
    ctrl._detect_codex_active_change()
    ctrl.refresh_async.assert_not_called()
    ctrl.codex_switcher.auth_file.stat.return_value.st_mtime = 2
    ctrl._detect_codex_active_change()
    ctrl.refresh_async.assert_called_once_with()


@pytest.mark.parametrize('kind,title', [
    ('switch', 'Auto-switched account'), ('account-quarantined', 'Account quarantined'),
    ('all-exhausted', 'All accounts exhausted'), ('config-warning', 'Configuration warning'),
])
def test_engine_event_notifications(ctrl, kind, title):
    ctrl.refresh_async = Mock()
    ctrl._on_engine_event(SimpleNamespace(kind=kind, dry_run=False, human=lambda: 'detail'))
    ctrl.tick()
    ctrl.ui.notify.assert_called_once_with(title, 'detail')
    assert ctrl.refresh_async.call_count == (1 if kind == 'switch' else 0)


def test_threshold_restarts_both_engines(ctrl, monkeypatch):
    setting = Mock()
    monkeypatch.setattr(core, 'set_setting', setting)
    ctrl._restart_engine = Mock()
    ctrl._restart_codex_engine = Mock()
    ctrl.set_threshold(95)
    setting.assert_called_once_with(ctrl.switcher.backup_dir, 'autoswitch.threshold', '95')
    ctrl._restart_engine.assert_called_once_with()
    ctrl._restart_codex_engine.assert_called_once_with()


def test_remove_cancel_does_nothing(ctrl):
    ctrl.ui.confirm.return_value = False
    ctrl.remove(2)
    ctrl.codex_remove(3)
    ctrl.switcher.remove_account.assert_not_called()
    ctrl.codex_switcher.remove_account.assert_not_called()


@pytest.mark.parametrize('answers', [[None], ['a@b', None], ['  ']])
def test_add_token_cancel_does_nothing(ctrl, answers):
    ctrl.ui.prompt.side_effect = answers
    ctrl.add_token()
    ctrl.switcher.add_account_from_token.assert_not_called()


def test_add_token_uses_secret_and_noninteractive_arguments(ctrl):
    ctrl.ui.prompt.side_effect = [' a@b ', ' token ']
    ctrl.add_token()
    ctrl.switcher.add_account_from_token.assert_called_once_with(
        token='token', email='a@b', slot=None, assume_yes=True)
    assert ctrl.ui.prompt.call_args.kwargs['secret'] is True


@pytest.mark.parametrize('platform,expected,absent', [
    ('darwin', 'Keychain', '.credentials.json'), ('win32', '.credentials.json', 'Keychain'),
])
def test_refresh_credentials_platform_message(ctrl, platform, expected, absent):
    ctrl.platform = platform
    ctrl.switcher.add_account.side_effect = CredentialReadError('unreadable')
    ctrl.refresh_creds()
    message = ctrl.ui.alert.call_args.args[0]
    assert expected in message and absent not in message
    ctrl.switcher.add_account.assert_called_once_with(slot=None, assume_yes=True)


def test_menu_order_and_states(ctrl):
    ctrl.snapshot['accounts'] = [(1, 'one@x', True, None, None, 'One', True, None)]
    menu = core.build_menu_model(ctrl)
    assert menu[0].label.startswith('1  One  (one@x)  (disabled)')
    assert menu[0].checked is True
    assert [None if n.separator else n.label for n in menu[1:]] == [
        None, 'Rotate to next', 'Switch to best', 'Next available', None, 'Codex', None,
        'Add account', 'Disable / enable account', 'Remove account',
        'Refresh current credentials', 'Switch history', None, 'Settings', 'Refresh now', 'Quit',
    ]
    settings = next(n for n in menu if n.label == 'Settings').children
    assert [n.label for n in settings] == [
        'Show account name in menu bar', 'Title percentage', 'Show model limits in title',
        'Refresh interval', 'Auto-switch accounts', 'Auto-switch Codex accounts',
        'Auto-switch threshold', 'Claude statusline (checking…)', 'Claude Code mod (checking…)',
    ]
    choices = settings[1].children
    assert all(n.radio for n in choices)
    assert [n.label for n in choices if n.checked] == ['Both (5h · 7d)']
    assert not settings[-1].enabled
    assert next(n for n in menu if n.label == 'Disable / enable account').children[0].checked


def test_codex_unavailable(ctrl):
    ctrl.codex_switcher = None
    ctrl.settings.codex_auto_switch_enabled = True
    menu = core.build_menu_model(ctrl)
    unavailable = next(n for n in menu if n.label == 'Codex').children[0]
    assert unavailable.label == 'Codex unavailable' and not unavailable.enabled
    auto = next(n for n in menu if n.label == 'Settings').children[5]
    assert not auto.enabled and not auto.checked
    ctrl.toggle_codex_autoswitch()
    assert ctrl._codex_engine is None


def test_interval_and_shutdown(ctrl):
    ctrl.set_interval(30)
    assert ctrl._next_refresh == 1030
    assert not ctrl.due_for_refresh()
    ctrl._now = lambda: 1030
    assert ctrl.due_for_refresh()
    engine, codex = Mock(), Mock()
    ctrl._engine, ctrl._codex_engine = engine, codex
    ctrl.shutdown()
    engine.stop.assert_called_once_with()
    codex.stop.assert_called_once_with()
    ctrl.refresh_async()
    assert not ctrl._refreshing and not ctrl.due_for_refresh()



def test_tick_dispatches_alert_without_blocking_refresh(ctrl):
    pending = []
    ctrl._post = pending.append
    ctrl._claude_note = (False, 'modal warning')
    ctrl._dirty = True
    ctrl._detect_active_change = Mock()
    ctrl._detect_codex_active_change = Mock()
    assert ctrl.tick()
    ctrl.ui.alert.assert_not_called()
    ctrl._detect_active_change.assert_called_once_with()
    ctrl._detect_codex_active_change.assert_called_once_with()
    assert ctrl._claude_note is None and len(pending) == 1
    pending[0]()
    ctrl.ui.alert.assert_called_once_with('modal warning')


def test_tick_default_dispatch_is_inline(ctrl):
    ctrl._claude_note = (False, 'warning')
    ctrl.tick()
    ctrl.ui.alert.assert_called_once_with('warning')


def test_refresh_default_is_model_metadata(ctrl):
    defaults = [node for node in core.build_menu_model(ctrl) if node.default]
    assert [node.label for node in defaults] == ['Refresh now']


@pytest.mark.parametrize('codex_clears_stop', [False, True])
def test_shutdown_joins_current_and_retired_engine_iterations(ctrl, codex_clears_stop):
    import threading
    stop_requested = threading.Event()
    finished = []
    engines = []
    threads = []
    for index in range(2):
        event = threading.Event()
        engine = Mock()
        def stop(event=event):
            event.set()
            stop_requested.set()
        engine.stop.side_effect = stop
        def iteration(index=index, event=event):
            assert stop_requested.wait(5)
            if codex_clears_stop:
                # A delayed Codex run_loop clears a stop sent before startup.
                event.clear()
            assert event.wait(5)
            finished.append(index)
        thread = threading.Thread(target=iteration)
        thread.start()
        engines.append(engine)
        threads.append(thread)
    ctrl._engine = engines[0]
    ctrl._codex_engine = None  # second engine is retired, but its iteration is still alive
    ctrl._engine_threads = list(zip(engines, threads))
    try:
        ctrl.shutdown()
        assert sorted(finished) == [0, 1]
        assert all(not thread.is_alive() for thread in threads)
        assert ctrl._engine_threads == [] and ctrl._stopped
    finally:
        for engine in engines:
            engine.stop()
        for thread in threads:
            thread.join(timeout=5)


def test_engine_shutdown_has_one_sixty_second_budget(ctrl, monkeypatch):
    elapsed = 0
    engine = Mock()
    thread = Mock(is_alive=Mock(return_value=True))
    def join(timeout):
        nonlocal elapsed
        elapsed += timeout
    thread.join.side_effect = join
    ctrl._engine_threads = [(engine, thread), (engine, thread)]
    monkeypatch.setattr(core.time, 'monotonic', lambda: elapsed)
    ctrl.shutdown()
    assert core.SHUTDOWN_DRAIN_SECONDS == 60
    assert elapsed == pytest.approx(core.SHUTDOWN_DRAIN_SECONDS)
    ctrl.switcher._logger.warning.assert_called_once_with('Timed out waiting for auto-switch shutdown')
    assert ctrl._stopped


def test_engine_thread_retained_until_finished(ctrl):
    live, dead, new = Mock(), Mock(), Mock()
    live.is_alive.return_value = True
    dead.is_alive.return_value = False
    ctrl._engine_threads = [(object(), live), (object(), dead)]
    ctrl._spawn = Mock(return_value=new)
    engine, target = Mock(), Mock()
    ctrl._start_engine_thread(engine, target)
    assert [thread for _, thread in ctrl._engine_threads] == [live, new]
    ctrl._spawn.assert_called_once_with(target=target, args=(engine,), daemon=True)
    new.start.assert_called_once_with()


@pytest.mark.parametrize('ctrl', [1], indirect=True)
def test_shutdown_waits_for_inflight_switch_to_finish(ctrl):
    import threading
    import time

    stop_requested = threading.Event()
    finished = threading.Event()
    engine = Mock(stop=Mock(side_effect=stop_requested.set))

    def iteration():
        if stop_requested.wait(5):
            time.sleep(0.3)  # In-flight transaction reaches commit/rollback after stop().
            finished.set()

    thread = threading.Thread(target=iteration)
    ctrl._engine = engine
    ctrl._engine_threads = [(engine, thread)]
    thread.start()
    try:
        started = time.monotonic()
        ctrl.shutdown()
        assert time.monotonic() - started >= 0.3
        assert finished.is_set() and not thread.is_alive()
        assert ctrl._engine_threads == []
        ctrl.ui.notify.assert_not_called()
        ctrl.switcher._logger.warning.assert_not_called()
        stop_calls = engine.stop.call_count
        ctrl.shutdown()
        assert engine.stop.call_count == stop_calls
    finally:
        stop_requested.set()
        thread.join(timeout=5)


@pytest.mark.parametrize('ctrl', [0.1], indirect=True)
@pytest.mark.parametrize('ui_fails', [False, True])
def test_shutdown_timeout_notifies_once_and_is_idempotent(ctrl, ui_fails):
    import threading
    import time

    release = threading.Event()
    engine = Mock()
    thread = threading.Thread(target=release.wait)
    ctrl._engine = engine
    ctrl._engine_threads = [(engine, thread)]
    if ui_fails:
        ctrl.ui.notify.side_effect = RuntimeError('notification unavailable')
    thread.start()
    try:
        started = time.monotonic()
        ctrl.shutdown()
        assert 0.1 <= time.monotonic() - started < 1
        assert thread.is_alive() and ctrl._stopped
        assert ctrl._engine_threads == [(engine, thread)]
        ctrl.switcher._logger.warning.assert_called_once_with('Timed out waiting for auto-switch shutdown')
        ctrl.ui.notify.assert_called_once_with(
            'Quit', 'An auto-switch was still running after 60 s; '
            'ccswap exited anyway — run `ccswap list` to check account state.')
        stop_calls = engine.stop.call_count
        started = time.monotonic()
        ctrl.shutdown()
        assert time.monotonic() - started < 0.1
        assert engine.stop.call_count == stop_calls
        assert ctrl.ui.notify.call_count == 1
        assert ctrl.switcher._logger.warning.call_count == 1
    finally:
        release.set()
        thread.join(timeout=5)
