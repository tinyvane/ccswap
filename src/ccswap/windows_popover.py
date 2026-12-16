"""Windows host for the same local page as the Mac menu bar popover.

WebView2 lives on its own STA. The tray continues to own the controller,
all account operations and shutdown. No browser server or Python JS API.
"""

from __future__ import annotations

import json
import logging
import os
import sysconfig
import threading
import time
from pathlib import Path

from ccswap.menubar_popover import BRIDGE_ACTIONS, POPOVER_SIZE, WEB_DIR

logger = logging.getLogger("ccswap.tray")
_HOST = "ccswap.invalid"
_PAGE = f"https://{_HOST}/index.html"
_ACTIONS = (BRIDGE_ACTIONS - {"upgrade", "setLaunchAtLogin"}) | {"dismiss", "setShowOnStartup"}
_PREFS = r"Software\ccswap\Tray"


def show_on_startup() -> bool:
    """A per-user Windows preference, independent of the Run entry."""
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PREFS) as key:
            value, kind = winreg.QueryValueEx(key, "ShowOnStartup")
            return kind == winreg.REG_DWORD and value == 1
    except OSError:
        return False


def set_show_on_startup(enabled: bool) -> bool:
    if not isinstance(enabled, bool) or os.name != "nt":
        return False
    import winreg

    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _PREFS) as key:
            winreg.SetValueEx(key, "ShowOnStartup", 0, winreg.REG_DWORD, int(enabled))
        return True
    except OSError:
        return False


def _message(source, raw):
    """Accept only the local, top-level page. Never log request bodies."""
    if source != _PAGE:
        return None
    try:
        body = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    action = body.get("action") if isinstance(body, dict) else None
    return body if isinstance(action, str) and action in _ACTIONS else None


def _bounds(x, y, work, scale):
    """Place near the click, clamped to the clicked screen's work area."""
    gap = round(8 * scale)
    width = min(round(POPOVER_SIZE[0] * scale), work.Width - 2 * gap)
    height = min(round(POPOVER_SIZE[1] * scale), work.Height - 2 * gap)
    left = x - width // 2
    top = y - height - gap if y >= work.Top + work.Height // 2 else y + gap
    return (max(work.Left + gap, min(left, work.Right - gap - width)),
            max(work.Top + gap, min(top, work.Bottom - gap - height)), width, height)


class WindowsPopover:
    """Preload in the background and reuse the hidden view between clicks."""

    def __init__(self, submit, unavailable):
        self.submit = submit
        self.unavailable = unavailable
        self.visible = False
        self._closing = threading.Event()
        self._thread = self._post = None
        self._requested = False
        self._at_startup = False

    def start(self, *, show=False):
        if self._thread is None and not self._closing.is_set():
            if show:
                self._at_startup = self._requested = True
            self._thread = threading.Thread(target=self._run, name="tray-popover", daemon=True)
            self._thread.start()

    def toggle(self):
        self._at_startup = False
        self._requested = True
        self.start()
        self.send("toggle")

    def send(self, kind, data=None):
        post = self._post
        if post is not None:
            try:
                post(kind, data)
            except Exception:
                if not self._closing.is_set():
                    logger.warning("Could not post to tray panel")

    def close(self):
        self._closing.set()
        self.send("stop")
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self):
        import ctypes

        ole = ctypes.windll.ole32
        initialized = ole.CoInitializeEx(None, 2) >= 0  # COINIT_APARTMENTTHREADED
        try:
            if hasattr(ctypes.windll.user32, "SetThreadDpiAwarenessContext"):
                ctypes.windll.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))  # per-monitor V2
            self._loop()
        except Exception:
            logger.exception("Could not start the WebView2 tray panel")
        finally:
            self.visible = False
            self._post = None
            if initialized:
                ole.CoUninitialize()
            if not self._closing.is_set():
                self.unavailable()

    def _loop(self):
        import ctypes

        import clr
        from webview.util import interop_dll_path

        # Use pywebview's packaged Microsoft SDK directly so only the local
        # page can post messages, with no HTTP server or injected RPC layer.
        arch = {"win-amd64": "win-x64", "win32": "win-x86", "win-arm64": "win-arm64"}
        native = Path(interop_dll_path(arch[sysconfig.get_platform()]))
        loader = ctypes.WinDLL(str(native / "WebView2Loader.dll"))
        clr.AddReference("System.Windows.Forms")
        clr.AddReference("System.Drawing")
        for name in ("Core", "WinForms"):
            clr.AddReference(interop_dll_path(f"Microsoft.Web.WebView2.{name}.dll"))

        from Microsoft.Web.WebView2.Core import CoreWebView2HostResourceAccessKind
        from Microsoft.Web.WebView2.WinForms import CoreWebView2CreationProperties, WebView2
        from System import Action
        from System.Drawing import Point
        from System.Windows.Forms import (
            Application, CloseReason, Cursor, DockStyle, Form, FormBorderStyle,
            FormStartPosition, Screen, Timer,
        )

        form = Form()
        form.Text = "ccswap"
        form.StartPosition = FormStartPosition.Manual
        form.FormBorderStyle = getattr(FormBorderStyle, "None")
        form.ShowInTaskbar = False
        form.TopMost = True
        web = WebView2()
        props = CoreWebView2CreationProperties()
        props.UserDataFolder = str(Path(os.environ["LOCALAPPDATA"]) / "ccswap" / "WebView2")
        props.IsInPrivateModeEnabled = True
        web.CreationProperties = props
        web.Dock = DockStyle.Fill
        web.AllowExternalDrop = False
        form.Controls.Add(web)
        hwnd = ctypes.c_void_p(form.Handle.ToInt64())
        corner = ctypes.c_int(2)  # DWMWCP_ROUND on Windows 11
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner), 4)
        timeout = Timer()
        timeout.Interval = 15000
        ready = False
        dismissed_at = 0.0

        def hide(*_):
            nonlocal dismissed_at
            if self.visible:
                self.visible = False
                dismissed_at = time.monotonic()
                form.Hide()
                send("hidden")

        def toggle():
            if not ready or not self._requested:
                return
            self._requested = False
            if self.visible:
                hide()
            elif time.monotonic() - dismissed_at > 0.3:
                # Deactivate can precede the icon's button-up on a second click.
                if self._at_startup:
                    work = Screen.PrimaryScreen.WorkingArea
                    point = Point(work.Right - 1, work.Bottom - 1)
                else:
                    point = Cursor.Position
                area = Screen.FromPoint(point).WorkingArea
                form.Location = point
                dpi = ctypes.windll.user32.GetDpiForWindow(hwnd) or 96
                form.SetBounds(*_bounds(point.X, point.Y, area, dpi / 96))
                self.visible = True
                self.submit({"action": "ready"})

        def send(kind, data=None):
            if kind == "stop":
                Application.ExitThread()
            elif kind == "toggle":
                toggle()
            elif ready:
                if kind == "render":
                    data = {**data, "showOnStartup": show_on_startup()}
                    if data.get("update"):
                        from ccswap.update_check import windows_update_hint

                        data["update"] = {**data["update"], "instructions": windows_update_hint()}
                message = json.dumps({"type": kind, "data": data}, allow_nan=False)
                web.CoreWebView2.PostWebMessageAsJson(message)
                if kind == "render" and self.visible and not form.Visible:
                    form.Show()
                    form.Activate()
                    web.Focus()

        def received(_, args):
            nonlocal ready
            body = _message(args.Source, args.WebMessageAsJson)
            if body is None:
                return
            if body["action"] == "ready":
                timeout.Stop()
                ready = True
                toggle()
            elif body["action"] == "dismiss":
                hide()
            elif self.visible:
                self.submit(body)

        def closing(_, args):
            if args.CloseReason == CloseReason.UserClosing and not self._closing.is_set():
                args.Cancel = True
                hide()

        def failed(*_):
            logger.warning("WebView2 tray panel unavailable")
            Application.ExitThread()

        def initialized(_, args):
            if not args.IsSuccess:
                failed()
                return
            core = web.CoreWebView2
            settings = core.Settings
            settings.AreBrowserAcceleratorKeysEnabled = False
            settings.AreDefaultContextMenusEnabled = False
            settings.AreDevToolsEnabled = False
            settings.AreHostObjectsAllowed = False
            settings.IsStatusBarEnabled = False
            settings.IsZoomControlEnabled = False
            settings.IsPasswordAutosaveEnabled = False
            settings.IsGeneralAutofillEnabled = False
            core.SetVirtualHostNameToFolderMapping(
                _HOST, str(WEB_DIR.resolve()), CoreWebView2HostResourceAccessKind.Deny,
            )
            core.NavigationStarting += lambda _, e: setattr(e, "Cancel", e.Uri != _PAGE)
            core.NewWindowRequested += lambda _, e: setattr(e, "Handled", True)
            core.DownloadStarting += lambda _, e: setattr(e, "Cancel", True)
            core.ProcessFailed += failed
            core.WebMessageReceived += received
            core.Navigate(_PAGE)

        form.Deactivate += hide
        form.FormClosing += closing
        timeout.Tick += failed
        web.CoreWebView2InitializationCompleted += initialized
        self._post = lambda kind, data: form.BeginInvoke(Action(lambda: send(kind, data)))
        try:
            if not self._closing.is_set():
                timeout.Start()
                web.EnsureCoreWebView2Async(None)
                Application.Run()
        finally:
            self._post = None
            timeout.Dispose()
            form.Dispose()
            del loader
