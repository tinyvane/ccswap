import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from claude_swap import tray_windows as tray
from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.menubar import MenuBarSettings


def test_tooltip_includes_codex_and_is_bounded():
    settings = MenuBarSettings()
    usage = {'five_hour': {'pct': 20}, 'weekly': {'pct': 45}}
    codex = {'active_email': 'codex@example.com', 'active_usage': usage}
    text = tray.tray_tooltip('claude@x', usage, settings, codex_snapshot=codex)
    assert text.splitlines()[1] == 'Codex: codex 5h 20% · 7d 45%'
    long = tray.tray_tooltip('claude@x', usage, settings, alias='😀' * 200, codex_snapshot=codex)
    assert len(long) <= 127 and len(long.encode('utf-16-le')) <= 254


@pytest.mark.parametrize('pct,threshold,text,color', [
    (None, 90, '?', tray.GREY), (0, 90, '0', tray.GREEN),
    (69, 90, '69', tray.GREEN), (70, 90, '70', tray.AMBER),
    (89, 90, '89', tray.AMBER), (90, 90, '90', tray.RED),
    (99, 90, '99', tray.RED), (100, 90, '!', tray.RED), (110, 90, '!', tray.RED),
])
def test_icon_boundaries(pct, threshold, text, color):
    assert tray.icon_spec(pct, threshold) == (text, color)


@pytest.mark.parametrize('mode,text', [('off', '⇄'), ('5h', '30'), ('7d', '80'), ('both', '80')])
def test_selected_window(mode, text):
    ctrl = SimpleNamespace(settings=MenuBarSettings(title_pct=mode),
        snapshot={'active_usage': {'five_hour': {'pct': 30}, 'seven_day': {'pct': 80}}},
        _now=lambda: 1000, _threshold=lambda: 90)
    assert tray._dashboard_icon_spec(ctrl)[0] == text


def test_weekly_icon_rollover():
    ctrl = SimpleNamespace(settings=MenuBarSettings(title_pct='7d'),
        snapshot={'active_usage': {'seven_day': {'pct': 95, 'resets_at': '1970-01-01T00:00:01+00:00'}}},
        _now=lambda: 1000, _threshold=lambda: 90)
    assert tray._dashboard_icon_spec(ctrl) == ('0', tray.GREEN)


def test_missing_pystray_clean_error(monkeypatch):
    monkeypatch.setitem(sys.modules, 'pystray', None)
    with pytest.raises(ClaudeSwitchError, match="requires 'pystray' and 'Pillow'"):
        tray.run(Mock())


def test_second_instance_reports_distinct_exit(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, 'pystray', SimpleNamespace(Icon=type('Icon', (), {
        '_on_notify': lambda *a: None, '_update_menu': lambda *a: None})))
    monkeypatch.setitem(sys.modules, 'PIL', SimpleNamespace())
    mutex = Mock(return_value=None)
    monkeypatch.setattr(tray.windows_service, 'acquire_mutex', mutex)
    assert tray.run(Mock()) == tray.EXIT_ALREADY_RUNNING
    assert capsys.readouterr().out == "ccswap tray is already running.\n"
    mutex.assert_called_once_with(r'Local\ccswap-tray')


def test_gui_main_supervisor_dispatch(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setattr(sys, 'argv', ['ccswap-tray', '--supervise'])
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    program = ['C:/tools/ccswap-tray.exe']
    monkeypatch.setattr(tray.windows_service, 'resolve_gui_program', lambda: program)
    supervise = Mock(return_value=0)
    monkeypatch.setattr(tray.windows_service, 'supervise', supervise)
    monkeypatch.setattr(sys, 'excepthook', sys.excepthook)
    monkeypatch.setattr(threading, 'excepthook', threading.excepthook)
    handlers, level = tray.logger.handlers[:], tray.logger.level
    try:
        assert tray.gui_main() == 0
        supervise.assert_called_once_with(program)
    finally:
        for handler in tray.logger.handlers[:]:
            if handler not in handlers:
                tray.logger.removeHandler(handler)
                handler.close()
        tray.logger.setLevel(level)


def test_gui_main_non_windows(monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'linux')
    with pytest.raises(SystemExit, match='Windows'):
        tray.gui_main()


def test_menu_conversion_callbacks_and_disabled_rows():
    from claude_swap.dashboard_core import MenuNode

    class Menu(list):
        SEPARATOR = object()
        def __init__(self, *items):
            super().__init__(items)
        def __iter__(self):
            if len(self) == 1 and callable(self[0]):
                return iter(self[0]())
            return super().__iter__()

    def item(label, action, **kwargs):
        return SimpleNamespace(label=label, action=action, **kwargs)

    action, submit = Mock(), Mock()
    pystray = SimpleNamespace(Menu=Menu, MenuItem=item)
    result = tray._menu(pystray, [MenuNode('Renamed refresh', action, default=True),
                       MenuNode('checking', enabled=False),
                       MenuNode('choice', action, checked=True, radio=True),
                       MenuNode(separator=True)], submit)
    assert result[0].default and not result[1].enabled
    assert result[2].checked(None) and result[2].radio
    assert result[3] is Menu.SEPARATOR
    result[0].action(None, None)
    submit.assert_called_once_with(action)
    action.assert_not_called()


@pytest.mark.parametrize('setup_fails', [False, True])
def test_run_lifecycle_with_fake_icon(monkeypatch, setup_fails):
    from claude_swap.dashboard_core import MenuNode

    class Menu(list):
        SEPARATOR = object()
        def __init__(self, *items):
            super().__init__(items)
        def __iter__(self):
            if len(self) == 1 and callable(self[0]):
                return iter(self[0]())
            return super().__iter__()

    def menu_item(label, action, **kwargs):
        return SimpleNamespace(label=label, action=action, **kwargs)

    controller = SimpleNamespace(
        settings=MenuBarSettings(), snapshot={'active_email': None, 'active_usage': None},
        codex_snapshot={}, _now=lambda: 1000, _threshold=lambda: 90, _stopped=False,
        tick=lambda: False, due_for_refresh=lambda: False,
    )
    action_threads = []
    main_thread = threading.get_ident()

    def shutdown():
        controller._stopped = True
        action_threads.append(threading.get_ident())

    controller.shutdown = shutdown
    monkeypatch.setattr(tray, 'DashboardController', lambda *a, **kw: controller)
    monkeypatch.setattr(tray, 'build_menu_model', lambda ctrl: [MenuNode('Quit', ctrl.shutdown)])
    rendered = Mock(side_effect=[object(), RuntimeError('render failed')] if setup_fails else None)
    monkeypatch.setattr(tray, '_render_icon', rendered)
    icons = []

    class Icon:
        def __init__(self, name, image, title):
            self.title = title
            self.stopped = threading.Event()
            icons.append(self)

        def run(self, setup):
            assert threading.get_ident() == main_thread
            setup(self)
            if not setup_fails:
                item = list(self.menu)[0]
                item.action(self, item)
            assert self.stopped.wait(5)

        def _on_notify(self, wparam, lparam):
            pass

        def _update_menu(self):
            pass

        def update_menu(self):
            self._update_menu()

        def stop(self):
            self.stopped.set()

    monkeypatch.setitem(sys.modules, 'pystray', SimpleNamespace(Icon=Icon, Menu=Menu, MenuItem=menu_item))
    monkeypatch.setitem(sys.modules, 'PIL', SimpleNamespace())
    monkeypatch.setattr(tray.windows_service, 'acquire_mutex', lambda name: 123)
    release = Mock()
    monkeypatch.setattr(tray.windows_service, 'release_mutex', release)
    assert tray.run(Mock()) == (1 if setup_fails else 0)
    release.assert_called_once_with(123)
    assert controller._stopped
    if not setup_fails:
        assert icons[0].visible
        assert action_threads[0] != main_thread


def test_winui_dialog_flags_and_notifications(monkeypatch):
    import ctypes
    message_box = Mock(return_value=1)
    monkeypatch.setattr(ctypes, 'windll', SimpleNamespace(user32=SimpleNamespace(MessageBoxW=message_box)), raising=False)
    icon = Mock()
    ui = tray.WinUI(icon, threading.RLock())
    ui.notify('Switched', 'message')
    icon.remove_notification.assert_called_once_with()
    icon.notify.assert_called_once_with('message', 'ccswap — Switched')
    ui.alert('warning')
    assert message_box.call_args.args == (None, 'warning', 'ccswap', 0x30 | 0x10000 | 0x40000)
    assert ui.confirm('Remove', 'sure?', 'Remove') is True
    assert message_box.call_args.args == (None, 'sure?', 'Remove', 0x01 | 0x20 | 0x10000 | 0x40000)
    message_box.return_value = 2
    assert ui.confirm('Remove', 'sure?', 'Remove') is False


def test_prompt_is_fresh_and_secret_and_destroys_root(monkeypatch):
    root = Mock()
    tk = Mock(return_value=root)
    askstring = Mock(return_value='token')
    monkeypatch.setitem(sys.modules, 'tkinter', SimpleNamespace(Tk=tk, simpledialog=SimpleNamespace(askstring=askstring)))
    ui = tray.WinUI(Mock(), threading.RLock())
    assert ui.prompt('title', 'message', secret=True) == 'token'
    askstring.assert_called_once_with('title', 'message', parent=root, show='*')
    root.withdraw.assert_called_once_with()
    root.attributes.assert_called_once_with('-topmost', True)
    root.destroy.assert_called_once_with()
    ui.prompt('title', 'message')
    assert tk.call_count == 2


def test_missing_tkinter_points_to_cli(monkeypatch):
    monkeypatch.setitem(sys.modules, 'tkinter', None)
    ui = tray.WinUI(Mock(), threading.RLock())
    ui.alert = Mock()
    assert ui.prompt('title', 'message') is None
    assert 'ccswap add-token' in ui.alert.call_args.args[0]


def test_gui_main_logs_exceptions_after_cli_logging_setup(monkeypatch, tmp_path):
    import logging
    from claude_swap import cli
    from claude_swap.logging_config import setup_logging

    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setattr(sys, 'argv', ['ccswap-tray'])
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(sys, 'excepthook', sys.excepthook)
    monkeypatch.setattr(threading, 'excepthook', threading.excepthook)
    parent = logging.getLogger('claude-swap')
    original = [(logger, logger.handlers[:], logger.level) for logger in (parent, tray.logger)]

    def main():
        assert sys.argv == ['ccswap', 'menubar']
        setup_logging(tmp_path / 'account-log')
        sys.excepthook(ValueError, ValueError('main exception marker'), None)
        threading.excepthook(SimpleNamespace(exc_type=RuntimeError,
            exc_value=RuntimeError('worker exception marker'), exc_traceback=None))
        return 0

    monkeypatch.setattr(cli, 'main', main)
    try:
        assert tray.gui_main() == 0
        text = (tmp_path / '.claude-swap-backup' / 'tray.log').read_text(encoding='utf-8')
        assert 'main exception marker' in text and 'worker exception marker' in text
    finally:
        for logger, handlers, level in original:
            for handler in logger.handlers[:]:
                if handler not in handlers:
                    handler.close()
            logger.handlers[:] = handlers
            logger.setLevel(level)



def test_popup_defers_native_rebuild_and_keeps_dynamic_menu():
    class Menu:
        SEPARATOR = object()
        def __init__(self, *items):
            self.items = items
        def __iter__(self):
            return iter(self.items[0]()) if len(self.items) == 1 and callable(self.items[0]) else iter(self.items)
    from claude_swap.dashboard_core import MenuNode
    pystray = SimpleNamespace(Menu=Menu, MenuItem=lambda label, action, **kw: SimpleNamespace(label=label))
    dynamic = tray._DynamicMenu(pystray, Mock())
    dynamic.publish([MenuNode('old')])
    class Backend:
        def __init__(self):
            self.menu = dynamic.menu
            self.rebuilds = []
        def _update_menu(self):
            assert not self._popup_open
            self.rebuilds.append([item.label for item in self.menu])
        def _on_notify(self, wparam, lparam):
            assert self._popup_open
            # Simulate the ticker updating while TrackPopupMenuEx owns HMENU.
            worker = threading.Thread(target=lambda: (dynamic.publish([MenuNode('new')]), self._update_menu()))
            worker.start()
            worker.join(timeout=2)
            assert not worker.is_alive()
            assert self.rebuilds == [['old']]
            assert self.menu is dynamic.menu
    class Icon(tray._PopupSafeMenuMixin, Backend):
        pass
    icon = Icon()
    icon._update_menu()
    icon._on_notify(0, 0x205)
    assert icon.rebuilds == [['old'], ['new']]
    assert not icon._popup_open and not icon._menu_pending
    assert icon.menu is dynamic.menu


def test_gui_logging_rotates_child_log(monkeypatch, tmp_path):
    from logging.handlers import RotatingFileHandler
    from claude_swap import cli
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setattr(sys, 'argv', ['ccswap-tray'])
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(sys, 'excepthook', sys.excepthook)
    monkeypatch.setattr(threading, 'excepthook', threading.excepthook)
    original, level = tray.logger.handlers[:], tray.logger.level
    def main():
        handler = next(h for h in tray.logger.handlers if isinstance(h, RotatingFileHandler))
        assert handler.maxBytes == 1024 * 1024 and handler.backupCount == 3
        handler.maxBytes = 120
        for index in range(10):
            tray.logger.warning('rotation marker %s %s', index, 'x' * 40)
        return 0
    monkeypatch.setattr(cli, 'main', main)
    try:
        assert tray.gui_main() == 0
        log = tmp_path / '.claude-swap-backup' / 'tray.log'
        assert 'rotation marker 9' in log.read_text()
        assert log.with_name('tray.log.1').exists()
        assert log.with_name('tray.log.3').exists()
        assert not log.with_name('tray.log.4').exists()
    finally:
        for handler in tray.logger.handlers[:]:
            if handler not in original:
                tray.logger.removeHandler(handler)
                handler.close()
        tray.logger.setLevel(level)


@pytest.mark.parametrize('missing', ['_on_notify', '_update_menu'])
def test_incompatible_backend_refuses_before_start(monkeypatch, missing):
    hooks = {'_on_notify': lambda *a: None, '_update_menu': lambda *a: None}
    del hooks[missing]
    monkeypatch.setitem(sys.modules, 'pystray', SimpleNamespace(Icon=type('Icon', (), hooks)))
    monkeypatch.setitem(sys.modules, 'PIL', SimpleNamespace())
    acquire = Mock()
    monkeypatch.setattr(tray.windows_service, 'acquire_mutex', acquire)
    with pytest.raises(ClaudeSwitchError, match='Unsupported pystray backend.*0.19.5,<0.20'):
        tray.run(Mock())
    acquire.assert_not_called()


@pytest.mark.parametrize('quit_source', ['menu', 'event'])
def test_quit_queues_behind_action_and_rejects_later_actions(monkeypatch, quit_source):
    from concurrent.futures import ThreadPoolExecutor
    from claude_swap.dashboard_core import MenuNode
    started, release, signal, queued = (threading.Event() for _ in range(4))
    order = []
    posted = {}
    late_action = Mock()
    ctrl = SimpleNamespace(settings=MenuBarSettings(),
        snapshot={'active_email': None, 'active_usage': None}, codex_snapshot={},
        _now=lambda: 1000, _threshold=lambda: 90, _stopped=False,
        tick=lambda: False, due_for_refresh=lambda: False)
    def action():
        order.append('action-start')
        started.set()
        assert release.wait(5)
        order.append('action-commit')
    def shutdown():
        order.append('shutdown')
        ctrl._stopped = True
        # Simulate a menu click during engine joining: submit must be a no-op.
        posted['submit'](late_action)
    ctrl.shutdown = shutdown
    def controller(*args, **kwargs):
        posted['submit'] = kwargs['post']
        return ctrl
    class Executor(ThreadPoolExecutor):
        def submit(self, fn, *args, **kwargs):
            result = super().submit(fn, *args, **kwargs)
            if args[0] == shutdown:
                queued.set()
            return result
    class Menu:
        SEPARATOR = object()
        def __init__(self, *items):
            self.items = items
        def __iter__(self):
            return iter(self.items[0]()) if len(self.items) == 1 and callable(self.items[0]) else iter(self.items)
    class Icon:
        def __init__(self, name, image, title):
            self.title = title
            self.stopped = threading.Event()
        def _on_notify(self, *args):
            pass
        def _update_menu(self):
            pass
        def update_menu(self):
            self._update_menu()
        def stop(self):
            self.stopped.set()
        def run(self, setup):
            setup(self)
            try:
                item = list(self.menu)[0]
                item.action(self, item)
                assert started.wait(5)
                if quit_source == 'event':
                    signal.set()
                else:
                    quit_item = list(self.menu)[1]
                    quit_item.action(self, quit_item)
                assert queued.wait(5)
                assert order == ['action-start']
                # Even an already queued action following Quit must be skipped.
                posted['submit'](late_action)
                release.set()
                assert self.stopped.wait(5)
                posted['submit'](late_action)
            finally:
                release.set()
    event = Mock(wait=Mock(side_effect=lambda seconds: signal.is_set()))
    if quit_source == 'event':
        monkeypatch.setenv(tray.windows_service.QUIT_EVENT_ENV, r'Local\ccswap-tray-quit-100-1000')
    else:
        monkeypatch.delenv(tray.windows_service.QUIT_EVENT_ENV, raising=False)
    open_event = Mock(return_value=event)
    monkeypatch.setattr(tray.windows_service, '_NamedEvent', open_event)
    monkeypatch.setattr(tray.windows_service, 'acquire_mutex', lambda name: 123)
    close_mutex = Mock()
    monkeypatch.setattr(tray.windows_service, 'release_mutex', close_mutex)
    monkeypatch.setattr(tray, 'ThreadPoolExecutor', Executor)
    monkeypatch.setattr(tray, 'DashboardController', controller)
    monkeypatch.setattr(tray, 'build_menu_model', lambda ctrl: [MenuNode('Switch', action), MenuNode('Quit', shutdown)])
    monkeypatch.setattr(tray, '_render_icon', lambda spec: object())
    monkeypatch.setitem(sys.modules, 'pystray', SimpleNamespace(Icon=Icon, Menu=Menu,
        MenuItem=lambda label, action, **kw: SimpleNamespace(action=action)))
    monkeypatch.setitem(sys.modules, 'PIL', SimpleNamespace())
    assert tray.run(Mock()) == 0
    assert order == ['action-start', 'action-commit', 'shutdown']
    late_action.assert_not_called()
    if quit_source == 'event':
        open_event.assert_called_once_with(r'Local\ccswap-tray-quit-100-1000', open_existing=True)
        assert all(call.args == (0,) for call in event.wait.call_args_list)
        event.close.assert_called_once_with()
    else:
        open_event.assert_not_called()
    close_mutex.assert_called_once_with(123)
