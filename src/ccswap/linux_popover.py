"""Linux tray dashboard. Run GTK in the system Python, outside uv's virtualenv.

Each open window has a private pair of pipes. The tray owns the controller and
all account operations. The GTK process only hosts the bundled page, and exits
on dismissal or when its parent closes the pipe (including an exec on update).
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import sys

logger = logging.getLogger("ccswap.tray")


class LinuxPopover:
    """Owned by the tray's asyncio loop. No GTK imports on the tray side."""

    def __init__(self, submit, unavailable):
        self.submit = submit
        self.unavailable = unavailable
        self.task = None
        self.writer = None

    @property
    def ready(self) -> bool:
        # Read once: the tray ticker can check while the event loop closes it.
        writer = self.writer
        return writer is not None and not writer.is_closing()

    def toggle(self, x=-1, y=-1):
        if self.task is not None and not self.task.done():
            if self.writer is not None:
                self.writer.close()
            return
        self.task = asyncio.create_task(self._run(x, y))

    async def close(self):
        if self.task is not None and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    def render(self, payload):
        if self.writer is not None:
            self._send(self.writer, "render", payload)

    @staticmethod
    def _send(writer, kind, data):
        if not writer.is_closing():
            writer.write((json.dumps([kind, data], allow_nan=False) + "\n").encode())

    async def _run(self, x, y):
        from ccswap.menubar_popover import BRIDGE_ACTIONS

        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "/usr/bin/python3", "-I", "-u", __file__, str(x), str(y),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            )
            ready = await asyncio.wait_for(proc.stdout.readline(), 12)
            if not ready or json.loads(ready) != {"action": "ready"}:
                raise RuntimeError("Dashboard failed to load")
            self.writer = proc.stdin

            def reply(result):
                # A late reply belongs to this window, never to its replacement.
                self._send(proc.stdin, "reply", result)

            self.submit({"action": "ready"}, reply)
            async for line in proc.stdout:
                body = json.loads(line)
                action = body.get("action") if isinstance(body, dict) else None
                if (isinstance(action, str) and action in BRIDGE_ACTIONS
                        and action not in ("ready", "setLaunchAtLogin", "setStyle")):
                    self.submit(body, reply)
            if await proc.wait() != 0:
                raise RuntimeError("Dashboard exited unexpectedly")
        except (OSError, ValueError, RuntimeError, asyncio.TimeoutError) as exc:
            # Never log the message body (e.g. addToken).
            logger.warning("Could not display the Linux dashboard (%s)", type(exc).__name__)
            self.unavailable()
        finally:
            self.writer = None
            if proc is not None:
                proc.stdin.close()
                if proc.returncode is None:
                    try:
                        await asyncio.wait_for(proc.wait(), 2)
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.wait()


def _gtk_main(x, y):
    import gi

    gi.require_version("Gdk", "3.0")
    gi.require_version("Gtk", "3.0")
    gi.require_version("WebKit2", "4.1")
    from gi.repository import Gdk, Gio, GLib, Gtk, WebKit2

    page = (Path(__file__).resolve().parent / "menubar_web/index.html").as_uri()
    window = Gtk.Window(title="ccswap")
    window.set_decorated(False)
    window.set_skip_taskbar_hint(True)
    window.set_skip_pager_hint(True)
    window.set_keep_above(True)
    window.set_type_hint(Gdk.WindowTypeHint.UTILITY)
    display = window.get_display()
    if (x, y) in ((-1, -1), (0, 0)):
        _, x, y = display.get_default_seat().get_pointer().get_position()
    area = display.get_monitor_at_point(x, y).get_workarea()
    width, height = min(410, area.width - 16), min(650, area.height - 16)
    left = max(area.x + 8, min(x - width // 2, area.x + area.width - width - 8))
    top = area.y + 8 if y < area.y + area.height // 2 else area.y + area.height - height - 8
    window.set_default_size(width, height)
    window.move(left, top)

    manager = WebKit2.UserContentManager()
    web = WebKit2.WebView(user_content_manager=manager, is_ephemeral=True)
    window.add(web)
    web.connect("context-menu", lambda *_: True)
    status = 0

    def fail(*_):
        nonlocal status
        status = 1
        Gtk.main_quit()
        return True

    def policy(_, decision, kind):
        if kind == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION or (
            kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION
            and decision.get_navigation_action().get_request().get_uri() != page
        ):
            decision.ignore()
            return True
        return False

    def posted(_, result):
        if web.get_uri() != page:
            return
        raw = result.get_js_value().to_json(0)
        if not raw:
            return
        body = json.loads(raw)
        if not isinstance(body, dict):
            return
        if body.get("action") == "dismiss":
            Gtk.main_quit()
        else:
            print(raw, flush=True)

    def painted(view, result):
        try:
            view.evaluate_javascript_finish(result)
        except GLib.Error:
            fail()
            return
        if not window.get_visible():
            window.show_all()
            window.present()
            web.grab_focus()

    # Async line reads keep GTK responsive even for a large account list.
    stream = Gio.DataInputStream.new(Gio.UnixInputStream.new(0, False))

    def received(source, result):
        line, _ = source.read_line_finish_utf8(result)
        if not line:
            Gtk.main_quit()
            return
        kind, data = json.loads(line)
        if kind in ("render", "reply") and web.get_uri() == page:
            script = f"window.ccswap.{kind}({json.dumps(data)});"
            web.evaluate_javascript(script, -1, None, None, None, painted)
        source.read_line_async(GLib.PRIORITY_DEFAULT, None, received)

    web.connect("decide-policy", policy)
    web.connect("load-failed", fail)
    web.connect("web-process-terminated", fail)
    manager.connect("script-message-received::ccswapLinux", posted)
    manager.register_script_message_handler("ccswapLinux")
    window.connect("destroy", lambda *_: Gtk.main_quit())
    window.connect("focus-out-event", lambda *_: Gtk.main_quit())
    stream.read_line_async(GLib.PRIORITY_DEFAULT, None, received)
    web.load_uri(page)
    Gtk.main()
    return status


if __name__ == "__main__":
    sys.exit(_gtk_main(int(sys.argv[1]), int(sys.argv[2])))
