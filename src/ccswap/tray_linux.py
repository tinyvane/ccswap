"""Linux (Ubuntu GNOME / KDE / XFCE / Waybar) status-bar shell over MenuBarController.

Implements the freedesktop / KDE StatusNotifierItem (``org.kde.StatusNotifierItem``)
and Canonical DBusMenu (``com.canonical.dbusmenu``) D-Bus protocols via ``dbus-fast``,
including Ubuntu AppIndicator's ``XAyatanaLabel`` for live status-bar text next to
the icon.

GUI / D-Bus dependencies are loaded only when ``run()`` executes so pure helpers
(tooltip, icon spec, ARGB32 renderer, menu tree model) stay import-safe everywhere.

Threading model (mirrors ``tray_windows``):
- Main thread runs the ``asyncio`` D-Bus loop so GNOME Shell / panel calls always
  answer immediately without blocking on disk or network I/O.
- Ticker thread owns ``controller.start()``, ``controller.tick()``, periodic
  ``controller.refresh()``, and pushes immutable view snapshots to the D-Bus loop.
- A single-worker FIFO ``ThreadPoolExecutor`` runs clicked menu actions (and
  dialogs) in order; ``request_quit()`` submits ``shutdown()`` to the same FIFO
  queue so accepted credential writes finish before ``controller.quiesce()``.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import functools
import logging
import math
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from ccswap import agy_autoswitch, brand, linux_service, menubar, menubar_classic, oauth
from ccswap.exceptions import ClaudeSwitchError
from ccswap.fsutil import atomic_write_bytes
from ccswap.launch_agent import RESTART_MARKER
from ccswap.locking import FileLock
from ccswap.menubar_controller import MenuBarController

logger = logging.getLogger("ccswap.tray")

EXIT_ALREADY_RUNNING = linux_service.EXIT_ALREADY_RUNNING
EXIT_QUIT_INCOMPLETE = linux_service.EXIT_QUIT_INCOMPLETE
SHUTDOWN_DRAIN_SECONDS = 60

SNI_PATH = "/StatusNotifierItem"
MENU_PATH = "/MenuBar"
SNI_INTERFACE = "org.kde.StatusNotifierItem"
MENU_INTERFACE = "com.canonical.dbusmenu"
WATCHER_BUS = "org.kde.StatusNotifierWatcher"
WATCHER_PATH = "/StatusNotifierWatcher"
WATCHER_INTERFACE = "org.kde.StatusNotifierWatcher"
NOTIFICATIONS_BUS = "org.freedesktop.Notifications"
NOTIFICATIONS_PATH = "/org/freedesktop/Notifications"
NOTIFICATIONS_INTERFACE = "org.freedesktop.Notifications"

# Vibrant panel-friendly colors (clear on both dark Ubuntu Yaru and light themes).
GREY = (165, 175, 186)
GREEN = (62, 207, 126)
AMBER = (245, 174, 48)
RED = (238, 82, 83)
TRACK_COLOR = (220, 226, 232)
ICON_SIZES = (22, 32, 64)


def _live_pct(window, now: float) -> float | None:
    if not isinstance(window, dict) or oauth.window_reset_passed(window, now):
        return None
    pct = window.get("pct")
    return float(pct) if isinstance(pct, (int, float)) and not isinstance(pct, bool) else None


def tray_tooltip(controller, *, now: float | None = None) -> tuple[str, str]:
    """Build ``(title_line, body_text)`` for SNI ToolTip and accessible description."""
    now = time.time() if now is None else now
    primary_pid = controller.title_provider()
    primary = controller.states.get(primary_pid)
    active = (primary.adapted if primary else None) or {}
    head = menubar.format_title(
        active.get("active_email"),
        active.get("active_usage"),
        controller.settings,
        now=now,
        alias=active.get("active_alias"),
        attention=controller.health()[1],
    )
    extra: list[str] = []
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
                figures = {name: pct for name, pct, _reset in gemini}
                five, seven = figures.get("5h"), figures.get("Weekly")
            else:
                five = menubar._scoped_max(usage, "5h", now)
                seven = menubar._scoped_max(usage, "weekly", now)
        five_text = "?" if five is None else f"{five:.0f}%"
        seven_text = "?" if seven is None else f"{seven:.0f}%"
        extra.append(f"{label}: {short_name} 5h {five_text} · 7d {seven_text}")
    return head or "ccswap", "\n".join(extra)


def status_label(controller, *, now: float | None = None) -> str:
    """Text displayed beside the icon in Ubuntu's top bar (``XAyatanaLabel``)."""
    now = time.time() if now is None else now
    primary_pid = controller.title_provider()
    state = controller.states.get(primary_pid)
    adapted = (state.adapted if state else None) or {}
    return menubar.format_title(
        adapted.get("active_email"),
        adapted.get("active_usage"),
        controller.settings,
        now=now,
        alias=adapted.get("active_alias"),
        attention=controller.health()[1],
        icon=False,
    )


def icon_spec(
    pct: float | None, threshold: float, *, attention: bool = False
) -> tuple[int | None, tuple[int, int, int], bool]:
    """Return ``(rounded_pct_or_None, rgb_color, attention)`` for the tray icon."""
    if pct is None:
        return None, GREY, attention
    clamped = max(0, min(100, int(round(pct))))
    color = RED if pct >= threshold or pct >= 100 else GREEN if pct < 70 else AMBER
    return clamped, color, attention


def controller_icon_spec(
    controller, *, now: float | None = None
) -> tuple[int | None, tuple[int, int, int], bool]:
    """Compute the icon spec from the controller's active title provider."""
    attention = bool(controller.health()[1])
    mode = controller.settings.title_pct
    if mode == "off":
        return None, GREY, attention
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
        pct = 100.0
    else:
        values = [five, seven]
        if not any(isinstance(w, dict) for w in (five_window, seven_window)):
            values = [menubar._scoped_max(usage, duration, now) for duration in ("5h", "weekly")]
        live = [p for p in values if p is not None]
        pct = max(live) if live else None
    return icon_spec(pct, controller.threshold() or 90, attention=attention)


# ---- Pure-Python ARGB32 icon renderer (no Pillow / system fonts required) ---

@functools.lru_cache(maxsize=1)
def _mark_polyline() -> tuple[list[tuple[float, float, float, float, float]], float]:
    """Sample ``brand.mark_segments()`` into ``(x0, y0, x1, y1, cum_len)`` segments."""
    start, segs = brand.mark_segments()
    steps = 8
    points: list[tuple[float, float]] = [start]
    prev = start
    for c1, c2, end in segs:
        p0 = prev
        for i in range(1, steps + 1):
            t = i / steps
            u = 1.0 - t
            x = u**3 * p0[0] + 3 * u * u * t * c1[0] + 3 * u * t * t * c2[0] + t**3 * end[0]
            y = u**3 * p0[1] + 3 * u * u * t * c1[1] + 3 * u * t * t * c2[1] + t**3 * end[1]
            points.append((x, y))
        prev = end
    # Normalize around the visual bounding box so the mark fills the icon nicely.
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    cx = (min(xs) + max(xs)) * 0.5
    cy = (min(ys) + max(ys)) * 0.5
    span = max(max(xs) - min(xs), max(ys) - min(ys)) + brand.STROKE_WIDTH * 1.4
    norm = [((x - cx) / span + 0.5, (y - cy) / span + 0.5) for x, y in points]

    out: list[tuple[float, float, float, float, float]] = []
    total = 0.0
    for (x0, y0), (x1, y1) in zip(norm, norm[1:]):
        total += math.hypot(x1 - x0, y1 - y0)
        out.append((x0, y0, x1, y1, total))
    return out, total


def _paint_segments(
    buf: bytearray,
    size: int,
    segments: list[tuple[float, float, float, float]],
    radius: float,
    color: tuple[int, int, int],
    max_alpha: float,
) -> None:
    """Alpha-blend anti-aliased rounded capsules into a big-endian ARGB32 buffer."""
    aa = 1.0
    pad = radius + aa
    r_c, g_c, b_c = color
    coverage = bytearray(size * size)
    for x0, y0, x1, y1 in segments:
        sx0, sy0 = x0 * size, y0 * size
        sx1, sy1 = x1 * size, y1 * size
        dx, dy = sx1 - sx0, sy1 - sy0
        seg_len_sq = dx * dx + dy * dy
        min_x = max(0, int(math.floor(min(sx0, sx1) - pad)))
        max_x = min(size - 1, int(math.ceil(max(sx0, sx1) + pad)))
        min_y = max(0, int(math.floor(min(sy0, sy1) - pad)))
        max_y = min(size - 1, int(math.ceil(max(sy0, sy1) + pad)))
        for py in range(min_y, max_y + 1):
            cy = py + 0.5
            row_off = py * size
            for px in range(min_x, max_x + 1):
                cx = px + 0.5
                if seg_len_sq > 0.0:
                    t = ((cx - sx0) * dx + (cy - sy0) * dy) / seg_len_sq
                    t = 0.0 if t < 0.0 else 1.0 if t > 1.0 else t
                else:
                    t = 0.0
                dist = math.hypot(cx - (sx0 + t * dx), cy - (sy0 + t * dy))
                if dist < radius + aa:
                    cov = 1.0 if dist <= radius else max(0.0, (radius + aa - dist) / aa)
                    val = int(round(cov * 255))
                    idx = row_off + px
                    if val > coverage[idx]:
                        coverage[idx] = val

    for idx, cov_b in enumerate(coverage):
        if cov_b == 0:
            continue
        sa = (cov_b / 255.0) * max_alpha
        off = idx * 4
        da = buf[off] / 255.0
        out_a = sa + da * (1.0 - sa)
        if out_a <= 0.0:
            continue
        inv = da * (1.0 - sa)
        buf[off] = min(255, int(round(out_a * 255)))
        buf[off + 1] = min(255, int(round((r_c * sa + buf[off + 1] * inv) / out_a)))
        buf[off + 2] = min(255, int(round((g_c * sa + buf[off + 2] * inv) / out_a)))
        buf[off + 3] = min(255, int(round((b_c * sa + buf[off + 3] * inv) / out_a)))


def _paint_dot(
    buf: bytearray,
    size: int,
    cx: float,
    cy: float,
    radius: float,
    color: tuple[int, int, int],
) -> None:
    aa = 1.0
    r_c, g_c, b_c = color
    min_x = max(0, int(math.floor(cx - radius - aa)))
    max_x = min(size - 1, int(math.ceil(cx + radius + aa)))
    min_y = max(0, int(math.floor(cy - radius - aa)))
    max_y = min(size - 1, int(math.ceil(cy + radius + aa)))
    for py in range(min_y, max_y + 1):
        for px in range(min_x, max_x + 1):
            dist = math.hypot(px + 0.5 - cx, py + 0.5 - cy)
            if dist >= radius + aa:
                continue
            sa = 1.0 if dist <= radius else max(0.0, (radius + aa - dist) / aa)
            off = (py * size + px) * 4
            da = buf[off] / 255.0
            out_a = sa + da * (1.0 - sa)
            if out_a <= 0.0:
                continue
            inv = da * (1.0 - sa)
            buf[off] = min(255, int(round(out_a * 255)))
            buf[off + 1] = min(255, int(round((r_c * sa + buf[off + 1] * inv) / out_a)))
            buf[off + 2] = min(255, int(round((g_c * sa + buf[off + 2] * inv) / out_a)))
            buf[off + 3] = min(255, int(round((b_c * sa + buf[off + 3] * inv) / out_a)))


@functools.lru_cache(maxsize=64)
def render_icon_pixmap(
    spec: tuple[int | None, tuple[int, int, int], bool], size: int
) -> tuple[int, int, bytes]:
    """Render the ccswap double-C usage loop as a ``(width, height, argb32_bytes)`` tuple."""
    pct, color, attention = spec
    segments, total = _mark_polyline()
    buf = bytearray(size * size * 4)
    stroke_radius = max(1.3, size * 0.068)
    full_segs = [(x0, y0, x1, y1) for x0, y0, x1, y1, _ in segments]

    if pct is None:
        _paint_segments(buf, size, full_segs, stroke_radius, color, 0.92)
    else:
        _paint_segments(buf, size, full_segs, stroke_radius, TRACK_COLOR, 0.36)
        target = total * max(0.04, min(1.0, pct / 100.0)) if pct > 0 else 0.0
        if target > 0.0:
            active_segs: list[tuple[float, float, float, float]] = []
            prev_len = 0.0
            for x0, y0, x1, y1, cum_len in segments:
                if cum_len <= target:
                    active_segs.append((x0, y0, x1, y1))
                    prev_len = cum_len
                else:
                    seg_len = cum_len - prev_len
                    if seg_len > 0.0:
                        frac = (target - prev_len) / seg_len
                        active_segs.append((x0, y0, x0 + (x1 - x0) * frac, y0 + (y1 - y0) * frac))
                    break
            _paint_segments(buf, size, active_segs, stroke_radius, color, 0.98)

    if attention:
        _paint_dot(buf, size, size * 0.80, size * 0.22, max(2.2, size * 0.14), RED)

    return size, size, bytes(buf)


def render_icon_pixmaps(
    spec: tuple[int | None, tuple[int, int, int], bool],
    sizes: tuple[int, ...] = ICON_SIZES,
) -> list[list]:
    """Return SNI ``IconPixmap`` array ``[[w, h, bytes], ...]`` across HiDPI sizes."""
    return [list(render_icon_pixmap(spec, size)) for size in sizes]


# ---- Menu specification & pure-Python DBusMenu model ------------------------

def linux_menu_rows(controller) -> list[menubar_classic.MenuRow]:
    """Build the Linux status-bar menu from ``menubar_classic.menu_spec``.

    Filters out only the macOS WKWebView popover switch; in-menu upgrades work
    on Linux too via ``SIGUSR1`` / ``os.execv``.
    """
    def convert(rows):
        result = []
        for row in rows:
            if row.action == "set_display" and row.args == ("style", "popover"):
                continue
            result.append(menubar_classic.MenuRow(
                row.label,
                action=row.action,
                args=row.args,
                state=row.state,
                tooltip=row.tooltip,
                children=tuple(convert(row.children)),
                separator=row.separator,
                confirm=row.confirm,
            ))
        return result

    return convert(menubar_classic.menu_spec(controller))


def _escape_mnemonic(label: str) -> str:
    """Escape underscores for DBusMenu so email addresses keep literal ``_``."""
    return label.replace("_", "__")


@dataclass
class _MenuNode:
    id: int
    row: menubar_classic.MenuRow | None
    props: dict[str, tuple[str, object]]  # prop_name -> (dbus_sig, value)
    children: list[int]


class DBusMenuModel:
    """Pure-Python Canonical DBusMenu tree with popup-safe deferred rebuilds.

    Assigns fresh monotonically increasing IDs on each rebuild while the menu is
    closed so GNOME Shell's ``ubuntu-appindicators`` extension always re-fetches
    fresh labels and checkmark states via ``GetGroupProperties``.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.revision = 1
        self._next_id = 1
        self._nodes: dict[int, _MenuNode] = {
            0: _MenuNode(0, None, {"children-display": ("s", "submenu")}, [])
        }
        self._open_menus: set[int] = set()
        self._pending_rows: list[menubar_classic.MenuRow] | None = None

    def _alloc_id(self) -> int:
        item_id = self._next_id
        self._next_id = 1 if self._next_id >= 1_000_000_000 else self._next_id + 1
        return item_id

    def _build_nodes(self, rows: list[menubar_classic.MenuRow]) -> dict[int, _MenuNode]:
        nodes: dict[int, _MenuNode] = {}

        def add_children(child_rows) -> list[int]:
            ids: list[int] = []
            for row in child_rows:
                item_id = self._alloc_id()
                if row.separator:
                    props: dict[str, tuple[str, object]] = {
                        "type": ("s", "separator"),
                        "visible": ("b", True),
                    }
                    child_ids: list[int] = []
                else:
                    props = {
                        "type": ("s", "standard"),
                        "label": ("s", _escape_mnemonic(row.label)),
                        "enabled": ("b", bool(row.children or row.action)),
                        "visible": ("b", True),
                    }
                    if row.children:
                        props["children-display"] = ("s", "submenu")
                    if row.state is not None:
                        props["toggle-type"] = ("s", "checkmark")
                        props["toggle-state"] = ("i", 1 if row.state else 0)
                    child_ids = add_children(row.children)
                nodes[item_id] = _MenuNode(item_id, row, props, child_ids)
                ids.append(item_id)
            return ids

        root_children = add_children(rows)
        nodes[0] = _MenuNode(0, None, {"children-display": ("s", "submenu")}, root_children)
        return nodes

    def publish(self, rows: list[menubar_classic.MenuRow]) -> int | None:
        """Publish new menu rows. Returns the new revision, or None if deferred."""
        with self._lock:
            if self._open_menus:
                self._pending_rows = list(rows)
                return None
            self._pending_rows = None
            self._nodes = self._build_nodes(rows)
            self.revision += 1
            return self.revision

    def get_layout(
        self,
        parent_id: int,
        recursion_depth: int,
        property_names: list[str],
        variant_cls,
    ) -> list:
        """Implement ``com.canonical.dbusmenu.GetLayout``."""
        with self._lock:
            wanted = set(property_names) if property_names else None

            def encode_props(node: _MenuNode) -> dict:
                return {
                    k: variant_cls(sig, val)
                    for k, (sig, val) in node.props.items()
                    if wanted is None or k in wanted
                }

            def build(node_id: int, depth: int) -> list:
                node = self._nodes.get(node_id)
                if node is None:
                    return [node_id, {}, []]
                props = encode_props(node)
                if depth == 0:
                    children = []
                else:
                    next_depth = depth - 1 if depth > 0 else -1
                    children = [
                        variant_cls("(ia{sv}av)", build(cid, next_depth))
                        for cid in node.children
                        if cid in self._nodes
                    ]
                return [node.id, props, children]

            return [self.revision, build(parent_id, recursion_depth)]

    def get_group_properties(
        self, ids: list[int], property_names: list[str], variant_cls
    ) -> list:
        """Implement ``com.canonical.dbusmenu.GetGroupProperties``."""
        with self._lock:
            wanted = set(property_names) if property_names else None
            out = []
            for item_id in ids:
                node = self._nodes.get(item_id)
                if node is None:
                    continue
                props = {
                    k: variant_cls(sig, val)
                    for k, (sig, val) in node.props.items()
                    if wanted is None or k in wanted
                }
                out.append([item_id, props])
            return out

    def get_property(self, item_id: int, name: str, variant_cls):
        """Implement ``com.canonical.dbusmenu.GetProperty``."""
        with self._lock:
            node = self._nodes.get(item_id)
            if node is not None and name in node.props:
                sig, val = node.props[name]
                return variant_cls(sig, val)
            return variant_cls("s", "")

    def handle_event(
        self, item_id: int, event_id: str
    ) -> tuple[menubar_classic.MenuRow | None, int | None]:
        """Handle a DBusMenu ``Event``; returns ``(clicked_row, flushed_revision)``."""
        with self._lock:
            if event_id == "opened":
                self._open_menus.add(item_id)
                return None, None
            if event_id == "closed":
                self._open_menus.discard(item_id)
                if not self._open_menus and self._pending_rows is not None:
                    rows = self._pending_rows
                    self._pending_rows = None
                    self._nodes = self._build_nodes(rows)
                    self.revision += 1
                    return None, self.revision
                return None, None
            if event_id == "clicked":
                node = self._nodes.get(item_id)
                if node is not None and node.row is not None and node.row.action:
                    return node.row, None
            return None, None

    def about_to_show(self, item_id: int) -> bool:
        """Implement ``com.canonical.dbusmenu.AboutToShow``."""
        with self._lock:
            return self._pending_rows is not None and item_id == 0


# ---- Action activation & Linux desktop dialogs ------------------------------

def _activate_row(controller, ui, row, on_quit) -> bool:
    """Execute one menu row on the action worker; False if cancelled or inert."""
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


class LinuxUI:
    """Desktop notifications and modal dialogs on Ubuntu / Linux.

    Notifications go over the active Session D-Bus connection
    (``org.freedesktop.Notifications``) with a ``notify-send`` fallback.
    Dialogs prefer ``zenity`` (pre-installed on Ubuntu Desktop), falling back
    to ``kdialog`` (KDE) and ``tkinter``.
    """

    def __init__(self, send_dbus_notification=None) -> None:
        self._send_dbus_notification = send_dbus_notification

    def notify(self, title: str, subtitle: str, message: str) -> None:
        summary = f"{title} — {subtitle}" if subtitle else title
        if self._send_dbus_notification is not None:
            try:
                if self._send_dbus_notification(title, summary, message):
                    return
            except Exception:
                logger.debug("D-Bus notification failed; trying notify-send", exc_info=True)
        if shutil.which("notify-send"):
            try:
                subprocess.Popen(
                    ["notify-send", "-a", title, summary, message],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError:
                logger.debug("notify-send failed", exc_info=True)

    def alert(self, title: str, message: str) -> None:
        # Alerts may arrive from tick(); never block refresh or quit handling.
        def show() -> None:
            if shutil.which("zenity"):
                try:
                    subprocess.run(
                        ["zenity", "--warning", f"--title={title}", f"--text={message}", "--no-markup"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                    return
                except OSError:
                    pass
            if shutil.which("kdialog"):
                try:
                    subprocess.run(
                        ["kdialog", "--sorry", message, "--title", title],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                    return
                except OSError:
                    pass
            self.notify(title, "Notice", message)

        threading.Thread(target=show, daemon=True, name="tray-alert").start()

    def confirm(self, title: str, message: str, ok_label: str) -> bool:
        if shutil.which("zenity"):
            try:
                proc = subprocess.run(
                    [
                        "zenity", "--question",
                        f"--title={title}",
                        f"--text={message}",
                        f"--ok-label={ok_label}",
                        "--cancel-label=Cancel",
                        "--no-markup",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                return proc.returncode == 0
            except OSError:
                pass
        if shutil.which("kdialog"):
            try:
                proc = subprocess.run(
                    ["kdialog", "--warningyesno", message, "--title", title, "--yes-label", ok_label],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                return proc.returncode == 0
            except OSError:
                pass
        try:
            import tkinter
            from tkinter import messagebox
        except ImportError:
            self.alert(
                "ccswap",
                "Confirmation dialogs require zenity, kdialog, or tkinter. "
                "Run `ccswap remove` in a terminal.",
            )
            return False
        root = tkinter.Tk()
        try:
            root.withdraw()
            root.attributes("-topmost", True)
            return bool(messagebox.askokcancel(title, message, parent=root))
        finally:
            root.destroy()

    def prompt(self, title: str, message: str, secret: bool = False) -> str | None:
        if shutil.which("zenity"):
            cmd = [
                "zenity", "--entry",
                f"--title={title}",
                f"--text={message}",
                "--no-markup",
            ]
            if secret:
                cmd.append("--hide-text")
            try:
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                return proc.stdout.rstrip("\r\n") if proc.returncode == 0 else None
            except OSError:
                pass
        if shutil.which("kdialog"):
            flag = "--password" if secret else "--inputbox"
            try:
                proc = subprocess.run(
                    ["kdialog", flag, message, "--title", title],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                return proc.stdout.rstrip("\r\n") if proc.returncode == 0 else None
            except OSError:
                pass
        try:
            import tkinter
            from tkinter import simpledialog
        except ImportError:
            self.alert(
                "ccswap",
                "Token dialogs require zenity, kdialog, or tkinter. "
                "Run `ccswap add-token` in a terminal.",
            )
            return None
        root = tkinter.Tk()
        try:
            root.withdraw()
            root.attributes("-topmost", True)
            return simpledialog.askstring(title, message, parent=root, show="*" if secret else "")
        finally:
            root.destroy()


# ---- D-Bus ServiceInterface definitions (lazy-imported dbus-fast) -----------

def _build_dbus_interfaces(menu_model: DBusMenuModel, on_click, on_refresh):
    """Create ``(StatusNotifierItemInterface, DBusMenuInterface)`` instances."""
    from dbus_fast import PropertyAccess, Variant
    from dbus_fast.service import ServiceInterface, dbus_property, method, signal as dbus_signal

    class StatusNotifierItemInterface(ServiceInterface):
        def __init__(self) -> None:
            super().__init__(SNI_INTERFACE)
            self._title = "ccswap"
            self._label = ""
            self._tooltip_title = "ccswap"
            self._tooltip_body = ""
            self._pixmaps = render_icon_pixmaps((None, GREY, False))

        @dbus_property(access=PropertyAccess.READ)
        def Category(self) -> "s":
            return "ApplicationStatus"

        @dbus_property(access=PropertyAccess.READ)
        def Id(self) -> "s":
            return "ccswap"

        @dbus_property(access=PropertyAccess.READ)
        def Title(self) -> "s":
            return self._title

        @dbus_property(access=PropertyAccess.READ)
        def Status(self) -> "s":
            return "Active"

        @dbus_property(access=PropertyAccess.READ)
        def WindowId(self) -> "i":
            return 0

        @dbus_property(access=PropertyAccess.READ)
        def IconThemePath(self) -> "s":
            return ""

        @dbus_property(access=PropertyAccess.READ)
        def Menu(self) -> "o":
            return MENU_PATH

        @dbus_property(access=PropertyAccess.READ)
        def ItemIsMenu(self) -> "b":
            return True

        @dbus_property(access=PropertyAccess.READ)
        def IconName(self) -> "s":
            return ""

        @dbus_property(access=PropertyAccess.READ)
        def IconPixmap(self) -> "a(iiay)":
            return self._pixmaps

        @dbus_property(access=PropertyAccess.READ)
        def OverlayIconName(self) -> "s":
            return ""

        @dbus_property(access=PropertyAccess.READ)
        def OverlayIconPixmap(self) -> "a(iiay)":
            return []

        @dbus_property(access=PropertyAccess.READ)
        def AttentionIconName(self) -> "s":
            return ""

        @dbus_property(access=PropertyAccess.READ)
        def AttentionIconPixmap(self) -> "a(iiay)":
            return self._pixmaps

        @dbus_property(access=PropertyAccess.READ)
        def AttentionMovieName(self) -> "s":
            return ""

        @dbus_property(access=PropertyAccess.READ)
        def ToolTip(self) -> "(sa(iiay)ss)":
            return ["", [], self._tooltip_title, self._tooltip_body]

        @dbus_property(access=PropertyAccess.READ)
        def IconAccessibleDesc(self) -> "s":
            return self._tooltip_title

        @dbus_property(access=PropertyAccess.READ)
        def XAyatanaLabel(self) -> "s":
            return self._label

        @dbus_property(access=PropertyAccess.READ)
        def XAyatanaLabelGuide(self) -> "s":
            return ""

        @method()
        def ContextMenu(self, x: "i", y: "i"):
            return None

        @method()
        def Activate(self, x: "i", y: "i"):
            on_refresh()

        @method()
        def SecondaryActivate(self, x: "i", y: "i"):
            on_refresh()

        @method()
        def XAyatanaSecondaryActivate(self, timestamp: "u"):
            on_refresh()

        @method()
        def Scroll(self, delta: "i", orientation: "s"):
            return None

        @dbus_signal()
        def NewTitle(self):
            return None

        @dbus_signal()
        def NewIcon(self):
            return None

        @dbus_signal()
        def NewAttentionIcon(self):
            return None

        @dbus_signal()
        def NewOverlayIcon(self):
            return None

        @dbus_signal()
        def NewToolTip(self):
            return None

        @dbus_signal()
        def NewStatus(self, status: "s") -> "s":
            return status

        @dbus_signal()
        def NewMenu(self):
            return None

        @dbus_signal()
        def XAyatanaNewLabel(self, label: "s", guide: "s") -> "ss":
            return [label, guide]

        def apply_state(
            self,
            *,
            pixmaps: list[list] | None = None,
            label: str | None = None,
            tooltip: tuple[str, str] | None = None,
            title: str | None = None,
        ) -> None:
            if pixmaps is not None:
                self._pixmaps = pixmaps
                self.NewIcon()
            if title is not None and title != self._title:
                self._title = title
                self.NewTitle()
            if tooltip is not None and tooltip != (self._tooltip_title, self._tooltip_body):
                self._tooltip_title, self._tooltip_body = tooltip
                self.NewToolTip()
            if label is not None and label != self._label:
                self._label = label
                self.XAyatanaNewLabel(label, "")

    class DBusMenuInterface(ServiceInterface):
        def __init__(self) -> None:
            super().__init__(MENU_INTERFACE)

        @dbus_property(access=PropertyAccess.READ)
        def Version(self) -> "u":
            return 3

        @dbus_property(access=PropertyAccess.READ)
        def TextDirection(self) -> "s":
            return "ltr"

        @dbus_property(access=PropertyAccess.READ)
        def Status(self) -> "s":
            return "normal"

        @dbus_property(access=PropertyAccess.READ)
        def IconThemePath(self) -> "as":
            return []

        @method()
        def GetLayout(
            self, parentId: "i", recursionDepth: "i", propertyNames: "as"
        ) -> "u(ia{sv}av)":
            return menu_model.get_layout(parentId, recursionDepth, propertyNames, Variant)

        @method()
        def GetGroupProperties(self, ids: "ai", propertyNames: "as") -> "a(ia{sv})":
            return menu_model.get_group_properties(ids, propertyNames, Variant)

        @method()
        def GetProperty(self, id: "i", name: "s") -> "v":
            return menu_model.get_property(id, name, Variant)

        @method()
        def Event(self, id: "i", eventId: "s", data: "v", timestamp: "u"):
            row, flushed_rev = menu_model.handle_event(id, eventId)
            if flushed_rev is not None:
                self.LayoutUpdated(flushed_rev, 0)
            if row is not None:
                on_click(row)

        @method()
        def EventGroup(self, events: "a(isvu)") -> "ai":
            for item_id, event_id, _data, _ts in events:
                row, flushed_rev = menu_model.handle_event(item_id, event_id)
                if flushed_rev is not None:
                    self.LayoutUpdated(flushed_rev, 0)
                if row is not None:
                    on_click(row)
            return []

        @method()
        def AboutToShow(self, id: "i") -> "b":
            return menu_model.about_to_show(id)

        @method()
        def AboutToShowGroup(self, ids: "ai") -> "aiai":
            updates = [i for i in ids if menu_model.about_to_show(i)]
            return [updates, []]

        @dbus_signal()
        def ItemsPropertiesUpdated(
            self, updatedProps: "a(ia{sv})", removedProps: "a(ias)"
        ) -> "a(ia{sv})a(ias)":
            return [updatedProps, removedProps]

        @dbus_signal()
        def LayoutUpdated(self, revision: "u", parent: "i") -> "ui":
            return [revision, parent]

        @dbus_signal()
        def ItemActivationRequested(self, id: "i", timestamp: "u") -> "iu":
            return [id, timestamp]

    return StatusNotifierItemInterface(), DBusMenuInterface()


async def _register_with_watcher(bus) -> bool:
    """Register ``/StatusNotifierItem`` with ``org.kde.StatusNotifierWatcher``."""
    from dbus_fast import Message, MessageType

    reply = await bus.call(
        Message(
            destination=WATCHER_BUS,
            path=WATCHER_PATH,
            interface=WATCHER_INTERFACE,
            member="RegisterStatusNotifierItem",
            signature="s",
            body=[SNI_PATH],
        )
    )
    if reply.message_type == MessageType.ERROR:
        logger.warning("StatusNotifierWatcher registration failed: %s", reply.body)
        return False
    return True


async def _send_notification_async(bus, app_name: str, summary: str, body: str) -> None:
    from dbus_fast import Message

    await bus.call(
        Message(
            destination=NOTIFICATIONS_BUS,
            path=NOTIFICATIONS_PATH,
            interface=NOTIFICATIONS_INTERFACE,
            member="Notify",
            signature="susssasa{sv}i",
            body=[app_name, 0, "dialog-information", summary, body, [], {}, -1],
        )
    )


def _acquire_instance_lock(backup_dir: Path) -> FileLock | None:
    lock = FileLock(backup_dir / "menubar.lock", timeout=0)
    if not lock.acquire(timeout=0):
        return None
    return lock


def run(switcher) -> int:
    """Entry point for ``ccswap menubar`` on Linux. Blocks until quit or signal."""
    # Ignore SIGUSR1 until the controller handler is registered (matches macOS).
    if hasattr(signal, "SIGUSR1"):
        signal.signal(signal.SIGUSR1, signal.SIG_IGN)

    try:
        from dbus_fast import BusType, Message, MessageType
        from dbus_fast.aio import MessageBus
    except ImportError as exc:
        raise ClaudeSwitchError(
            "Status bar mode on Linux requires 'dbus-fast'. "
            "Install with: uv tool install --force 'ccswap[menubar]'"
        ) from exc

    lock = _acquire_instance_lock(switcher.backup_dir)
    if lock is None:
        logger.info("ccswap status bar is already running.")
        print("ccswap status bar is already running.")
        return EXIT_ALREADY_RUNNING

    marker = switcher.backup_dir / RESTART_MARKER
    state_lock = threading.RLock()
    submit_lock = threading.Lock()
    wake = threading.Event()
    stopped = threading.Event()
    closing = threading.Event()
    interval_changed = threading.Event()
    menu_dirty = threading.Event()

    executor: ThreadPoolExecutor | None = None
    controller: MenuBarController | None = None
    ticker: threading.Thread | None = None
    failed: list[bool] = []
    drain_incomplete = False
    drained = False

    async def _run_async() -> int:
        nonlocal executor, controller, ticker, drained, drain_incomplete

        loop = asyncio.get_running_loop()
        stop_async = asyncio.Event()

        try:
            bus = await MessageBus(bus_type=BusType.SESSION).connect()
        except Exception as exc:
            raise ClaudeSwitchError(
                f"Could not connect to the desktop session D-Bus ({exc}). "
                "Is a graphical session running?"
            ) from exc

        try:
            menu_model = DBusMenuModel()

            def schedule_dbus(fn, *args) -> None:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(fn, *args)

            def send_dbus_notification(app_name: str, summary: str, body: str) -> bool:
                if loop.is_closed() or stopped.is_set():
                    return False

                def _fire() -> None:
                    if not bus.connected:
                        return
                    task = loop.create_task(_send_notification_async(bus, app_name, summary, body))
                    task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)

                schedule_dbus(_fire)
                return True

            ui = LinuxUI(send_dbus_notification=send_dbus_notification)

            def on_interval_changed(_seconds: int) -> None:
                interval_changed.set()
                wake.set()

            controller = MenuBarController(
                switcher,
                switcher.backup_dir,
                switcher.backup_dir / "claude-swap.log",
                notify=ui.notify,
                alert=ui.alert,
                on_interval_changed=on_interval_changed,
            )

            def on_main(fn, *args) -> None:
                if threading.current_thread() is ticker:
                    fn(*args)
                else:
                    with controller._lock:
                        controller._calls.append((fn, args))
                    wake.set()

            controller._on_main = on_main

            if hasattr(signal, "SIGUSR1"):
                signal.signal(signal.SIGUSR1, lambda *_: (controller.request_restart(), wake.set()))
            try:
                atomic_write_bytes(marker, str(os.getpid()).encode())
            except OSError:
                pass

            def quiesce() -> None:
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

            def shutdown() -> None:
                try:
                    quiesce()
                except Exception:
                    logger.exception("Tray shutdown failed")
                    failed.append(True)
                finally:
                    stopped.set()
                    wake.set()
                    schedule_dbus(stop_async.set)

            def request_quit() -> None:
                with submit_lock:
                    if closing.is_set():
                        return
                    closing.set()
                    executor.submit(shutdown)
                wake.set()

            _STATE_LOCK_ACTIONS = frozenset(
                {"set_display", "set_auto", "restart_engine", "set_threshold"}
            )

            def action_worker(row) -> None:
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

            def submit(row) -> None:
                if row.action == "quit":
                    request_quit()
                    return
                with submit_lock:
                    if row.action is not None and not closing.is_set() and not stopped.is_set():
                        executor.submit(action_worker, row)

            def on_refresh() -> None:
                if not closing.is_set() and not stopped.is_set():
                    controller._on_main(controller.refresh, None, True)

            executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tray-action")
            sni_iface, menu_iface = _build_dbus_interfaces(menu_model, submit, on_refresh)
            bus.export(SNI_PATH, sni_iface)
            bus.export(MENU_PATH, menu_iface)

            # Re-register automatically whenever GNOME Shell / panel restarts.
            def _on_bus_message(msg) -> None:
                if (
                    msg.message_type == MessageType.SIGNAL
                    and msg.interface == "org.freedesktop.DBus"
                    and msg.member == "NameOwnerChanged"
                    and len(msg.body) >= 3
                    and msg.body[0] == WATCHER_BUS
                    and msg.body[2]
                ):
                    task = loop.create_task(_register_with_watcher(bus))
                    task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)

            bus.add_message_handler(_on_bus_message)
            await bus.call(
                Message(
                    destination="org.freedesktop.DBus",
                    path="/org/freedesktop/DBus",
                    interface="org.freedesktop.DBus",
                    member="AddMatch",
                    signature="s",
                    body=[
                        "type='signal',sender='org.freedesktop.DBus',"
                        "interface='org.freedesktop.DBus',member='NameOwnerChanged',"
                        f"arg0='{WATCHER_BUS}'"
                    ],
                )
            )

            # Publish initial menu before registering so the panel never reads an empty root.
            menu_model.publish(linux_menu_rows(controller))
            if not await _register_with_watcher(bus):
                logger.warning(
                    "No StatusNotifierWatcher found on D-Bus (on Ubuntu GNOME, ensure "
                    "ubuntu-appindicators is enabled). Waiting for it to appear."
                )

            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, request_quit)
                except NotImplementedError:
                    pass

            last_spec = None
            last_label = None
            last_tooltip = None
            last_title = None

            def apply(dirty: bool) -> None:
                nonlocal last_spec, last_label, last_tooltip, last_title
                spec = controller_icon_spec(controller)
                lbl = status_label(controller)
                tip = tray_tooltip(controller)
                ttl = f"ccswap: {controller.title_label()}"
                pixmaps = render_icon_pixmaps(spec) if spec != last_spec else None
                new_label = lbl if lbl != last_label else None
                new_tip = tip if tip != last_tooltip else None
                new_title = ttl if ttl != last_title else None
                last_spec, last_label, last_tooltip, last_title = spec, lbl, tip, ttl

                new_rev = menu_model.publish(linux_menu_rows(controller)) if dirty else None

                def _push() -> None:
                    if not bus.connected:
                        return
                    if any(x is not None for x in (pixmaps, new_label, new_tip, new_title)):
                        sni_iface.apply_state(
                            pixmaps=pixmaps,
                            label=new_label,
                            tooltip=new_tip,
                            title=new_title,
                        )
                    if new_rev is not None:
                        menu_iface.LayoutUpdated(new_rev, 0)

                if any(x is not None for x in (pixmaps, new_label, new_tip, new_title, new_rev)):
                    schedule_dbus(_push)

            def tick_loop() -> None:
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

            ticker = threading.Thread(target=tick_loop, daemon=True, name="tray-ticker")
            ticker.start()

            await stop_async.wait()
            if failed:
                return 1
            return EXIT_QUIT_INCOMPLETE if drain_incomplete else 0
        finally:
            closing.set()
            stopped.set()
            wake.set()
            try:
                if ticker is not None and ticker.is_alive():
                    ticker.join()
                if executor is not None:
                    executor.shutdown(wait=True)
            finally:
                if controller is not None:
                    try:
                        if not drained:
                            with state_lock:
                                if not controller.quiesce(wait=SHUTDOWN_DRAIN_SECONDS):
                                    controller.stop(wait=SHUTDOWN_DRAIN_SECONDS)
                                drained = True
                    finally:
                        controller.stop()
            bus.disconnect()

    try:
        return asyncio.run(_run_async())
    finally:
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            pass
        lock.release()
