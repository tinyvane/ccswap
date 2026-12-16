"""Contract tests for the Windows tray shell over MenuBarController and CLI dispatch."""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ccswap import cli, tray_windows as tray
from ccswap.exceptions import ClaudeSwitchError
from ccswap.menubar import MenuBarSettings
from ccswap.menubar_classic import MenuRow
from ccswap.menubar_controller import MenuBarController, ProviderState
from ccswap.providers import PROVIDERS
from ccswap.quota_display import QuotaDisplay


def _make_controller(
    *,
    settings: MenuBarSettings | None = None,
    claude_adapted: dict | None = None,
    codex_adapted: dict | None = None,
    agy_adapted: dict | None = None,
    threshold: int = 90,
):
    settings = settings or MenuBarSettings()
    states = {}
    for pid, adapted in (("claude", claude_adapted), ("codex", codex_adapted), ("agy", agy_adapted)):
        st = ProviderState(pid)
        st.adapted = adapted
        states[pid] = st

    class _FakeController:
        def __init__(self) -> None:
            self.providers = PROVIDERS
            self.quota_display = QuotaDisplay()
            self.states = states
            self.settings = settings
            self._threshold_val = threshold

        def threshold(self) -> int:
            return self._threshold_val

        def health(self) -> tuple[str, bool]:
            return ("Auto-switch off · usage read just now", False)

        def history(self) -> list[str]:
            return []

        def title_provider(self) -> str:
            from ccswap.menubar import resolve_title_provider

            actives = {
                pid: s.adapted["active_usage"]
                for pid, s in self.states.items()
                if s.adapted and s.adapted.get("active_email") is not None
            }
            return resolve_title_provider(self.settings.title_provider, actives)

        def title(self, icon: bool = True) -> str:
            from ccswap.menubar import format_title

            pid = self.title_provider()
            st = self.states.get(pid)
            adapted = (st.adapted if st else None) or {
                "active_email": None,
                "active_usage": None,
                "active_alias": None,
            }
            return format_title(
                adapted["active_email"],
                adapted["active_usage"],
                self.settings,
                alias=adapted.get("active_alias"),
                attention=False,
                icon=icon,
            )

        def payload(self) -> dict:
            return {
                "settings": {"threshold": self._threshold_val, "claudeIntegrations": {}},
                "providers": [{"id": pid, "autoSwitch": None} for pid in PROVIDERS],
                "update": {"version": "9.9.9", "busy": False},
            }

    return _FakeController()


def _agy_usage(gem_5h=20.0, gem_7d=42.0, claude_7d=100.0, reset="2099-12-08T07:36:39Z"):
    return {
        "scoped": [
            {
                "name": "Gemini Models · weekly",
                "group": "Gemini Models",
                "bucket_id": "gemini-weekly",
                "bucket_name": "Weekly Limit Remaining",
                "window": "weekly",
                "pct": gem_7d,
                "resets_at": reset,
            },
            {
                "name": "Gemini Models · 5h",
                "group": "Gemini Models",
                "bucket_id": "gemini-5h",
                "bucket_name": "Five Hour Limit Remaining",
                "window": "5h",
                "pct": gem_5h,
                "resets_at": reset,
            },
            {
                "name": "Claude and GPT models · weekly",
                "group": "Claude and GPT models",
                "bucket_id": "3p-weekly",
                "bucket_name": "Weekly Limit Remaining",
                "window": "weekly",
                "pct": claude_7d,
                "resets_at": reset,
            },
        ]
    }


def test_tooltip_shows_claude_codex_and_gemini_and_is_bounded():
    claude = {
        "active_email": "claude@example.com",
        "active_alias": None,
        "active_usage": {"five_hour": {"pct": 25}, "seven_day": {"pct": 50}},
        "accounts": [],
    }
    codex = {
        "active_email": "codex@example.com",
        "active_alias": None,
        "active_usage": {"five_hour": {"pct": 10}, "weekly": {"pct": 40}},
        "accounts": [],
    }
    agy_state = {
        "active_email": "gem@example.com",
        "active_alias": None,
        "active_usage": _agy_usage(gem_5h=20.0, gem_7d=42.0, claude_7d=100.0),
        "accounts": [],
    }
    ctrl = _make_controller(claude_adapted=claude, codex_adapted=codex, agy_adapted=agy_state)
    tip = tray.tray_tooltip(ctrl, now=1000.0)
    lines = tip.splitlines()
    assert "claude" in lines[0] and "25%" in lines[0] and "50%" in lines[0]
    assert any("Codex:" in line and "5h 10%" in line and "7d 40%" in line for line in lines[1:])
    assert any("Gemini" in line and "5h 20%" in line and "7d 42%" in line for line in lines[1:])

    # When title_provider is 'agy', primary line shows agy and secondary lines don't duplicate it.
    ctrl.settings.title_provider = "agy"
    tip_agy = tray.tray_tooltip(ctrl, now=1000.0)
    agy_lines = tip_agy.splitlines()
    assert "gem" in agy_lines[0]
    assert not any(line.startswith(("Antigravity:", "Gemini:")) for line in agy_lines[1:])

    # Bounded to 127 UTF-16 code units (254 bytes UTF-16-LE) without breaking surrogates.
    claude["active_alias"] = "😀" * 200
    ctrl.settings.title_provider = "claude"
    bounded = tray.tray_tooltip(ctrl, now=1000.0)
    assert len(bounded.encode("utf-16-le")) <= 254


@pytest.mark.parametrize(
    "pct,threshold,text,color",
    [
        (None, 90, "?", tray.GREY),
        (0, 90, "0", tray.GREEN),
        (69, 90, "69", tray.GREEN),
        (70, 90, "70", tray.AMBER),
        (89, 90, "89", tray.AMBER),
        (90, 90, "90", tray.RED),
        (99, 90, "99", tray.RED),
        (100, 90, "!", tray.RED),
        (110, 90, "!", tray.RED),
    ],
)
def test_icon_boundaries(pct, threshold, text, color):
    assert tray.icon_spec(pct, threshold) == (text, color)


@pytest.mark.parametrize("mode,text", [("off", "⇄"), ("5h", "30"), ("7d", "80"), ("both", "80")])
def test_controller_icon_spec_claude_windows(mode, text):
    ctrl = _make_controller(
        settings=MenuBarSettings(title_provider="claude", title_pct=mode),
        claude_adapted={
            "active_email": "c@example.com",
            "active_usage": {"five_hour": {"pct": 30}, "seven_day": {"pct": 80}},
            "accounts": [],
        },
    )
    assert tray.controller_icon_spec(ctrl, now=1000.0)[0] == text


@pytest.mark.parametrize("mode,text", [("off", "⇄"), ("5h", "20"), ("7d", "42"), ("both", "42")])
def test_controller_icon_spec_agy_scoped_windows(mode, text):
    ctrl = _make_controller(
        settings=MenuBarSettings(title_provider="agy", title_pct=mode),
        agy_adapted={
            "active_email": "g@example.com",
            "active_usage": _agy_usage(gem_5h=20.0, gem_7d=42.0, claude_7d=30.0),
            "accounts": [],
        },
    )
    assert tray.controller_icon_spec(ctrl, now=1000.0)[0] == text


def test_controller_icon_spec_passed_reset_rolls_to_unknown():
    ctrl = _make_controller(
        settings=MenuBarSettings(title_provider="claude", title_pct="7d"),
        claude_adapted={
            "active_email": "c@example.com",
            "active_usage": {"seven_day": {"pct": 95, "resets_at": "1970-01-01T00:00:01+00:00"}},
            "accounts": [],
        },
    )
    assert tray.controller_icon_spec(ctrl, now=1000.0) == ("?", tray.GREY)


def test_windows_menu_rows_include_antigravity_and_filter_macos_only():
    agy_adapted = {
        "active_email": "g@example.com",
        "active_usage": _agy_usage(),
        "accounts": [
            (1, "g@example.com", True, _agy_usage(), _agy_usage(), None, False, 1000.0, None, False)
        ],
    }
    ctrl = _make_controller(agy_adapted=agy_adapted)
    rows = tray.windows_menu_rows(ctrl)

    def _flatten(items):
        out = []
        for item in items:
            out.append(item)
            out.extend(_flatten(item.children))
        return out

    flat = _flatten(rows)
    labels = [r.label for r in flat]
    assert any("Antigravity" in lbl for lbl in labels)
    assert any("Gemini Models" in lbl for lbl in labels)
    assert any(lbl == "Manage Antigravity" for lbl in labels)
    # macOS-only popover and upgrade actions must be filtered out on Windows
    assert not any(r.action == "set_display" and r.args == ("style", "popover") for r in flat)
    assert not any(r.action == "start_upgrade" for r in flat)
    help_row = next(r for r in flat if r.action == "update_help")
    assert "9.9.9" in help_row.label
    ui = Mock()
    assert tray._activate_row(ctrl, ui, help_row, Mock())
    assert "Quit the tray" in ui.alert.call_args.args[1]
    assert not any(r.action == "set_launch_at_login" for r in flat)
    # Refresh now is default left-click action
    refresh_rows = [r for r in flat if r.action == "refresh"]
    assert len(refresh_rows) == 1 and refresh_rows[0].default is True


def test_activate_row_handles_confirm_quit_add_token_and_agy_actions():
    ctrl = Mock()
    ui = Mock()
    quits = []

    # Cancel confirm
    ui.confirm.return_value = False
    row = MenuRow("1  g@example.com", action="remove", args=("agy", 1), confirm="Remove Antigravity account 1?")
    assert tray._activate_row(ctrl, ui, row, lambda: quits.append(True)) is False
    ctrl.remove.assert_not_called()

    # Accept confirm
    ui.confirm.return_value = True
    assert tray._activate_row(ctrl, ui, row, lambda: quits.append(True)) is True
    ctrl.remove.assert_called_once_with("agy", 1)

    # Quit
    assert tray._activate_row(ctrl, ui, MenuRow("Quit", action="quit"), lambda: quits.append(True)) is True
    assert quits == [True]

    # Add login for Antigravity
    assert tray._activate_row(ctrl, ui, MenuRow("From current login", action="add_login", args=("agy",)), lambda: None) is True
    ctrl.add_login.assert_called_once_with("agy")

    # Add token prompts email + secret
    ui.prompt.side_effect = ["user@example.com", "sk-ant-oat01-secret"]
    assert tray._activate_row(ctrl, ui, MenuRow("From setup-token…", action="add_token"), lambda: None) is True
    ctrl.add_token.assert_called_once_with("user@example.com", "sk-ant-oat01-secret")


def test_missing_pystray_clean_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "pystray", None)
    with pytest.raises(ClaudeSwitchError, match="requires 'pystray' and 'Pillow'"):
        tray.run(Mock())


def test_second_instance_reports_distinct_exit(monkeypatch, capsys):
    monkeypatch.setitem(
        sys.modules,
        "pystray",
        SimpleNamespace(
            Icon=type("Icon", (), {"_on_notify": lambda *a: None, "_update_menu": lambda *a: None})
        ),
    )
    monkeypatch.setitem(sys.modules, "PIL", SimpleNamespace())
    mutex = Mock(return_value=None)
    monkeypatch.setattr(tray.windows_service, "acquire_mutex", mutex)
    assert tray.run(Mock()) == tray.EXIT_ALREADY_RUNNING
    assert capsys.readouterr().out == "ccswap tray is already running.\n"
    mutex.assert_called_once_with(r"Local\ccswap-tray")


def test_gui_main_supervisor_dispatch(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", ["ccswap-tray", "--supervise"])
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    program = ["C:/tools/ccswap-tray.exe"]
    monkeypatch.setattr(tray.windows_service, "resolve_gui_program", lambda: program)
    supervise = Mock(return_value=0)
    monkeypatch.setattr(tray.windows_service, "supervise", supervise)
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    handlers, level = tray.logger.handlers[:], tray.logger.level
    try:
        assert tray.gui_main() == 0
        supervise.assert_called_once_with(program)
    finally:
        tray.logger.handlers[:] = handlers
        tray.logger.setLevel(level)


def test_controller_open_log_windows_uses_explorer_or_startfile(monkeypatch, tmp_path):
    log = tmp_path / "claude-swap.log"
    ctrl = MenuBarController(
        SimpleNamespace(_logger=Mock(), _get_claude_config_path=lambda: tmp_path / ".claude.json"),
        tmp_path,
        log,
        notify=lambda *a: None,
        alert=lambda *a: None,
        providers={},
    )
    monkeypatch.setattr("ccswap.menubar_controller.sys.platform", "win32")
    run_mock = Mock()
    monkeypatch.setattr("ccswap.menubar_controller.subprocess.run", run_mock)
    startfile_mock = Mock()
    monkeypatch.setattr("ccswap.menubar_controller.os.startfile", startfile_mock, raising=False)

    # Missing file -> open parent directory via os.startfile
    ctrl.open_log()
    startfile_mock.assert_called_once_with(str(tmp_path))
    run_mock.assert_not_called()

    # Existing file -> explorer /select,<path>
    log.write_text("hi", encoding="utf-8")
    ctrl.open_log()
    run_mock.assert_called_once()
    assert run_mock.call_args.args[0] == ["explorer", f"/select,{log}"]


@pytest.mark.parametrize("flag", [None, "--install-service", "--service-status", "--uninstall-service"])
def test_windows_menubar_cli_dispatch(monkeypatch, capsys, flag):
    from ccswap import windows_service

    fake = Mock(return_value=SimpleNamespace(_is_running_in_container=lambda: False))
    monkeypatch.setattr(cli, "ClaudeAccountSwitcher", fake)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(sys, "argv", ["ccswap", "menubar"] + ([flag] if flag else []))
    run = Mock(return_value=0)
    monkeypatch.setattr(tray, "run", run)
    result = dict(
        installed=True,
        loaded=True,
        state="running",
        pid=123,
        was_loaded=True,
        removed_plist=True,
        registry="HKCU/Run/ccswap-tray",
        command="tray.exe --supervise",
        log="tray.log",
        startup_disabled=False,
    )
    calls = {}
    for name in ("install", "status", "uninstall"):
        calls[name] = Mock(return_value=result)
        monkeypatch.setattr(windows_service, name, calls[name])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    if flag is None:
        run.assert_called_once_with(fake.return_value)
        assert all(not call.called for call in calls.values())
    else:
        run.assert_not_called()
        expected = {
            "--install-service": "install",
            "--service-status": "status",
            "--uninstall-service": "uninstall",
        }[flag]
        calls[expected].assert_called_once_with()
        assert "tray.log" in capsys.readouterr().out


def test_windows_already_running_exit_propagates(monkeypatch):
    monkeypatch.setattr(cli, "ClaudeAccountSwitcher", Mock())
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(sys, "argv", ["ccswap", "menubar"])
    monkeypatch.setattr(tray, "run", lambda switcher: tray.EXIT_ALREADY_RUNNING)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 3


def _run_tray_harness(monkeypatch, tmp_path, *, quiesce_result=True, stop_result=True):
    """Run tray.run() with an in-memory fake pystray and fake MenuBarController."""
    events: list[tuple] = []
    notifications: list[tuple] = []
    started = threading.Event()
    stop_icon = threading.Event()

    class _FakeMenuItem:
        def __init__(self, text, action, **kwargs):
            self.text = text
            self.action = action
            self.kwargs = kwargs

    class _FakeMenu:
        SEPARATOR = object()

        def __init__(self, *items):
            self._items = items

        def __iter__(self):
            if len(self._items) == 1 and callable(self._items[0]):
                return iter(self._items[0]())
            return iter(self._items)

    class _FakeIcon:
        def __init__(self, name, icon, title):
            self.name = name
            self.icon = icon
            self.title = title
            self.menu = None
            self.visible = False

        def _on_notify(self, wparam, lparam):
            return None

        def _update_menu(self):
            return None

        def update_menu(self):
            self._update_menu()

        def remove_notification(self):
            return None

        def notify(self, message, title):
            notifications.append((title, message))

        def stop(self):
            stop_icon.set()

        def run(self, setup=None):
            if setup is not None:
                setup(self)
            stop_icon.wait(timeout=5)

    created_icon: list[_FakeIcon] = []

    class _FakePystray:
        Menu = _FakeMenu
        MenuItem = _FakeMenuItem

        class Icon(_FakeIcon):
            def __init__(self, name, icon, title):
                super().__init__(name, icon, title)
                created_icon.append(self)

    class _FakeController:
        def __init__(self, switcher, backup_dir, log_path, *, notify, alert, on_interval_changed=None):
            self.providers = PROVIDERS
            self.quota_display = QuotaDisplay()
            self.states = {pid: ProviderState(pid) for pid in PROVIDERS}
            self.settings = MenuBarSettings()
            self._lock = threading.Lock()
            self._calls = []
            self._on_main = lambda fn, *a: fn(*a)

        def start(self):
            started.set()

        def tick(self):
            with self._lock:
                calls, self._calls = self._calls, []
            for fn, args in calls:
                fn(*args)
            return False

        def refresh(self, *args):
            events.append(("refresh", args))

        def set_auto(self, pid, enabled):
            events.append(("set_auto", pid, enabled))
            return True

        def quiesce(self, wait=60):
            events.append(("quiesce", wait))
            return quiesce_result

        def stop(self, wait=0):
            events.append(("stop", wait))
            return stop_result

        def threshold(self):
            return 90

        def health(self):
            return ("Auto-switch off · usage read just now", False)

        def history(self):
            return []

        def title_provider(self):
            return "claude"

        def payload(self):
            return {
                "settings": {"threshold": 90, "claudeIntegrations": {}},
                "providers": [{"id": pid, "autoSwitch": None} for pid in PROVIDERS],
                "update": None,
            }

    monkeypatch.setitem(sys.modules, "pystray", _FakePystray)
    monkeypatch.setitem(sys.modules, "PIL", SimpleNamespace())
    monkeypatch.setattr(tray, "_render_icon", lambda spec: spec)
    monkeypatch.setattr(tray, "MenuBarController", _FakeController)
    monkeypatch.setattr(tray.windows_service, "acquire_mutex", lambda name: 1234)
    monkeypatch.setattr(tray.windows_service, "release_mutex", lambda handle: None)
    monkeypatch.delenv(tray.windows_service.QUIT_EVENT_ENV, raising=False)

    switcher = SimpleNamespace(backup_dir=tmp_path)
    return switcher, created_icon, started, events, notifications


def _find_menu_item(menu, predicate):
    for item in menu:
        if item is getattr(menu, "SEPARATOR", None) or not hasattr(item, "text"):
            continue
        if predicate(item):
            return item
        if hasattr(item.action, "__iter__"):
            found = _find_menu_item(item.action, predicate)
            if found is not None:
                return found
    return None


def test_run_executes_accepted_set_auto_before_quit(monkeypatch, tmp_path):
    switcher, created_icon, started, events, _ = _run_tray_harness(monkeypatch, tmp_path)
    result = []

    def drive():
        assert started.wait(timeout=5)
        icon = created_icon[0]
        toggle = _find_menu_item(icon.menu, lambda it: it.text == "Auto-switch Claude Code accounts")
        quit_item = _find_menu_item(icon.menu, lambda it: it.text == "Quit")
        assert toggle is not None and quit_item is not None
        # Click toggle immediately followed by Quit on the same UI thread
        toggle.action(icon, toggle)
        quit_item.action(icon, quit_item)

    driver = threading.Thread(target=drive, daemon=True)
    driver.start()
    result.append(tray.run(switcher))
    driver.join(timeout=5)

    assert result == [0]
    assert ("set_auto", "claude", True) in events
    assert events.index(("set_auto", "claude", True)) < events.index(("quiesce", tray.SHUTDOWN_DRAIN_SECONDS))


def test_run_quiesce_timeout_drains_engines_notifies_and_exits_nonzero(monkeypatch, tmp_path):
    monkeypatch.setattr(tray, "SHUTDOWN_DRAIN_SECONDS", 1)
    switcher, created_icon, started, events, notifications = _run_tray_harness(
        monkeypatch, tmp_path, quiesce_result=False, stop_result=True
    )

    def drive():
        assert started.wait(timeout=5)
        icon = created_icon[0]
        quit_item = _find_menu_item(icon.menu, lambda it: it.text == "Quit")
        assert quit_item is not None
        quit_item.action(icon, quit_item)

    driver = threading.Thread(target=drive, daemon=True)
    driver.start()
    code = tray.run(switcher)
    driver.join(timeout=5)

    assert code == tray.EXIT_QUIT_INCOMPLETE
    assert ("quiesce", 1) in events
    assert ("stop", 1) in events
    assert any("Quit drain timed out" in title for title, _ in notifications)


def test_supervisor_does_not_restart_after_user_quit_drain_timeout(monkeypatch, tmp_path):
    from ccswap import windows_service as service

    monkeypatch.setattr(service.sys, "platform", "win32")
    monkeypatch.setattr(service.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(service, "acquire_mutex", lambda name: 99)
    monkeypatch.setattr(service, "release_mutex", lambda handle: None)
    monkeypatch.setattr(service, "_tray_running", lambda: False)
    monkeypatch.setattr(service, "_process_identity", lambda pid: {"pid": pid, "created": 1000, "image": "ccswap-tray.exe"})
    monkeypatch.setattr(service, "_resume_process", lambda child: None)
    monkeypatch.setattr(service, "_StopEvent", lambda rec: SimpleNamespace(wait=lambda s=0: False, close=lambda: None))
    monkeypatch.setattr(service, "_NamedEvent", lambda name: SimpleNamespace(set=lambda: None, close=lambda: None))
    monkeypatch.setattr(service, "_Job", lambda: SimpleNamespace(assign=lambda c: None, terminate=lambda: None, close=lambda: None))

    launches = []

    def fake_popen(argv, **kwargs):
        launches.append(argv)
        return SimpleNamespace(pid=200, _handle=20, wait=lambda timeout=None: service.EXIT_QUIT_INCOMPLETE, kill=lambda: None)

    rc = service.supervise(["ccswap-tray.exe"], popen=fake_popen, sleep=lambda s: None, home=tmp_path)
    assert rc == service.EXIT_QUIT_INCOMPLETE
    assert len(launches) == 1

