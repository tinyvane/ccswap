"""Contract tests for the Linux StatusNotifierItem + DBusMenu shell and CLI dispatch."""

from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ccswap import cli, linux_service, tray_linux as tray
from ccswap.exceptions import ClaudeSwitchError
from ccswap.menubar import MenuBarSettings
from ccswap.menubar_classic import MenuRow
from ccswap.menubar_controller import MenuBarController, ProviderState
from ccswap.providers import PROVIDERS
from ccswap.quota_display import QuotaDirection, QuotaDisplay


def _make_controller(
    *,
    settings: MenuBarSettings | None = None,
    claude_adapted: dict | None = None,
    codex_adapted: dict | None = None,
    agy_adapted: dict | None = None,
    threshold: int = 90,
    attention: bool = False,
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
            self._attention = attention

        def threshold(self) -> int:
            return self._threshold_val

        def health(self) -> tuple[str, bool]:
            return (
                ("⚠ Auto-switch stopped, click to restart · usage read just now", True)
                if self._attention
                else ("Auto-switch off · usage read just now", False)
            )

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

        def title_label(self) -> str:
            spec = self.providers.get(self.title_provider())
            return spec.label if spec else "ccswap"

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


def test_tooltip_and_status_label_cover_all_providers():
    claude = {
        "active_email": "alice@example.com",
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
    head, body = tray.tray_tooltip(ctrl, now=1000.0)
    assert "alice" in head and "25%" in head and "50%" in head
    body_lines = body.splitlines()
    assert any("Codex:" in line and "5h 10%" in line and "7d 40%" in line for line in body_lines)
    assert any("Gemini:" in line and "5h 20%" in line and "7d 42%" in line for line in body_lines)

    # XAyatanaLabel omits the text icon glyph but carries live name and percentages.
    lbl = tray.status_label(ctrl, now=1000.0)
    assert lbl == "ccswap · alice · 25% · 50%"
    assert "⇄" not in lbl

    # Attention prefixes warning glyph.
    ctrl._attention = True
    assert tray.status_label(ctrl, now=1000.0).startswith("⚠ ccswap · ")

    # Switching title_provider to agy moves agy to primary without duplicating it in body.
    ctrl._attention = False
    ctrl.settings.title_provider = "agy"
    head_agy, body_agy = tray.tray_tooltip(ctrl, now=1000.0)
    assert "gem" in head_agy
    assert not any(line.startswith(("Antigravity:", "Gemini:")) for line in body_agy.splitlines())


def test_title_provider_falls_back_when_default_claude_has_no_accounts():
    agy_state = {
        "active_email": "gem@example.com",
        "active_alias": None,
        "active_usage": _agy_usage(gem_5h=20.0, gem_7d=42.0, claude_7d=80.0),
        "accounts": [],
    }
    ctrl = _make_controller(
        settings=MenuBarSettings(title_provider="claude", title_pct="both"),
        claude_adapted={"active_email": None, "active_usage": None, "accounts": []},
        agy_adapted=agy_state,
    )
    lbl = tray.status_label(ctrl, now=1000.0)
    assert "gem" in lbl and "20%" in lbl
    # For Antigravity, the numeric icon badge tracks Gemini Models (42%), not maxed 3p buckets.
    text, color, _ = tray.controller_icon_spec(ctrl, now=1000.0)
    assert text == "42" and color == tray.GREEN


@pytest.mark.parametrize(
    "pct,threshold,expected_text,color",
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
def test_icon_spec_boundaries(pct, threshold, expected_text, color):
    assert tray.icon_spec(pct, threshold) == (expected_text, color, False)


@pytest.mark.parametrize(
    "mode,expected_text",
    [("off", "⇄"), ("5h", "30"), ("7d", "80"), ("both", "80")],
)
def test_controller_icon_spec_claude_windows(mode, expected_text):
    ctrl = _make_controller(
        settings=MenuBarSettings(title_provider="claude", title_pct=mode),
        claude_adapted={
            "active_email": "c@example.com",
            "active_usage": {"five_hour": {"pct": 30}, "seven_day": {"pct": 80}},
            "accounts": [],
        },
    )
    assert tray.controller_icon_spec(ctrl, now=1000.0)[0] == expected_text


def test_linux_tray_follows_dashboard_quota_direction_but_preserves_warning_color():
    ctrl = _make_controller(
        settings=MenuBarSettings(title_provider="claude", title_pct="5h"),
        claude_adapted={"active_email": "c@example.com", "active_usage": {"five_hour": {"pct": 93}}},
    )
    ctrl.quota_display = QuotaDisplay(direction=QuotaDirection.REMAINING)
    assert tray.controller_icon_spec(ctrl) == ("7", tray.RED, False)
    assert "7% left" in tray.status_label(ctrl)
    assert "7% left" in tray.tray_tooltip(ctrl)[0]
    ctrl.states["claude"].adapted["active_usage"]["five_hour"]["pct"] = 0
    assert tray.controller_icon_spec(ctrl) == ("100", tray.GREEN, False)
    assert tray._text_segments("100") != tray._text_segments("10")


def test_controller_icon_spec_passed_reset_rolls_to_unknown():
    ctrl = _make_controller(
        settings=MenuBarSettings(title_provider="claude", title_pct="7d"),
        claude_adapted={
            "active_email": "c@example.com",
            "active_usage": {"seven_day": {"pct": 95, "resets_at": "1970-01-01T00:00:01+00:00"}},
            "accounts": [],
        },
    )
    assert tray.controller_icon_spec(ctrl, now=1000.0) == ("?", tray.GREY, False)


def test_render_icon_pixmaps_argb32_shape_and_nonempty():
    pixmaps = tray.render_icon_pixmaps(("45", tray.GREEN, False))
    assert [p[:2] for p in pixmaps] == [[22, 22], [32, 32], [64, 64]]
    for w, h, data in pixmaps:
        assert isinstance(data, bytes)
        assert len(data) == w * h * 4
        # Non-transparent pixels and crisp white glyph pixels must both exist.
        assert any(data[i] > 0 for i in range(0, len(data), 4))
        assert any(
            data[i] == 255 and data[i + 1] > 240 and data[i + 2] > 240 and data[i + 3] > 240
            for i in range(0, len(data), 4)
        )

    # Distinct digits produce distinct icons; attention dot also changes the icon.
    plain = tray.render_icon_pixmap(("45", tray.GREEN, False), 32)[2]
    other = tray.render_icon_pixmap(("64", tray.GREEN, False), 32)[2]
    attn = tray.render_icon_pixmap(("45", tray.GREEN, True), 32)[2]
    assert plain != other and plain != attn


def test_linux_menu_rows_keep_upgrade_and_filter_popover():
    agy_adapted = {
        "active_email": "g@example.com",
        "active_usage": _agy_usage(),
        "accounts": [
            (1, "g@example.com", True, _agy_usage(), _agy_usage(), None, False, 1000.0, None, False)
        ],
    }
    ctrl = _make_controller(agy_adapted=agy_adapted)
    rows = tray.linux_menu_rows(ctrl)
    assert rows[0].action == "open_dashboard"
    assert all(row.action != "open_dashboard" for row in tray.linux_menu_rows(ctrl, dashboard=False))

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
    # Linux exposes its own entry point, without the macOS style switch.
    assert not any(r.action == "set_display" and r.args == ("style", "popover") for r in flat)
    assert not any(r.action == "set_launch_at_login" for r in flat)
    # In-menu upgrade IS supported on Linux.
    assert any(r.action == "start_upgrade" for r in flat)


class _FakeVariant:
    def __init__(self, signature: str, value):
        self.signature = signature
        self.value = value


def test_dbus_menu_model_layout_properties_mnemonics_and_popup_deferral():
    model = tray.DBusMenuModel()
    rows = [
        MenuRow("Header info"),
        MenuRow("", separator=True),
        MenuRow("1  alice_dev@example.com  5h 20%", action="switch_to", args=("claude", 1), state=True),
        MenuRow(
            "Settings",
            children=(
                MenuRow("Show account name", action="set_display", args=("show_account_name", False), state=False),
            ),
        ),
        MenuRow("Quit", action="quit"),
    ]
    rev1 = model.publish(rows)
    assert rev1 == 2

    rev, root = model.get_layout(0, -1, [], _FakeVariant)
    assert rev == rev1
    root_id, root_props, children = root
    assert root_id == 0
    assert root_props["children-display"].value == "submenu"
    assert len(children) == 5

    # Inspect each child's encoded DBusMenu properties.
    c_header, c_sep, c_acct, c_settings, c_quit = [c.value for c in children]
    assert c_header[1]["enabled"].value is False
    assert c_sep[1]["type"].value == "separator"
    assert c_acct[1]["label"].value == "1  alice__dev@example.com  5h 20%"
    assert c_acct[1]["enabled"].value is True
    assert c_acct[1]["toggle-type"].value == "checkmark"
    assert c_acct[1]["toggle-state"].value == 1
    assert c_settings[1]["children-display"].value == "submenu"
    assert len(c_settings[2]) == 1

    # GetGroupProperties returns full properties for requested IDs.
    grouped = model.get_group_properties([c_acct[0], c_quit[0]], [], _FakeVariant)
    assert len(grouped) == 2
    assert grouped[0][1]["label"].value == "1  alice__dev@example.com  5h 20%"
    assert grouped[1][1]["label"].value == "Quit"

    # Clicking an actionable item returns its MenuRow.
    clicked, flushed = model.handle_event(c_acct[0], "clicked")
    assert clicked is not None and clicked.action == "switch_to" and clicked.args == ("claude", 1)
    assert flushed is None

    # Opening the menu defers updates until closed (popup-safe).
    assert model.handle_event(0, "opened") == (None, None)
    assert model.publish([MenuRow("Updated", action="refresh")]) is None
    assert model.about_to_show(0) is True

    # Closing flushes the deferred layout and allocates fresh IDs.
    old_quit_id = c_quit[0]
    clicked2, flushed_rev = model.handle_event(0, "closed")
    assert clicked2 is None and flushed_rev == rev1 + 1
    _, new_root = model.get_layout(0, -1, [], _FakeVariant)
    assert len(new_root[2]) == 1
    assert new_root[2][0].value[0] > old_quit_id

    # Root close (id=0) must clear nested submenu open state so updates never get stuck.
    assert model.handle_event(0, "opened") == (None, None)
    assert model.handle_event(999, "opened") == (None, None)
    assert model.publish([MenuRow("After nested close", action="refresh")]) is None
    _, flushed_nested = model.handle_event(0, "closed")
    assert flushed_nested == rev1 + 2


def test_activate_row_handles_confirm_quit_add_token_and_agy_actions():
    ctrl = Mock()
    ui = Mock()
    quits = []

    ui.confirm.return_value = False
    row = MenuRow("1  g@example.com", action="remove", args=("agy", 1), confirm="Remove Antigravity account 1?")
    assert tray._activate_row(ctrl, ui, row, lambda: quits.append(True)) is False
    ctrl.remove.assert_not_called()

    ui.confirm.return_value = True
    assert tray._activate_row(ctrl, ui, row, lambda: quits.append(True)) is True
    ctrl.remove.assert_called_once_with("agy", 1)

    assert tray._activate_row(ctrl, ui, MenuRow("Quit", action="quit"), lambda: quits.append(True)) is True
    assert quits == [True]

    assert tray._activate_row(ctrl, ui, MenuRow("From current login", action="add_login", args=("agy",)), lambda: None) is True
    ctrl.add_login.assert_called_once_with("agy")

    ui.prompt.side_effect = ["user@example.com", "sk-ant-oat01-secret"]
    assert tray._activate_row(ctrl, ui, MenuRow("From setup-token…", action="add_token"), lambda: None) is True
    ctrl.add_token.assert_called_once_with("user@example.com", "sk-ant-oat01-secret")


def test_linux_ui_dialogs_use_zenity_when_available(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if "--entry" in cmd:
            return SimpleNamespace(returncode=0, stdout="secret-val\n")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(tray.shutil, "which", lambda name: "/usr/bin/zenity" if name == "zenity" else None)
    monkeypatch.setattr(tray.subprocess, "run", fake_run)

    ui = tray.LinuxUI()
    assert ui.confirm("Remove account?", "Remove 1?", "Remove") is True
    assert "--question" in calls[0] and "--no-markup" in calls[0]
    assert ui.prompt("Add token", "Token:", secret=True) == "secret-val"
    assert "--entry" in calls[1] and "--hide-text" in calls[1]


def test_missing_dbus_fast_clean_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "dbus_fast", None)
    monkeypatch.setitem(sys.modules, "dbus_fast.aio", None)
    with pytest.raises(ClaudeSwitchError, match="requires 'dbus-fast'"):
        tray.run(SimpleNamespace(backup_dir=Path("/tmp")))


def test_second_instance_reports_distinct_exit(monkeypatch, tmp_path, capsys):
    # Ensure dbus_fast import succeeds even if stubbed, then hold menubar.lock.
    lock = tray._acquire_instance_lock(tmp_path)
    assert lock is not None
    try:
        assert tray.run(SimpleNamespace(backup_dir=tmp_path)) == tray.EXIT_ALREADY_RUNNING
        assert capsys.readouterr().out == "ccswap status bar is already running.\n"
    finally:
        lock.release()


def test_controller_open_log_linux_uses_xdg_open(monkeypatch, tmp_path):
    log = tmp_path / "claude-swap.log"
    ctrl = MenuBarController(
        SimpleNamespace(_logger=Mock(), _get_claude_config_path=lambda: tmp_path / ".claude.json"),
        tmp_path,
        log,
        notify=lambda *a: None,
        alert=lambda *a: None,
        providers={},
    )
    monkeypatch.setattr("ccswap.menubar_controller.sys.platform", "linux")
    popen_mock = Mock()
    monkeypatch.setattr("ccswap.menubar_controller.subprocess.Popen", popen_mock)

    # Missing file -> opens parent directory
    ctrl.open_log()
    assert popen_mock.call_args.args[0] == ["xdg-open", str(tmp_path)]

    # Existing file -> opens log file
    log.write_text("hi", encoding="utf-8")
    ctrl.open_log()
    assert popen_mock.call_args.args[0] == ["xdg-open", str(log)]


@pytest.mark.parametrize("flag", [None, "--classic", "--install-service", "--service-status", "--uninstall-service"])
def test_linux_menubar_cli_dispatch(monkeypatch, capsys, flag):
    fake = Mock(return_value=SimpleNamespace(_is_running_in_container=lambda: False))
    monkeypatch.setattr(cli, "ClaudeAccountSwitcher", fake)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(sys, "argv", ["ccswap", "menubar"] + ([flag] if flag else []))
    run_mock = Mock(return_value=0)
    monkeypatch.setattr(tray, "run", run_mock)
    result = dict(
        label="ccswap-menubar.service",
        installed=True,
        enabled=True,
        loaded=True,
        state="running",
        pid=4321,
        was_loaded=True,
        removed_unit=True,
        unit="/home/u/.config/systemd/user/ccswap-menubar.service",
        program=["/home/u/.local/bin/ccswap", "menubar"],
    )
    calls = {}
    for name in ("install", "status", "uninstall"):
        calls[name] = Mock(return_value=result)
        monkeypatch.setattr(linux_service, name, calls[name])

    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    if flag in (None, "--classic"):
        run_mock.assert_called_once_with(fake.return_value, **({"classic": True} if flag else {}))
        assert all(not call.called for call in calls.values())
    else:
        run_mock.assert_not_called()
        expected = {
            "--install-service": "install",
            "--service-status": "status",
            "--uninstall-service": "uninstall",
        }[flag]
        calls[expected].assert_called_once_with()
        out = capsys.readouterr().out
        if flag == "--uninstall-service":
            assert "removed" in out
        else:
            assert "ccswap-menubar.service" in out


def test_linux_already_running_exit_propagates(monkeypatch):
    monkeypatch.setattr(cli, "ClaudeAccountSwitcher", Mock())
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(sys, "argv", ["ccswap", "menubar"])
    monkeypatch.setattr(tray, "run", lambda switcher: tray.EXIT_ALREADY_RUNNING)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 3


def _run_linux_tray_harness(
    monkeypatch, tmp_path, *, quiesce_result=True, stop_result=True, on_register=None
):
    """Run tray_linux.run() against an in-memory fake D-Bus MessageBus and controller."""
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    events: list[tuple] = []
    notifications: list[tuple] = []
    started = threading.Event()
    exported: dict[str, object] = {}

    class _FakeBus:
        def __init__(self, **kwargs):
            self.connected = True
            self.handlers = []
            self.calls = []

        async def connect(self):
            return self

        def export(self, path, iface):
            exported[path] = iface

        def add_message_handler(self, handler):
            self.handlers.append(handler)

        async def call(self, msg):
            self.calls.append(msg)
            if msg.member == "Notify":
                notifications.append((msg.body[3], msg.body[4]))
            if msg.member == "RegisterStatusNotifierItem" and on_register:
                on_register(self)
            from dbus_fast import MessageType

            return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[])

        def disconnect(self):
            self.connected = False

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

        def title_label(self):
            return "Claude Code"

        def payload(self):
            return {
                "settings": {"threshold": 90, "claudeIntegrations": {}},
                "providers": [{"id": pid, "autoSwitch": None} for pid in PROVIDERS],
                "update": None,
            }

    import dbus_fast.aio

    monkeypatch.setattr(dbus_fast.aio, "MessageBus", _FakeBus)
    monkeypatch.setattr(tray, "MenuBarController", _FakeController)
    switcher = SimpleNamespace(backup_dir=tmp_path)
    return switcher, exported, started, events, notifications


def _dbus_call(iface, method_name: str, *args):
    """Invoke a dbus-fast @method() handler directly as MessageBus does."""
    fn = next(m.fn for m in iface._get_methods(iface) if m.name == method_name)
    return fn(iface, *args)


def _find_dbus_item_id(menu_iface, predicate):
    _rev, root = _dbus_call(menu_iface, "GetLayout", 0, -1, [])

    def walk(node):
        item_id, props, children = node
        label = props.get("label").value if "label" in props else ""
        if item_id != 0 and predicate(label, props):
            return item_id
        for child_var in children:
            found = walk(child_var.value)
            if found is not None:
                return found
        return None

    return walk(root)


@pytest.mark.parametrize("desktop", ["ubuntu:GNOME", "KDE"])
def test_only_gnome_replays_unchanged_label_when_watcher_returns(monkeypatch, tmp_path, desktop):
    from dbus_fast import MessageType, Variant

    label = "ccswap · test · 45%"
    changed = Mock()
    counts = []

    def quit_tray(menu):
        quit_id = _find_dbus_item_id(menu, lambda text, _: text == "Quit")
        _dbus_call(menu, "Event", quit_id, "clicked", Variant("i", 0), 0)

    def on_register(bus):
        sni, menu = exported[tray.SNI_PATH], exported[tray.MENU_PATH]
        if not sni.XAyatanaLabel:
            # The first watcher reads the layout, then gets a normal label update.
            _dbus_call(menu, "GetLayout", 0, -1, [])
            sni.apply_state(label=label)
            monkeypatch.setattr(sni, "emit_properties_changed", changed)
            watcher_back = SimpleNamespace(
                message_type=MessageType.SIGNAL, interface="org.freedesktop.DBus",
                member="NameOwnerChanged", body=[tray.WATCHER_BUS, "", ":1.42"],
            )
            loop = asyncio.get_running_loop()
            loop.call_later(2, quit_tray, menu)  # Bound the test if re-registration breaks.
            loop.call_soon(bus.handlers[0], watcher_back)
            return

        # Only the first root layout after reconnect should replay the label.
        for parent in (1, 0, 0):
            _dbus_call(menu, "GetLayout", parent, -1, [])
            counts.append(changed.call_count)
        quit_tray(menu)

    switcher, exported, *_ = _run_linux_tray_harness(monkeypatch, tmp_path, on_register=on_register)
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", desktop)
    monkeypatch.setattr(tray, "status_label", lambda _: label)
    assert tray.run(switcher, classic=True) == 0
    if desktop == "ubuntu:GNOME":
        assert counts == [0, 1, 1]
        changed.assert_called_once_with({"XAyatanaLabel": label}, [])
    else:
        assert counts == [0, 0, 0]
        changed.assert_not_called()


def test_dashboard_pipe_filters_actions_and_exits_on_dismissal(monkeypatch):
    # Exercise both pipes without a GTK installation or desktop session.
    start = asyncio.create_subprocess_exec

    async def launch(*args, **kwargs):
        return await start(sys.executable, "-u", "-c", """
import json, sys
print('{"action":"ready"}')
assert json.loads(input()) == ["render", {"providers": []}]
for action in ("setStyle", "setLaunchAtLogin", "unknown", "refresh"):
    print(json.dumps({"action": action}))
assert json.loads(input()) == ["reply", {"ok": True}]
assert not sys.stdin.read()
""", **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    actions = []
    unavailable = Mock()

    def submit(body, reply):
        actions.append(body["action"])
        if body["action"] == "ready":
            panel.render({"providers": []})
        elif body["action"] == "refresh":
            reply({"ok": True})
            panel.toggle()

    async def run():
        panel.toggle()
        await asyncio.wait_for(panel.task, 5)

    panel = tray.LinuxPopover(submit, unavailable)
    asyncio.run(run())
    unavailable.assert_not_called()
    assert actions == ["ready", "refresh"]
    assert not panel.ready


def test_dashboard_missing_runtime_keeps_tray_available(monkeypatch):
    async def missing(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(asyncio, "create_subprocess_exec", missing)
    submit, unavailable = Mock(), Mock()
    panel = tray.LinuxPopover(submit, unavailable)

    async def run():
        panel.toggle()
        await panel.task
        await panel.close()

    asyncio.run(run())
    unavailable.assert_called_once_with()
    submit.assert_not_called()
    assert not panel.ready


@pytest.mark.parametrize("ubuntu", [False, True])
def test_dashboard_shares_tray_refresh_and_action_queue(monkeypatch, tmp_path, ubuntu):
    from dbus_fast import Variant

    switcher, exported, started, events, _ = _run_linux_tray_harness(monkeypatch, tmp_path)
    if ubuntu:
        monkeypatch.setenv("XDG_CURRENT_DESKTOP", "ubuntu:GNOME")
        # A normal left click to open the panel, then a right click for Quit.
        monkeypatch.setattr(tray, "_right_button_down", Mock(side_effect=[False, True]))
    rendered = threading.Event()
    replied = threading.Event()

    class Panel:
        ready = False

        def __init__(self, submit, unavailable):
            self.submit = submit

        def toggle(self, x, y):
            events.append(("activate", x, y))
            self.ready = True
            self.submit({"action": "ready"}, None)

        def render(self, data):
            if rendered.is_set():
                return
            rendered.set()
            events.append(("render", data["settings"]["threshold"]))
            self.submit({"action": "toggleAuto", "provider": "claude", "enabled": True},
                        lambda result: replied.set() if result["ok"] else None)

        async def close(self):
            events.append(("close",))

    monkeypatch.setattr(tray, "LinuxPopover", Panel)

    def drive():
        assert started.wait(timeout=5)
        sni = exported[tray.SNI_PATH]
        _dbus_call(sni, "SecondaryActivate", 100, 10)
        menu = exported[tray.MENU_PATH]
        if ubuntu:
            _dbus_call(menu, "Event", 0, "opened", Variant("i", 0), 0)
        else:
            _dbus_call(sni, "Activate", 123, 12)
        replied.wait(timeout=5)
        _dbus_call(menu, "Event", 0, "opened", Variant("i", 0), 0)
        quit_id = _find_dbus_item_id(menu, lambda lbl, _: lbl == "Quit")
        _dbus_call(menu, "Event", quit_id, "clicked", Variant("i", 0), 0)

    driver = threading.Thread(target=drive, daemon=True)
    driver.start()
    assert tray.run(switcher) == 0
    driver.join(timeout=5)
    assert replied.is_set()
    assert [event for event in events if event[0] == "activate"] == [
        ("activate", -1, -1) if ubuntu else ("activate", 123, 12)
    ]
    assert ("refresh", (None, True)) in events
    assert ("refresh", ()) in events
    assert ("render", 90) in events
    assert events.index(("set_auto", "claude", True)) < events.index(("close",))


def test_ubuntu_redirects_only_root_open_and_releases_the_menu(monkeypatch):
    from dbus_fast import Variant

    model = tray.DBusMenuModel()
    opened = Mock(return_value=True)
    sni, menu = tray._build_dbus_interfaces(model, Mock(), Mock(), Mock(), on_menu_open=opened)
    changes = []
    monkeypatch.setattr(sni, "emit_properties_changed", lambda props, _: changes.append(props))
    # GNOME also calls AboutToShow during registration, before any user click.
    _dbus_call(menu, "AboutToShow", 0)
    _dbus_call(menu, "Event", 42, "opened", Variant("i", 0), 0)
    _dbus_call(menu, "Event", 42, "closed", Variant("i", 0), 0)
    opened.assert_not_called()
    _dbus_call(menu, "EventGroup", [[0, "opened", Variant("i", 0), 0]])
    opened.assert_called_once_with()
    assert changes == [{"Status": "Passive"}, {"Status": "Active"}]
    assert model.publish([MenuRow("Still updates")]) is not None


@pytest.mark.parametrize("classic", [False, True])
def test_ubuntu_classic_or_missing_webkit_keeps_text_menu(monkeypatch, tmp_path, classic):
    from dbus_fast import Variant

    switcher, exported, started, events, _ = _run_linux_tray_harness(monkeypatch, tmp_path)
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "ubuntu:GNOME")
    monkeypatch.setattr(tray, "_right_button_down", lambda: False)

    class MissingPanel:
        ready = False

        def __init__(self, submit, unavailable):
            self.unavailable = unavailable

        def toggle(self, x, y):
            events.append(("attempt",))
            self.unavailable()

        async def close(self):
            pass

    monkeypatch.setattr(tray, "LinuxPopover", MissingPanel)

    def drive():
        assert started.wait(timeout=5)
        menu = exported[tray.MENU_PATH]
        _dbus_call(menu, "Event", 0, "opened", Variant("i", 0), 0)
        _dbus_call(menu, "Event", 0, "closed", Variant("i", 0), 0)
        _dbus_call(menu, "Event", 0, "opened", Variant("i", 0), 0)
        quit_id = _find_dbus_item_id(menu, lambda lbl, _: lbl == "Quit")
        _dbus_call(menu, "Event", quit_id, "clicked", Variant("i", 0), 0)

    driver = threading.Thread(target=drive, daemon=True)
    driver.start()
    assert tray.run(switcher, classic=classic) == 0
    driver.join(timeout=5)
    assert events.count(("attempt",)) == (0 if classic else 1)


def test_run_executes_accepted_set_auto_before_quit(monkeypatch, tmp_path):
    from dbus_fast import Variant

    switcher, exported, started, events, _ = _run_linux_tray_harness(monkeypatch, tmp_path)

    def drive():
        assert started.wait(timeout=5)
        menu = exported[tray.MENU_PATH]
        # Opening the menu pins the layout while the ticker republishes it.
        _dbus_call(menu, "Event", 0, "opened", Variant("i", 0), 0)
        toggle_id = _find_dbus_item_id(menu, lambda lbl, _: lbl == "Auto-switch Claude Code accounts")
        assert toggle_id is not None
        _dbus_call(menu, "Event", toggle_id, "clicked", Variant("i", 0), 0)
        _dbus_call(menu, "Event", 0, "opened", Variant("i", 0), 0)
        quit_id = _find_dbus_item_id(menu, lambda lbl, _: lbl == "Quit")
        assert quit_id is not None
        _dbus_call(menu, "Event", quit_id, "clicked", Variant("i", 0), 0)

    driver = threading.Thread(target=drive, daemon=True)
    driver.start()
    code = tray.run(switcher)
    driver.join(timeout=5)

    assert code == 0
    assert ("set_auto", "claude", True) in events
    assert events.index(("set_auto", "claude", True)) < events.index(("quiesce", tray.SHUTDOWN_DRAIN_SECONDS))
    # Restart marker must be cleaned up on exit.
    assert not (tmp_path / tray.RESTART_MARKER).exists()


def test_run_quiesce_timeout_drains_engines_notifies_and_exits_nonzero(monkeypatch, tmp_path):
    from dbus_fast import Variant

    monkeypatch.setattr(tray, "SHUTDOWN_DRAIN_SECONDS", 1)
    switcher, exported, started, events, notifications = _run_linux_tray_harness(
        monkeypatch, tmp_path, quiesce_result=False, stop_result=True
    )

    def drive():
        assert started.wait(timeout=5)
        menu = exported[tray.MENU_PATH]
        _dbus_call(menu, "Event", 0, "opened", Variant("i", 0), 0)
        quit_id = _find_dbus_item_id(menu, lambda lbl, _: lbl == "Quit")
        assert quit_id is not None
        _dbus_call(menu, "Event", quit_id, "clicked", Variant("i", 0), 0)

    driver = threading.Thread(target=drive, daemon=True)
    driver.start()
    code = tray.run(switcher)
    driver.join(timeout=5)

    assert code == tray.EXIT_QUIT_INCOMPLETE
    assert ("quiesce", 1) in events
    assert ("stop", 1) in events
    assert any("Quit drain timed out" in title for title, _ in notifications)
