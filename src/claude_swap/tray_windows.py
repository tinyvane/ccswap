"""Windows notification-area shell; GUI dependencies are imported only at run time."""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from claude_swap.dashboard_core import DashboardController, build_menu_model
from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.menubar import format_title, tightest_pct, _window_pct, _rolled_weekly_window
from claude_swap import windows_service

logger = logging.getLogger("claude-swap.tray")
EXIT_ALREADY_RUNNING = windows_service.EXIT_ALREADY_RUNNING
GREY = (110, 118, 129)
GREEN = (35, 145, 80)
AMBER = (190, 125, 20)
RED = (195, 50, 50)


def tray_tooltip(active_email, active_usage, settings, *, codex_snapshot=None, alias=None, now=None):
    now = time.time() if now is None else now
    title = format_title(active_email, active_usage, settings, now=now, alias=alias)
    if codex_snapshot and codex_snapshot.get("active_email"):
        usage = codex_snapshot.get("active_usage")
        name = codex_snapshot['active_email'].split('@', 1)[0]
        parts = []
        five = _window_pct(usage, "five_hour")
        weekly = None
        if isinstance(usage, dict):
            weekly = _rolled_weekly_window(usage.get("seven_day") or usage.get("weekly"), now)
        seven = _window_pct({"weekly": weekly}, "weekly")
        if five is not None:
            parts.append(f"5h {five:.0f}%")
        if seven is not None:
            parts.append(f"7d {seven:.0f}%")
        title += f"\nCodex: {name}" + (" " + " · ".join(parts) if parts else "")
    # szTip is 128 Windows UTF-16 code units, including the terminator.
    return title.encode("utf-16-le")[:254].decode("utf-16-le", errors="ignore")


def icon_spec(pct, threshold):
    if pct is None:
        return "?", GREY
    color = RED if pct >= threshold or pct >= 100 else GREEN if pct < 70 else AMBER
    return ("!" if pct >= 100 else f"{pct:.0f}"), color


def _dashboard_icon_spec(ctrl):
    if ctrl.settings.title_pct == "off":
        return "⇄", GREY
    usage = ctrl.snapshot.get("active_usage")
    if isinstance(usage, dict):
        usage = dict(usage)
        for key in ("seven_day", "weekly"):
            usage[key] = _rolled_weekly_window(usage.get(key), ctrl._now())
    mode = ctrl.settings.title_pct
    if mode == "5h":
        pct = _window_pct(usage, "five_hour")
    elif mode == "7d":
        pct = _window_pct(usage, "seven_day")
        if pct is None:
            pct = _window_pct(usage, "weekly")
    else:
        pct = tightest_pct(usage)
    return icon_spec(pct, ctrl._threshold())


def _render_icon(spec):
    from PIL import Image, ImageDraw, ImageFont

    text, color = spec
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, 63, 63), radius=13, fill=color)
    try:
        font = ImageFont.truetype("segoeuib.ttf", size=40)
    except OSError:
        font = ImageFont.load_default(size=40)
    box = draw.textbbox((0, 0), text, font=font)
    draw.text(((64 - box[2] + box[0]) / 2 - box[0],
               (64 - box[3] + box[1]) / 2 - box[1]), text, font=font, fill="white")
    return image


class WinUI:
    def __init__(self, icon, ui_lock):
        self.icon = icon
        self._ui_lock = ui_lock

    def notify(self, subtitle, message):
        with self._ui_lock:
            self.icon.remove_notification()
            self.icon.notify(message, f"ccswap — {subtitle}")

    def alert(self, message):
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, "ccswap", 0x30 | 0x10000 | 0x40000)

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
            self.alert("Token dialogs require tkinter. Run `ccswap add-token` in a terminal.")
            return None
        root = tkinter.Tk()
        try:
            root.withdraw()
            root.attributes("-topmost", True)
            return simpledialog.askstring(title, message, parent=root, show="*" if secret else "")
        finally:
            root.destroy()


def _menu(pystray, nodes, submit):
    def callback(action):
        def invoke(icon, item):
            submit(action)
        return invoke

    def checked(value):
        return lambda item: value

    return pystray.Menu(*[
        pystray.Menu.SEPARATOR if node.separator else pystray.MenuItem(
            node.label,
            _menu(pystray, node.children, submit) if node.children else callback(node.action),
            checked=checked(node.checked) if node.checked is not None else None,
            radio=node.radio, enabled=node.enabled,
            default=node.default,
        ) for node in nodes
    ])


class _PopupSafeMenuMixin:
    """Serialize native menu rebuilds against popup tracking."""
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
        # Inspected pystray 0.19.5 _win32.py: _update_menu destroys HMENU;
        # right-click _on_notify uses the existing handle (no rebuild).
        # Keep that handle AND its callback table alive through TrackPopupMenuEx
        # and callback dispatch. This also guards nested message-loop updates.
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

    def publish(self, nodes):
        items = tuple(_menu(self._pystray, nodes, self._submit))
        with self._lock:
            self._items = items


def run(switcher):
    try:
        import pystray
        import PIL
    except ImportError as exc:
        raise ClaudeSwitchError(
            "Tray mode requires 'pystray' and 'Pillow'. Install with: uv tool install 'ccswap[menubar]'"
        ) from exc
    # The popup guard depends on the private Windows backend hooks in 0.19.x.
    # Refuse an incompatible backend rather than risk destroying a live HMENU.
    if not all(callable(getattr(pystray.Icon, name, None)) for name in ("_on_notify", "_update_menu")):
        raise ClaudeSwitchError("Unsupported pystray backend: tray mode requires pystray>=0.19.5,<0.20 "
                               "with _on_notify and _update_menu hooks. Reinstall ccswap[menubar].")
    handle = windows_service.acquire_mutex(r"Local\ccswap-tray")
    if handle is None:
        logger.info("ccswap tray is already running.")
        print("ccswap tray is already running.")
        return EXIT_ALREADY_RUNNING
    from claude_swap.codex import CodexAccountSwitcher

    _ui_lock = threading.RLock()
    _wake = threading.Event()
    stopped = threading.Event()
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tray-action")
    icon = None
    ctrl = None
    ticker = None
    quit_event = None
    failed = []
    try:
        quit_name = os.environ.get(windows_service.QUIT_EVENT_ENV)
        if quit_name:
            quit_event = windows_service._NamedEvent(quit_name, open_existing=True)

        class TrayIcon(_PopupSafeMenuMixin, pystray.Icon):
            pass

        icon = TrayIcon("ccswap-tray", _render_icon(("?", GREY)), "ccswap")
        ui = WinUI(icon, _ui_lock)
        last_spec = None

        def action_worker(action):
            try:
                if not ctrl._stopped:
                    action()
            except Exception as exc:
                logger.exception("Tray action failed")
                ui.alert(str(exc))
            finally:
                if ctrl._stopped:
                    stopped.set()
                    icon.stop()
                _wake.set()

        def submit(action):
            if (action is not None and not stopped.is_set()
                    and (ctrl is None or not ctrl._stopped)):
                executor.submit(action_worker, action)
                _wake.set()

        ctrl = DashboardController(switcher, ui, codex_factory=CodexAccountSwitcher, post=submit)
        dynamic_menu = _DynamicMenu(pystray, submit)
        dynamic_menu.publish(build_menu_model(ctrl))
        icon.menu = dynamic_menu.menu  # Assign once, before the native loop starts.

        def apply(dirty):
            nonlocal last_spec
            spec = _dashboard_icon_spec(ctrl)
            snap = ctrl.snapshot
            title = tray_tooltip(snap['active_email'], snap['active_usage'], ctrl.settings,
                                 codex_snapshot=ctrl.codex_snapshot, alias=snap.get('active_alias'), now=ctrl._now())
            with _ui_lock:
                if spec != last_spec:
                    icon.icon = _render_icon(spec)
                    last_spec = spec
                if icon.title != title:
                    icon.title = title
                if dirty:
                    dynamic_menu.publish(build_menu_model(ctrl))
                    icon.update_menu()

        def tick_loop():
            quit_queued = False
            try:
                while not stopped.is_set():
                    _wake.wait(1)
                    _wake.clear()
                    if stopped.is_set():
                        break
                    if quit_event is not None and not quit_queued and quit_event.wait(0):
                        # Same action as the Quit menu: ordered behind any
                        # credential transaction already on the single worker.
                        submit(ctrl.shutdown)
                        quit_queued = True
                    if quit_queued or ctrl._stopped:
                        continue
                    dirty = ctrl.tick()
                    if ctrl.due_for_refresh():
                        ctrl.refresh_async()
                    apply(dirty)
            except Exception:
                logger.exception("Tray ticker failed")
                failed.append(True)
                stopped.set()
                icon.stop()

        def setup(icon):
            nonlocal ticker
            try:
                apply(True)
                icon.visible = True
                ticker = threading.Thread(target=tick_loop, daemon=True, name="tray-ticker")
                ticker.start()
            except Exception:
                logger.exception("Tray setup failed")
                failed.append(True)
                stopped.set()
                icon.stop()

        icon.run(setup=setup)
        return 1 if failed else 0
    finally:
        stopped.set()
        _wake.set()
        if ticker is not None:
            ticker.join(timeout=5)
        executor.shutdown(wait=True, cancel_futures=True)
        if ctrl is not None and not ctrl._stopped:
            ctrl.shutdown()
        if quit_event is not None:
            quit_event.close()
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
    # Only the child owns the rotating handler; the supervisor logs to stdout_log.
    handler = RotatingFileHandler(log, maxBytes=1024 * 1024, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    from claude_swap import cli

    sys.argv = ["ccswap", "menubar"]
    return cli.main()


if __name__ == "__main__":
    raise SystemExit(gui_main())
