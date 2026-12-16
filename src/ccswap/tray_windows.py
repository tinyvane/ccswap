"""Windows notification-area shell over the shared menu bar controller.

GUI dependencies and Windows APIs are loaded only when the shell runs.
The ticker owns controller refresh/tick calls; menu actions run in FIFO order
on one worker and post their follow-up work back to that ticker.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from ccswap import agy_autoswitch, menubar, menubar_classic, menubar_popover, oauth, windows_service
from ccswap.exceptions import ClaudeSwitchError
from ccswap.menubar_controller import MenuBarController
from ccswap.quota_display import QuotaDirection
from ccswap.windows_popover import WindowsPopover, set_show_on_startup, show_on_startup

logger = logging.getLogger("ccswap.tray")
EXIT_ALREADY_RUNNING = windows_service.EXIT_ALREADY_RUNNING
EXIT_QUIT_INCOMPLETE = windows_service.EXIT_QUIT_INCOMPLETE
SHUTDOWN_DRAIN_SECONDS = 60
GREY = (110, 118, 129)
GREEN = (35, 145, 80)
AMBER = (190, 125, 20)
RED = (195, 50, 50)


def _live_pct(window, now):
    if not isinstance(window, dict) or oauth.window_reset_passed(window, now):
        return None
    pct = window.get("pct")
    return pct if isinstance(pct, (int, float)) and not isinstance(pct, bool) else None


def tray_tooltip(controller, *, now=None) -> str:
    now = time.time() if now is None else now
    primary_pid = controller.title_provider()
    primary = controller.states.get(primary_pid)
    active = (primary.adapted if primary else None) or {}
    lines = [menubar.format_title(
        active.get("active_email"), active.get("active_usage"), controller.settings,
        now=now, alias=active.get("active_alias"), attention=controller.health()[1],
        mode=controller.quota_display,
    )]
    for pid, state in controller.states.items():
        adapted = state.adapted or {}
        email = adapted.get("active_email")
        if pid == primary_pid or email is None:
            continue
        usage = adapted.get("active_usage")
        windows = usage if isinstance(usage, dict) else {}
        short_name = adapted.get("active_alias") or email.split("@", 1)[0]
        label = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}.get(pid, pid)
        five = _live_pct(windows.get("five_hour"), now)
        seven = _live_pct(windows.get("seven_day") or windows.get("weekly"), now)
        if pid == "agy":
            gemini = agy_autoswitch.gemini_windows(usage, now)
            if gemini:
                label = "Gemini"
                # gemini_windows owns the interpretation of unused/reset buckets.
                figures = {name: pct for name, pct, _reset in gemini}
                five, seven = figures.get("5h"), figures.get("Weekly")
            else:
                five = menubar._scoped_max(usage, "5h", now)
                seven = menubar._scoped_max(usage, "weekly", now)
        five_text = controller.quota_display.label(five)
        seven_text = controller.quota_display.label(seven)
        name = f"{short_name} " if controller.settings.show_account_name else ""
        lines.append(f"{label}: {name}5h {five_text} · 7d {seven_text}")
    # szTip has 128 UTF-16 code units including its terminator. Decoding with
    # ignore drops only the trailing half of a surrogate pair at the boundary.
    return "\n".join(lines).encode("utf-16-le", errors="replace")[:254].decode("utf-16-le", errors="ignore")


def icon_spec(pct, threshold):
    if pct is None:
        return "?", GREY
    color = RED if pct >= threshold or pct >= 100 else GREEN if pct < 70 else AMBER
    return ("!" if pct >= 100 else f"{pct:.0f}"), color


def controller_icon_spec(controller, *, now=None):
    mode = controller.settings.title_pct
    if mode == "off":
        return "⇄", GREY
    now = time.time() if now is None else now
    state = controller.states.get(controller.title_provider())
    adapted = (state.adapted if state else None) or {}
    usage = adapted.get("active_usage") if adapted.get("active_email") is not None else None
    windows = usage if isinstance(usage, dict) else {}
    five_window = windows.get("five_hour")
    seven_window = windows.get("seven_day") or windows.get("weekly")
    five, seven = _live_pct(five_window, now), _live_pct(seven_window, now)
    if mode == "5h":
        pct = five if five is not None else menubar._scoped_max(usage, "5h", now)
    elif mode == "7d":
        pct = seven if seven is not None else menubar._scoped_max(usage, "weekly", now)
    elif isinstance(windows.get("rejected"), dict):
        pct = 100
    else:
        values = [five, seven]
        if not any(isinstance(w, dict) for w in (five_window, seven_window)):
            values = [menubar._scoped_max(usage, duration, now) for duration in ("5h", "weekly")]
        live = [p for p in values if p is not None]
        pct = max(live) if live else None
    text, color = icon_spec(pct, controller.threshold() or 90)
    if pct is not None and controller.quota_display.direction == QuotaDirection.REMAINING:
        text = f"{controller.quota_display.percent(pct):.0f}"
    return text, color


@dataclass(frozen=True)
class TrayMenuRow(menubar_classic.MenuRow):
    default: bool = False


def windows_menu_rows(controller, *, panel=False) -> list[TrayMenuRow]:
    open_on_click = panel and controller.settings.style == "popover"

    def convert(rows):
        result = []
        for row in rows:
            if row.action == "start_upgrade":
                result.append(TrayMenuRow(f"{row.label} — instructions…", action="update_help"))
                continue
            if (row.action == "set_display" and row.args == ("style", "popover")
                    or row.action == "set_launch_at_login"  # macOS Login Items only
                    or row.action is None and row.label == "Updating ccswap…"):
                continue
            result.append(TrayMenuRow(
                row.label, action=row.action, args=row.args, state=row.state,
                tooltip=row.tooltip, children=tuple(convert(row.children)),
                separator=row.separator, confirm=row.confirm,
                default=row.action == "refresh" and not open_on_click,
            ))
        return result

    rows = convert(menubar_classic.menu_spec(controller))
    if panel:
        rows.insert(0, TrayMenuRow("Open dashboard", action="open_panel", default=open_on_click))
    return rows


def _activate_row(controller, ui, row, on_quit) -> bool:
    if row.action == "update_help":
        from ccswap.update_check import windows_update_hint

        ui.alert("Update ccswap", windows_update_hint())
        return True
    if row.confirm and not ui.confirm("Remove account?", row.confirm, "Remove"):
        return False
    if row.action == "quit":
        on_quit()
        return True
    if row.action == "add_token" and not row.args:
        email = ui.prompt("Add account from setup-token", "Email for this token (optional):")
        if email is None:
            return False
        token = ui.prompt("Add account from setup-token", "Setup token (sk-ant-oat01-…):", secret=True)
        if token is None or not token.strip():
            return False
        controller.add_token(email.strip(), token.strip())
        return True
    if row.action is None:
        return False
    getattr(controller, row.action)(*row.args)
    return True


def _render_icon(spec):
    from PIL import Image, ImageDraw, ImageFont

    text, color = spec
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, 63, 63), radius=13, fill=color)
    size = 31 if len(text) > 2 else 40
    try:
        font = ImageFont.truetype("segoeuib.ttf", size=size)
    except OSError:
        font = ImageFont.load_default(size=size)
    box = draw.textbbox((0, 0), text, font=font)
    draw.text(((64 - box[2] + box[0]) / 2 - box[0],
               (64 - box[3] + box[1]) / 2 - box[1]), text, font=font, fill="white")
    return image


class WinUI:
    def __init__(self, icon, ui_lock):
        self.icon, self._ui_lock = icon, ui_lock

    def notify(self, title, subtitle, message):
        with self._ui_lock:
            self.icon.remove_notification()
            self.icon.notify(message, f"{title} — {subtitle}")

    def alert(self, title, message):
        # Alerts may be delivered by tick(); never block quota refresh or quit
        # handling on a modal dialog that the user might leave open.
        def show():
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, message, title, 0x30 | 0x10000 | 0x40000)

        threading.Thread(target=show, daemon=True, name="tray-alert").start()

    def confirm(self, title, message, ok_label):
        import ctypes

        return ctypes.windll.user32.MessageBoxW(
            None, message, title, 0x01 | 0x20 | 0x10000 | 0x40000,
        ) == 1

    def prompt(self, title, message, secret=False):
        try:
            import tkinter
            from tkinter import simpledialog
        except ImportError:
            self.alert("ccswap", "Token dialogs require tkinter. Run `ccswap add-token` in a terminal.")
            return None
        root = tkinter.Tk()
        try:
            root.withdraw()
            root.attributes("-topmost", True)
            return simpledialog.askstring(title, message, parent=root, show="*" if secret else "")
        finally:
            root.destroy()


def _menu(pystray, rows, submit):
    def callback(row):
        def invoke(icon, item):
            submit(row)
        return invoke

    def checked(value):
        return lambda item: value

    return pystray.Menu(*[
        pystray.Menu.SEPARATOR if row.separator else pystray.MenuItem(
            row.label,
            _menu(pystray, row.children, submit) if row.children else callback(row),
            checked=checked(row.state) if row.state is not None else None,
            enabled=bool(row.children or row.action), default=row.default,
        ) for row in rows
    ])


class _PopupSafeMenuMixin:
    """Keep a native menu and its callbacks alive throughout popup tracking."""

    def __init__(self, *args, **kwargs):
        self._menu_lock = threading.RLock()
        self._popup_open = False
        self._menu_pending = False
        super().__init__(*args, **kwargs)

    def _update_menu(self):
        with self._menu_lock:
            if self._popup_open:
                self._menu_pending = True
                return
            super()._update_menu()
            self._menu_pending = False

    def _on_notify(self, wparam, lparam):
        # pystray 0.19.x destroys HMENU in _update_menu; the right-click
        # handler uses that handle until TrackPopupMenuEx and dispatch finish.
        with self._menu_lock:
            was_open = self._popup_open
            self._popup_open = True
        try:
            return super()._on_notify(wparam, lparam)
        finally:
            with self._menu_lock:
                self._popup_open = was_open
                if self._menu_pending and not self._popup_open:
                    self._update_menu()


class _DynamicMenu:
    def __init__(self, pystray, submit):
        self._pystray, self._submit = pystray, submit
        self._lock = threading.Lock()
        self._items = ()
        self.menu = pystray.Menu(self.items)

    def items(self):
        with self._lock:
            return iter(self._items)

    def publish(self, rows):
        items = tuple(_menu(self._pystray, rows, self._submit))
        with self._lock:
            self._items = items


def run(switcher, *, classic=False):
    try:
        import pystray
        import PIL  # noqa: F401 - report a missing extra before taking the mutex
    except ImportError as exc:
        raise ClaudeSwitchError(
            "Tray mode requires 'pystray' and 'Pillow'. Install with: uv tool install 'ccswap[menubar]'"
        ) from exc
    if not all(callable(getattr(pystray.Icon, name, None)) for name in ("_on_notify", "_update_menu")):
        raise ClaudeSwitchError(
            "Unsupported pystray backend: tray mode requires pystray>=0.19.5,<0.20 "
            "with _on_notify and _update_menu hooks. Reinstall ccswap[menubar]."
        )
    handle = windows_service.acquire_mutex(r"Local\ccswap-tray")
    if handle is None:
        logger.info("ccswap tray is already running.")
        print("ccswap tray is already running.")
        return EXIT_ALREADY_RUNNING

    ui_lock = threading.RLock()
    state_lock = threading.RLock()
    submit_lock = threading.Lock()
    wake = threading.Event()
    stopped = threading.Event()
    closing = threading.Event()
    interval_changed = threading.Event()
    menu_dirty = threading.Event()
    panel_failed = threading.Event()
    executor = None
    icon = controller = ticker = quit_event = panel = None
    failed = []
    drain_incomplete = False
    drained = False
    try:
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tray-action")
        quit_name = os.environ.get(windows_service.QUIT_EVENT_ENV)
        if quit_name:
            quit_event = windows_service._NamedEvent(quit_name, open_existing=True)

        class TrayIcon(_PopupSafeMenuMixin, pystray.Icon):
            pass

        icon = TrayIcon("ccswap-tray", _render_icon(("?", GREY)), "ccswap")
        ui = WinUI(icon, ui_lock)

        def on_interval_changed(_seconds):
            interval_changed.set()
            wake.set()

        controller = MenuBarController(
            switcher, switcher.backup_dir, switcher.backup_dir / "claude-swap.log",
            notify=ui.notify, alert=ui.alert, on_interval_changed=on_interval_changed,
        )

        def on_main(fn, *args):
            # The Windows shell's controller thread is the ticker, not the
            # native message-loop thread recognized by the default _on_main.
            if threading.current_thread() is ticker:
                fn(*args)
            else:
                with controller._lock:
                    controller._calls.append((fn, args))
                wake.set()

        controller._on_main = on_main

        def quiesce():
            nonlocal drained, drain_incomplete
            with state_lock:
                if not controller.quiesce(wait=SHUTDOWN_DRAIN_SECONDS):
                    logger.warning(
                        "Tray quit drain timed out after %ss; waiting for engines to stop",
                        SHUTDOWN_DRAIN_SECONDS,
                    )
                    try:
                        ui.notify(
                            "ccswap",
                            "Quit drain timed out",
                            f"An account operation did not finish within {SHUTDOWN_DRAIN_SECONDS}s. "
                            "Run `ccswap list` to check account state.",
                        )
                    except Exception:
                        logger.exception("Could not display the quit-timeout notification")
                    if not controller.stop(wait=SHUTDOWN_DRAIN_SECONDS):
                        logger.warning(
                            "Tray auto-switch engines did not stop within %ss",
                            SHUTDOWN_DRAIN_SECONDS,
                        )
                    drain_incomplete = True
                drained = True

        def shutdown():
            try:
                quiesce()
            except Exception:
                logger.exception("Tray shutdown failed")
                failed.append(True)
            finally:
                stopped.set()
                wake.set()
                icon.stop()

        def request_quit():
            with submit_lock:
                if closing.is_set():
                    return
                closing.set()
                # FIFO: all already accepted manual operations and settings
                # writes finish before refresh workers and engines are joined.
                executor.submit(shutdown)
            wake.set()

        _STATE_LOCK_ACTIONS = frozenset(
            {"set_display", "set_auto", "restart_engine", "set_threshold",
             "set_quota_display", "toggle_quota_label", "toggle_claude_integration"}
        )

        def action_worker(row):
            try:
                if row.action == "refresh":
                    controller._on_main(controller.refresh, *row.args)
                elif row.action in _STATE_LOCK_ACTIONS:
                    with state_lock:
                        if _activate_row(controller, ui, row, request_quit):
                            menu_dirty.set()
                else:
                    if _activate_row(controller, ui, row, request_quit):
                        menu_dirty.set()
            except Exception as exc:
                logger.exception("Tray action failed")
                ui.alert("ccswap", str(exc))
            finally:
                wake.set()

        def panel_worker(body):
            # Slow account operations use the same FIFO as the native menu.
            # Never hold the ticker lock over an I/O call or a remove prompt.
            slow = body["action"] in menubar_popover.BACKGROUND_ACTIONS or body["action"] in (
                "toggleDisabled", "openLog",
            )
            if body["action"] == "setShowOnStartup":
                result = {"action": body["action"], "ok": set_show_on_startup(body.get("value"))}
            else:
                with nullcontext() if slow else state_lock:
                    result = menubar_popover.dispatch(
                        controller, body, confirm=lambda title, msg: ui.confirm(title, msg, "Remove"),
                    )
            if result is not None:
                panel.send("reply", result)
                menu_dirty.set()
                wake.set()

        def submit_page(body):
            action = body["action"]
            if action == "quit":
                request_quit()
                return
            with submit_lock:
                if closing.is_set() or stopped.is_set():
                    return
                if action == "ready":
                    # Paced refresh on open. An explicit refresh requests a full pass.
                    on_main(controller.refresh)
                elif action == "refresh":
                    on_main(panel_worker, body)
                else:
                    executor.submit(panel_worker, body)

        def panel_unavailable():
            panel_failed.set()
            menu_dirty.set()
            wake.set()
            ui.notify("ccswap", "Using classic menu", "The dashboard requires Microsoft Edge WebView2.")

        if not classic and sys.platform == "win32":
            panel = WindowsPopover(submit_page, panel_unavailable)

        def rows():
            return windows_menu_rows(controller, panel=panel is not None and not panel_failed.is_set())

        def submit(row):
            if row.action == "quit":
                request_quit()
                return
            with submit_lock:
                if row.action is not None and not closing.is_set() and not stopped.is_set():
                    if row.action == "open_panel":
                        panel.toggle()
                    else:
                        executor.submit(action_worker, row)

        dynamic_menu = _DynamicMenu(pystray, submit)
        dynamic_menu.publish(rows())
        icon.menu = dynamic_menu.menu
        last_spec = None

        def apply(dirty):
            nonlocal last_spec
            spec = controller_icon_spec(controller)
            title = tray_tooltip(controller)
            with ui_lock:
                if spec != last_spec:
                    icon.icon = _render_icon(spec)
                    last_spec = spec
                if icon.title != title:
                    icon.title = title
                if dirty:
                    dynamic_menu.publish(rows())
                    icon.update_menu()
            if dirty and panel is not None and panel.visible:
                panel.send("render", controller.payload())

        def tick_loop():
            try:
                with state_lock:
                    if not closing.is_set():
                        controller.start()
                        apply(True)
                next_refresh = time.monotonic() + controller.settings.refresh_interval
                while not stopped.is_set():
                    wake.wait(1)
                    wake.clear()
                    if stopped.is_set():
                        break
                    if quit_event is not None and quit_event.wait(0):
                        request_quit()
                    if closing.is_set():
                        continue
                    with state_lock:
                        if closing.is_set():
                            continue
                        dirty = controller.tick()
                        if menu_dirty.is_set():
                            menu_dirty.clear()
                            dirty = True
                        now = time.monotonic()
                        if interval_changed.is_set():
                            interval_changed.clear()
                            next_refresh = now + controller.settings.refresh_interval
                        if now >= next_refresh:
                            controller.refresh()
                            next_refresh = now + controller.settings.refresh_interval
                            dirty = True
                        apply(dirty)
            except Exception:
                logger.exception("Tray ticker failed")
                failed.append(True)
                request_quit()

        def setup(_icon):
            nonlocal ticker
            try:
                if panel is not None and getattr(icon, "_hwnd", None):
                    show = show_on_startup()
                    if show or controller.settings.style == "popover":
                        panel.start(show=show)
                icon.visible = True
                ticker = threading.Thread(target=tick_loop, daemon=True, name="tray-ticker")
                ticker.start()
            except Exception:
                logger.exception("Tray setup failed")
                failed.append(True)
                request_quit()

        icon.run(setup=setup)
        if failed:
            return 1
        return EXIT_QUIT_INCOMPLETE if drain_incomplete else 0
    finally:
        closing.set()
        stopped.set()
        wake.set()
        try:
            try:
                if ticker is not None and ticker.is_alive():
                    ticker.join()
                if executor is not None:
                    executor.shutdown(wait=True)  # never cancel accepted credential writes
            finally:
                if controller is not None:
                    try:
                        if not drained:
                            quiesce()
                    finally:
                        controller.stop()
        finally:
            try:
                if panel is not None:
                    panel.close()
                if quit_event is not None:
                    quit_event.close()
            finally:
                windows_service.release_mutex(handle)


def gui_main():
    if sys.platform != "win32":
        raise SystemExit("The tray app is only available on Windows.")
    log = Path.home() / ".claude-swap-backup" / "tray.log"
    log.parent.mkdir(parents=True, exist_ok=True)

    def exception_hook(kind, value, tb):
        logger.critical("Uncaught tray exception", exc_info=(kind, value, tb))

    sys.excepthook = exception_hook
    threading.excepthook = lambda args: exception_hook(args.exc_type, args.exc_value, args.exc_traceback)
    if "--supervise" in sys.argv[1:]:
        return windows_service.supervise(windows_service.resolve_gui_program())
    stdout_log = windows_service._stdout_log(log)
    if sys.stdout is None or sys.stderr is None:
        stream = stdout_log.open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = stream
        if sys.stderr is None:
            sys.stderr = stream
    handler = RotatingFileHandler(log, maxBytes=1024 * 1024, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    from ccswap import cli

    sys.argv = ["ccswap", "menubar"]
    return cli.main()


if __name__ == "__main__":
    raise SystemExit(gui_main())
