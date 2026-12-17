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
from contextlib import nullcontext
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

from ccswap import agy_autoswitch, linux_service, menubar, menubar_classic, menubar_popover, oauth
from ccswap.exceptions import ClaudeSwitchError
from ccswap.fsutil import atomic_write_bytes
from ccswap.launch_agent import RESTART_MARKER
from ccswap.linux_popover import LinuxPopover
from ccswap.locking import FileLock
from ccswap.menubar_controller import MenuBarController
from ccswap.quota_display import QuotaDirection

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

# Threshold badge colors (matching Windows tray semantics, crisp on Ubuntu top bar).
GREY = (110, 118, 129)
GREEN = (35, 145, 80)
AMBER = (190, 125, 20)
RED = (195, 50, 50)
WHITE = (255, 255, 255)
ICON_SIZES = (22, 32, 64)


def _live_pct(window, now: float) -> float | None:
    if not isinstance(window, dict) or oauth.window_reset_passed(window, now):
        return None
    pct = window.get("pct")
    return float(pct) if isinstance(pct, (int, float)) and not isinstance(pct, bool) else None


def _effective_title_provider(controller) -> str:
    """Return the configured title provider, or fall back to an active one.

    The default ``menubar.title_provider`` is ``"claude"``. If a user only has
    Antigravity or Codex accounts configured, showing their active account in
    the status bar is far more useful than leaving the bar blank.
    """
    pid = controller.title_provider()
    state = controller.states.get(pid)
    adapted = (state.adapted if state else None) or {}
    if adapted.get("active_email") is not None:
        return pid
    actives = {
        p: s.adapted["active_usage"]
        for p, s in controller.states.items()
        if s.adapted and s.adapted.get("active_email") is not None
    }
    return menubar.resolve_title_provider("auto", actives) if actives else pid


def _effective_title_label(controller) -> str:
    pid = _effective_title_provider(controller)
    spec = controller.providers.get(pid)
    return spec.label if spec else "ccswap"


def tray_tooltip(controller, *, now: float | None = None) -> tuple[str, str]:
    """Build ``(title_line, body_text)`` for SNI ToolTip and accessible description."""
    now = time.time() if now is None else now
    primary_pid = _effective_title_provider(controller)
    primary = controller.states.get(primary_pid)
    active = (primary.adapted if primary else None) or {}
    head = menubar.format_title(
        active.get("active_email"),
        active.get("active_usage"),
        controller.settings,
        now=now,
        alias=active.get("active_alias"),
        attention=controller.health()[1],
        mode=controller.quota_display,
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
        five_text = controller.quota_display.label(five)
        seven_text = controller.quota_display.label(seven)
        extra.append(f"{label}: {short_name} 5h {five_text} · 7d {seven_text}")
    return head or "ccswap", "\n".join(extra)


def status_label(controller, *, now: float | None = None) -> str:
    """Text displayed beside the icon in Ubuntu's top bar (``XAyatanaLabel``)."""
    now = time.time() if now is None else now
    primary_pid = _effective_title_provider(controller)
    state = controller.states.get(primary_pid)
    adapted = (state.adapted if state else None) or {}
    detail = menubar.format_title(
        adapted.get("active_email"),
        adapted.get("active_usage"),
        controller.settings,
        now=now,
        alias=adapted.get("active_alias"),
        icon=False,
        mode=controller.quota_display,
    )
    name = "⚠ ccswap" if controller.health()[1] else "ccswap"
    return f"{name} · {detail}" if detail else name


def icon_spec(
    pct: float | None, threshold: float, *, attention: bool = False
) -> tuple[str, tuple[int, int, int], bool]:
    """Return ``(badge_text, rgb_color, attention)`` for the tray icon."""
    if pct is None:
        return "?", GREY, attention
    color = RED if pct >= threshold or pct >= 100 else GREEN if pct < 70 else AMBER
    return ("!" if pct >= 100 else f"{pct:.0f}"), color, attention


def controller_icon_spec(
    controller, *, now: float | None = None
) -> tuple[str, tuple[int, int, int], bool]:
    """Compute the numeric badge icon spec from the active title provider."""
    attention = bool(controller.health()[1])
    mode = controller.settings.title_pct
    if mode == "off":
        return "⇄", GREY, attention
    now = time.time() if now is None else now
    pid = _effective_title_provider(controller)
    state = controller.states.get(pid)
    adapted = (state.adapted if state else None) or {}
    usage = adapted.get("active_usage") if adapted.get("active_email") is not None else None
    windows = usage if isinstance(usage, dict) else {}
    five_window = windows.get("five_hour")
    seven_window = windows.get("seven_day") or windows.get("weekly")
    five, seven = _live_pct(five_window, now), _live_pct(seven_window, now)
    if pid == "agy":
        gemini = agy_autoswitch.gemini_windows(usage, now)
        if gemini:
            figures = {name: pct for name, pct, _reset in gemini}
            five, seven = figures.get("5h"), figures.get("Weekly")
    if mode == "5h":
        pct = five if five is not None else menubar._scoped_max(usage, "5h", now)
    elif mode == "7d":
        pct = seven if seven is not None else menubar._scoped_max(usage, "weekly", now)
    elif isinstance(windows.get("rejected"), dict):
        pct = 100.0
    else:
        values = [five, seven]
        if not any(isinstance(w, dict) for w in (five_window, seven_window)) and not any(
            v is not None for v in values
        ):
            values = [menubar._scoped_max(usage, duration, now) for duration in ("5h", "weekly")]
        live = [p for p in values if p is not None]
        pct = max(live) if live else None
    text, color, attention = icon_spec(pct, controller.threshold() or 90, attention=attention)
    if pct is not None and controller.quota_display.direction == QuotaDirection.REMAINING:
        text = f"{controller.quota_display.percent(pct):.0f}"
    return text, color, attention


# ---- Pure-Python ARGB32 numeric badge renderer (no Pillow / fonts required) --

# Clean bold geometric glyphs in normalized [0..1] x [0..1] glyph coordinates,
# expressed as line segments (x0, y0, x1, y1). Designed to stay razor-sharp at
# 22x22, 32x32 and 64x64 on Ubuntu GNOME's top bar.
_GLYPHS: dict[str, tuple[tuple[float, float, float, float], ...]] = {
    "0": (
        (0.18, 0.06, 0.82, 0.06), (0.82, 0.06, 0.94, 0.20),
        (0.94, 0.20, 0.94, 0.80), (0.94, 0.80, 0.82, 0.94),
        (0.82, 0.94, 0.18, 0.94), (0.18, 0.94, 0.06, 0.80),
        (0.06, 0.80, 0.06, 0.20), (0.06, 0.20, 0.18, 0.06),
    ),
    "1": (
        (0.22, 0.24, 0.56, 0.06),
        (0.56, 0.06, 0.56, 0.94),
        (0.20, 0.94, 0.86, 0.94),
    ),
    "2": (
        (0.08, 0.24, 0.22, 0.06), (0.22, 0.06, 0.78, 0.06),
        (0.78, 0.06, 0.94, 0.22), (0.94, 0.22, 0.94, 0.36),
        (0.94, 0.36, 0.06, 0.94), (0.06, 0.94, 0.94, 0.94),
    ),
    "3": (
        (0.10, 0.16, 0.26, 0.06), (0.26, 0.06, 0.78, 0.06),
        (0.78, 0.06, 0.94, 0.20), (0.94, 0.20, 0.94, 0.34),
        (0.94, 0.34, 0.76, 0.48), (0.36, 0.48, 0.76, 0.48),
        (0.76, 0.48, 0.94, 0.62), (0.94, 0.62, 0.94, 0.80),
        (0.94, 0.80, 0.78, 0.94), (0.78, 0.94, 0.24, 0.94),
        (0.24, 0.94, 0.08, 0.82),
    ),
    "4": (
        (0.74, 0.94, 0.74, 0.06),
        (0.74, 0.06, 0.06, 0.64),
        (0.06, 0.64, 0.96, 0.64),
    ),
    "5": (
        (0.90, 0.06, 0.12, 0.06), (0.12, 0.06, 0.10, 0.46),
        (0.10, 0.46, 0.76, 0.46), (0.76, 0.46, 0.94, 0.60),
        (0.94, 0.60, 0.94, 0.80), (0.94, 0.80, 0.78, 0.94),
        (0.78, 0.94, 0.22, 0.94), (0.22, 0.94, 0.08, 0.82),
    ),
    "6": (
        (0.84, 0.12, 0.68, 0.06), (0.68, 0.06, 0.26, 0.06),
        (0.26, 0.06, 0.08, 0.24), (0.08, 0.24, 0.08, 0.80),
        (0.08, 0.80, 0.24, 0.94), (0.24, 0.94, 0.78, 0.94),
        (0.78, 0.94, 0.94, 0.80), (0.94, 0.80, 0.94, 0.60),
        (0.94, 0.60, 0.78, 0.46), (0.78, 0.46, 0.08, 0.46),
    ),
    "7": (
        (0.06, 0.06, 0.94, 0.06),
        (0.94, 0.06, 0.34, 0.94),
    ),
    "8": (
        (0.22, 0.06, 0.78, 0.06), (0.78, 0.06, 0.92, 0.18),
        (0.92, 0.18, 0.92, 0.34), (0.92, 0.34, 0.78, 0.47),
        (0.78, 0.47, 0.22, 0.47), (0.22, 0.47, 0.08, 0.34),
        (0.08, 0.34, 0.08, 0.18), (0.08, 0.18, 0.22, 0.06),
        (0.22, 0.47, 0.06, 0.62), (0.06, 0.62, 0.06, 0.80),
        (0.06, 0.80, 0.22, 0.94), (0.22, 0.94, 0.78, 0.94),
        (0.78, 0.94, 0.94, 0.80), (0.94, 0.80, 0.94, 0.62),
        (0.94, 0.62, 0.78, 0.47),
    ),
    "9": (
        (0.16, 0.88, 0.32, 0.94), (0.32, 0.94, 0.74, 0.94),
        (0.74, 0.94, 0.92, 0.76), (0.92, 0.76, 0.92, 0.20),
        (0.92, 0.20, 0.76, 0.06), (0.76, 0.06, 0.22, 0.06),
        (0.22, 0.06, 0.06, 0.20), (0.06, 0.20, 0.06, 0.40),
        (0.06, 0.40, 0.22, 0.54), (0.22, 0.54, 0.92, 0.54),
    ),
    "?": (
        (0.14, 0.24, 0.28, 0.08), (0.28, 0.08, 0.74, 0.08),
        (0.74, 0.08, 0.90, 0.22), (0.90, 0.22, 0.90, 0.36),
        (0.90, 0.36, 0.50, 0.56), (0.50, 0.56, 0.50, 0.68),
        (0.50, 0.90, 0.50, 0.92),
    ),
    "!": (
        (0.50, 0.06, 0.50, 0.64),
        (0.50, 0.90, 0.50, 0.92),
    ),
    "⇄": (
        (0.08, 0.24, 0.90, 0.24), (0.66, 0.06, 0.90, 0.24), (0.66, 0.42, 0.90, 0.24),
        (0.92, 0.76, 0.10, 0.76), (0.34, 0.58, 0.10, 0.76), (0.34, 0.94, 0.10, 0.76),
    ),
}


def _paint_rounded_rect(
    buf: bytearray, size: int, radius: float, color: tuple[int, int, int]
) -> None:
    """Fill an anti-aliased rounded square into a big-endian ARGB32 buffer."""
    r_c, g_c, b_c = color
    half = size * 0.5
    inner = half - radius
    for py in range(size):
        dy = abs(py + 0.5 - half) - inner
        dy_pos = dy if dy > 0.0 else 0.0
        row_off = py * size
        for px in range(size):
            dx = abs(px + 0.5 - half) - inner
            dx_pos = dx if dx > 0.0 else 0.0
            if dx_pos > 0.0 or dy_pos > 0.0:
                dist = math.hypot(dx_pos, dy_pos) - radius
            else:
                dist = max(dx, dy) - radius
            if dist >= 0.5:
                continue
            alpha = 1.0 if dist <= -0.5 else 0.5 - dist
            off = (row_off + px) * 4
            buf[off] = min(255, int(round(alpha * 255)))
            buf[off + 1] = r_c
            buf[off + 2] = g_c
            buf[off + 3] = b_c


def _paint_segments(
    buf: bytearray,
    size: int,
    segments: list[tuple[float, float, float, float]],
    radius: float,
    color: tuple[int, int, int],
    max_alpha: float,
) -> None:
    """Alpha-blend anti-aliased rounded capsules into a big-endian ARGB32 buffer."""
    aa = 0.85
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
    aa = 0.85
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


def _text_segments(text: str) -> list[tuple[float, float, float, float]]:
    """Lay out the badge, including a full 100% in remaining-quota mode."""
    chars = list(text[:3]) or ["?"]
    n = len(chars)
    if n == 1:
        ch = chars[0]
        glyph_w = 0.58 if ch == "⇄" else 0.44
        glyph_h = 0.58
        gap = 0.0
    elif n == 3:
        glyph_w = 0.21
        glyph_h = 0.50
        gap = 0.09
    else:
        glyph_w = 0.30
        glyph_h = 0.56
        gap = 0.16
    total_w = n * glyph_w + (n - 1) * gap
    x_start = (1.0 - total_w) * 0.5
    y_start = (1.0 - glyph_h) * 0.5
    out: list[tuple[float, float, float, float]] = []
    for idx, ch in enumerate(chars):
        ox = x_start + idx * (glyph_w + gap)
        for x0, y0, x1, y1 in _GLYPHS.get(ch, _GLYPHS["?"]):
            out.append((ox + x0 * glyph_w, y_start + y0 * glyph_h, ox + x1 * glyph_w, y_start + y1 * glyph_h))
    return out


@functools.lru_cache(maxsize=128)
def render_icon_pixmap(
    spec: tuple[str, tuple[int, int, int], bool], size: int
) -> tuple[int, int, bytes]:
    """Render a Windows-style colored rounded numeric badge as ``(w, h, argb32_bytes)``."""
    text, color, attention = spec
    buf = bytearray(size * size * 4)
    _paint_rounded_rect(buf, size, size * 0.21, color)
    stroke_radius = max(0.75, size * (0.040 if len(text) >= 2 else 0.052))
    if len(text) == 3:
        stroke_radius = max(0.65, size * 0.032)
    _paint_segments(buf, size, _text_segments(text), stroke_radius, WHITE, 1.0)
    if attention:
        _paint_dot(buf, size, size * 0.84, size * 0.16, max(2.0, size * 0.12), (255, 220, 60))
    return size, size, bytes(buf)


def render_icon_pixmaps(
    spec: tuple[str, tuple[int, int, int], bool],
    sizes: tuple[int, ...] = ICON_SIZES,
) -> list[list]:
    """Return SNI ``IconPixmap`` array ``[[w, h, bytes], ...]`` across HiDPI sizes."""
    return [list(render_icon_pixmap(spec, size)) for size in sizes]


# ---- Menu specification & pure-Python DBusMenu model ------------------------

def linux_menu_rows(controller, *, dashboard=True) -> list[menubar_classic.MenuRow]:
    """Build the Linux status-bar menu from ``menubar_classic.menu_spec``.

    Filters out the macOS WKWebView popover switch and the macOS Login Items
    toggle (``ccswap menubar --install-service`` covers startup here); in-menu
    upgrades work on Linux too via ``SIGUSR1`` / ``os.execv``.
    """
    def convert(rows):
        result = []
        for row in rows:
            if (row.action == "set_display" and row.args == ("style", "popover")
                    or row.action == "set_launch_at_login"):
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

    rows = convert(menubar_classic.menu_spec(controller))
    if dashboard:
        rows.insert(0, menubar_classic.MenuRow("Open dashboard", action="open_dashboard"))
    return rows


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
                # Closing the root menu closes all nested submenus too; GNOME
                # Shell does not always send separate 'closed' events for them.
                if item_id == 0:
                    self._open_menus.clear()
                else:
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
                # Activating a leaf closes the popup menu on GNOME Shell.
                self._open_menus.clear()
                flushed_rev = None
                if self._pending_rows is not None:
                    rows = self._pending_rows
                    self._pending_rows = None
                    self._nodes = self._build_nodes(rows)
                    self.revision += 1
                    flushed_rev = self.revision
                if node is not None and node.row is not None and node.row.action:
                    return node.row, flushed_rev
                return None, flushed_rev
            return None, None

    def flush_pending(self) -> int | None:
        """Apply any deferred menu rebuild immediately (e.g. on root AboutToShow)."""
        with self._lock:
            if self._pending_rows is None:
                return None
            rows = self._pending_rows
            self._pending_rows = None
            self._nodes = self._build_nodes(rows)
            self.revision += 1
            return self.revision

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

def _right_button_down() -> bool:
    """Ubuntu's AppIndicator opens on right press, but waits until after a
    normal left click to open. DBusMenu itself includes no button number.
    Query once on menu open on X11. Wayland doesn't expose this information.
    """
    if os.environ.get("XDG_SESSION_TYPE") != "x11" or not os.environ.get("DISPLAY"):
        return False
    try:
        import ctypes as c

        x11 = c.CDLL("libX11.so.6")
        x11.XOpenDisplay.restype = c.c_void_p
        x11.XDefaultRootWindow.restype = c.c_ulong
        display = c.c_void_p(x11.XOpenDisplay(None))
        if not display:
            return False
        try:
            root = c.c_ulong(x11.XDefaultRootWindow(display))
            outputs = [c.c_ulong(), c.c_ulong(), c.c_int(), c.c_int(), c.c_int(), c.c_int()]
            mask = c.c_uint()
            x11.XQueryPointer(display, root, *(c.byref(v) for v in outputs), c.byref(mask))
            return bool(mask.value & (1 << 10))  # Button3Mask
        finally:
            x11.XCloseDisplay(display)
    except (ImportError, OSError, AttributeError):
        return False


def _build_dbus_interfaces(menu_model: DBusMenuModel, on_click, on_refresh, on_activate=None,
                           on_menu_open=None):
    """Create ``(StatusNotifierItemInterface, DBusMenuInterface)`` instances."""
    from dbus_fast import PropertyAccess, Variant
    from dbus_fast.service import ServiceInterface, dbus_property, method, signal as dbus_signal

    class StatusNotifierItemInterface(ServiceInterface):
        def __init__(self) -> None:
            super().__init__(SNI_INTERFACE)
            self._title = "ccswap"
            self._status = "Active"
            self._label = ""
            self._tooltip_title = "ccswap"
            self._tooltip_body = ""
            self._pixmaps = render_icon_pixmaps(("?", GREY, False))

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
            return self._status

        def dismiss_shell_menu(self):
            # GNOME holds a modal grab on the menu. Unmapping its source
            # closes the popup and releases the grab. Restore the indicator
            # immediately, before the next frame, without sending keystrokes.
            for status in ("Passive", "Active"):
                self._status = status
                self.emit_properties_changed({"Status": status}, [])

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
            return on_activate is None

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
            if on_activate is None:
                on_refresh()
            else:
                on_activate(x, y)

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
                self.emit_properties_changed({"XAyatanaLabel": label}, [])
                self.XAyatanaNewLabel(label, "")

    class DBusMenuInterface(ServiceInterface):
        def __init__(self) -> None:
            super().__init__(MENU_INTERFACE)
            self.replay_label_on_layout = False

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
            # On unlock GNOME AppIndicators can cache XAyatanaLabel before
            # its label widget is ready. The first root layout request means
            # the new indicator is listening, even if usage hasn't changed.
            if parentId == 0 and self.replay_label_on_layout:
                self.replay_label_on_layout = False
                if sni.XAyatanaLabel:
                    sni.emit_properties_changed({"XAyatanaLabel": sni.XAyatanaLabel}, [])
            return menu_model.get_layout(parentId, recursionDepth, propertyNames, Variant)

        @method()
        def GetGroupProperties(self, ids: "ai", propertyNames: "as") -> "a(ia{sv})":
            return menu_model.get_group_properties(ids, propertyNames, Variant)

        @method()
        def GetProperty(self, id: "i", name: "s") -> "v":
            return menu_model.get_property(id, name, Variant)

        def _event(self, item_id, event_id):
            if item_id == 0 and event_id == "opened" and on_menu_open and on_menu_open():
                # The shell can detach its menu client before sending 'closed'.
                sni.dismiss_shell_menu()
                return
            row, flushed_rev = menu_model.handle_event(item_id, event_id)
            if flushed_rev is not None:
                self.LayoutUpdated(flushed_rev, 0)
            if row is not None:
                on_click(row)

        @method()
        def Event(self, id: "i", eventId: "s", data: "v", timestamp: "u"):
            self._event(id, eventId)

        @method()
        def EventGroup(self, events: "a(isvu)") -> "ai":
            for item_id, event_id, _data, _ts in events:
                self._event(item_id, event_id)
            return []

        @method()
        def AboutToShow(self, id: "i") -> "b":
            if id == 0 and menu_model.about_to_show(id):
                menu_model.flush_pending()
                return True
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

    sni = StatusNotifierItemInterface()
    return sni, DBusMenuInterface()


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


def run(switcher, *, classic=False) -> int:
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
        panel = None
        panel_failed = False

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
                {"set_display", "set_auto", "restart_engine", "set_threshold",
                 "set_quota_display", "toggle_quota_label", "toggle_claude_integration"}
            )
            _LOCAL_SNAPSHOT_ACTIONS = frozenset(
                {"add_login", "add_token", "remove", "set_disabled", "switch_to", "rotate", "refresh_creds"}
            )

            def _sync_local_snapshot(pid: str | None) -> None:
                """Reflect local account changes immediately without waiting for slow usage fetches."""
                if not pid:
                    return
                state = controller.states.get(pid)
                switcher_obj = getattr(state, "switcher", None)
                if switcher_obj is None or not hasattr(switcher_obj, "accounts_snapshot"):
                    return
                try:
                    raw = switcher_obj.accounts_snapshot(fetch=set())
                    adapted = menubar._adapt_snapshot(raw)
                except Exception:
                    return
                with state_lock:
                    state.snapshot = raw
                    state.adapted = adapted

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
                            if row.action in _LOCAL_SNAPSHOT_ACTIONS:
                                pid = (
                                    row.args[0]
                                    if row.args and isinstance(row.args[0], str)
                                    else "claude"
                                )
                                _sync_local_snapshot(pid)
                            menu_dirty.set()
                except Exception as exc:
                    logger.exception("Tray action failed")
                    ui.alert("ccswap", str(exc))
                finally:
                    wake.set()

            def panel_worker(body, reply) -> None:
                action = body["action"]
                # Keep the ticker free during I/O and native confirmation dialogs.
                slow = action in menubar_popover.BACKGROUND_ACTIONS or action in ("toggleDisabled", "openLog")
                with nullcontext() if slow else state_lock:
                    result = menubar_popover.dispatch(
                        controller, body, confirm=lambda title, msg: ui.confirm(title, msg, "Remove"),
                    )
                if result is None:
                    return
                if result["ok"] and action in (
                    "switch", "rotate", "remove", "addLogin", "addToken", "toggleDisabled", "refreshCreds",
                ):
                    _sync_local_snapshot(body.get("provider") or "claude")
                schedule_dbus(reply, result)
                menu_dirty.set()
                wake.set()

            def submit_page(body, reply) -> None:
                nonlocal panel_failed
                action = body["action"]
                if action == "quit":
                    request_quit()
                    return
                with submit_lock:
                    if closing.is_set() or stopped.is_set():
                        return
                    if action == "ready":
                        panel_failed = False
                        menu_dirty.set()
                        on_main(controller.refresh)
                    elif action == "refresh":
                        on_main(panel_worker, body, reply)
                    else:
                        executor.submit(panel_worker, body, reply)

            def panel_unavailable() -> None:
                nonlocal panel_failed
                panel_failed = True
                ui.notify("ccswap", "Dashboard unavailable",
                          "The tray menu still works. On Ubuntu check python3-gi, "
                          "gir1.2-gtk-3.0 and gir1.2-webkit2-4.1.")

            def open_dashboard(x=-1, y=-1) -> None:
                if panel and not closing.is_set():
                    panel.toggle(x, y)

            def ubuntu_menu_open() -> bool:
                # Ubuntu AppIndicators sends root 'opened' on a single click
                # even with ItemIsMenu=false. Only double clicks send Activate.
                if closing.is_set() or panel_failed or _right_button_down():
                    return False
                open_dashboard()
                return True

            def submit(row) -> None:
                if row.action == "open_dashboard":
                    open_dashboard()
                    return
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
            if not classic:
                panel = LinuxPopover(submit_page, panel_unavailable)
            desktops = os.environ.get("XDG_CURRENT_DESKTOP", "").lower().split(":")
            sni_iface, menu_iface = _build_dbus_interfaces(
                menu_model, submit, on_refresh, open_dashboard if panel else None,
                on_menu_open=ubuntu_menu_open if panel and "ubuntu" in desktops and "gnome" in desktops else None,
            )
            bus.export(SNI_PATH, sni_iface)
            bus.export(MENU_PATH, menu_iface)

            async def register() -> bool:
                menu_iface.replay_label_on_layout = "gnome" in desktops
                return await _register_with_watcher(bus)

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
                    task = loop.create_task(register())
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
            menu_model.publish(linux_menu_rows(controller, dashboard=panel is not None))
            if not await register():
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
                ttl = f"ccswap: {_effective_title_label(controller)}"
                pixmaps = render_icon_pixmaps(spec) if spec != last_spec else None
                new_label = lbl if lbl != last_label else None
                new_tip = tip if tip != last_tooltip else None
                new_title = ttl if ttl != last_title else None
                last_spec, last_label, last_tooltip, last_title = spec, lbl, tip, ttl

                new_rev = None
                if dirty:
                    new_rev = menu_model.publish(linux_menu_rows(controller, dashboard=panel is not None))
                    if panel and panel.ready:
                        schedule_dbus(panel.render, controller.payload())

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
                if panel:
                    await panel.close()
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
