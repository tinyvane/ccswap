"""GUI-independent Windows dashboard controller.

Deliberately duplicates the menubar.run closures to leave macOS unchanged.
Phase 2 will merge the two controllers after Windows parity is established.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from functools import partial
from typing import Callable, Protocol

from claude_swap.autoswitch import AutoSwitchEngine
from claude_swap.codex import _codex_restart_hint
from claude_swap.codex_autoswitch import CodexAutoSwitchEngine
from claude_swap.exceptions import ClaudeSwitchError, CredentialReadError
from claude_swap.settings import load_settings, set_setting
from claude_swap.snapshot_source import SnapshotSource
from claude_swap.winproc import no_window_kwargs
from claude_swap.menubar import (
    MenuBarSettings, format_title, format_account_label, usage_summary,
    parse_switch_history, _adapt_snapshot, _usage_log_key, format_usage_log,
    tightest_pct, _window_pct, _rolled_weekly_window, EMPTY_SNAPSHOT,
    REFRESH_CHOICES, AUTO_THRESHOLD_CHOICES, TITLE_PCT_CHOICES,
)


SHUTDOWN_DRAIN_SECONDS = 60


class UI(Protocol):
    def notify(self, subtitle: str, message: str) -> None: ...
    def alert(self, message: str) -> None: ...
    def confirm(self, title: str, message: str, ok_label: str) -> bool: ...
    def prompt(self, title: str, message: str, secret: bool = False) -> str | None: ...


@dataclass
class MenuNode:
    label: str = ""
    action: Callable[[], object] | None = None
    checked: bool | None = None
    radio: bool = False
    enabled: bool = True
    children: list[MenuNode] = field(default_factory=list)
    separator: bool = False
    default: bool = False


class DashboardController:

    # Mirrors menubar.run.MenuBarApp.__init__.
    def __init__(self, switcher, ui: UI, *, codex_factory,
                 spawn=threading.Thread, now=time.time, platform=sys.platform,
                 post=lambda action: action(), drain_seconds=SHUTDOWN_DRAIN_SECONDS):
        self.ui = ui
        self._post = post
        self._spawn = spawn
        self._now = now
        self.platform = platform
        self.settings_path = switcher.backup_dir / "menubar_settings.json"
        self.log_path = switcher.backup_dir / "claude-swap.log"
        self._stopped = False
        self._drain_seconds = drain_seconds
        self._refresh_lock = threading.Lock()
        self._next_refresh = now()
        self.switcher = switcher
        self.settings = MenuBarSettings.load(self.settings_path)
        # The supported paced read path: per refresh it fetches only the
        # active account plus (at most once per freshness window) one stale
        # alternate, so an open menu costs O(1) requests per window instead
        # of a full pass per tick — which kept every token at its per-account
        # rate-limit edge. Reused across refreshes to hold its pacing state.
        self._snapshot_source = SnapshotSource(switcher)
        self.snapshot = dict(EMPTY_SNAPSHOT)
        self._dirty = False
        self._snapshot_at = 0.0
        self._refreshing = False
        self._config_path = switcher._get_claude_config_path()
        self._config_mtime = 0.0
        self._last_usage_log: dict = {}  # (provider, account num) -> last-logged (5h, 7d) key
        # Auto-switch engine (the same one `cswap auto` runs), hosted in a
        # background thread while enabled.
        self._engine = None
        self._engine_threads = []
        self._engine_events: list = []
        self._event_lock = threading.Lock()
        # Codex mirror of the above. Construction and snapshotting must
        # degrade to an empty Codex section rather than crash the menu bar
        # (e.g. no file-backed auth store configured), so failures here
        # just leave codex_switcher None and the Codex submenu empty.
        try:
            self.codex_switcher = codex_factory()
        except Exception as e:
            self.switcher._logger.warning("codex switcher unavailable: %s", e)
            self.codex_switcher = None
        self._codex_snapshot_source = (
            SnapshotSource(self.codex_switcher) if self.codex_switcher else None
        )
        self.codex_snapshot = dict(EMPTY_SNAPSHOT)
        # Seed from the current auth.json: left at 0.0 the first sync tick
        # after the constructor's refresh_async() would read as a change and
        # fire a second full two-provider fetch seconds into launch.
        try:
            self._codex_auth_mtime = self.codex_switcher.auth_file.stat().st_mtime
        except (OSError, AttributeError):
            self._codex_auth_mtime = 0.0
        self._codex_engine = None
        self._codex_engine_events: list = []
        # Claude Code integrations: live state read off the main thread
        # (`claude plugin list` takes about a second); None until known.
        # A finished toggle leaves (ok, message) in _claude_note for the
        # sync tick to show on the main thread.
        self._claude_state = {"claude.statusline": None, "claude.mod": None}
        self._claude_busy = False
        self._claude_note = None
        self._dirty = True
        self._start_claude_work()
        self.refresh_async()  # first display fetch
        if self.settings.auto_switch_enabled:
            self._start_engine()
        if self.settings.codex_auto_switch_enabled:
            self._start_codex_engine()

    # Mirrors menubar.run.MenuBarApp.refresh_async.
    def refresh_async(self, full=False):
        with self._refresh_lock:
            if self._refreshing or self._stopped:
                return
            self._refreshing = True
            self._next_refresh = self._now() + self.settings.refresh_interval
        self._spawn(target=self._worker, args=(full,), daemon=True).start()

    # Mirrors menubar.run.MenuBarApp._worker.
    def _worker(self, full):
        # Lock-free handoff: worker only rebinds plain attributes (atomic in
        # CPython); the main-thread sync tick reads them. While the engine
        # runs it already paces all fetching, so the display reads store-only.
        try:
            dirty = False
            try:
                raw = self._snapshot_source.take(
                    full=full, store_only=self._engine is not None
                )
            except Exception:
                # Keep the last good snapshot rather than blanking the menu.
                self.switcher._logger.debug("menubar snapshot failed", exc_info=True)
            else:
                snap = _adapt_snapshot(raw)
                self._log_usage(snap, "claude")
                self.snapshot = snap
                self._snapshot_at = self._now()
                dirty = True
            # Same pass, second provider: a Codex fetch failure must not
            # discard a good Claude snapshot, and vice versa, so each is
            # caught and stored independently.
            if self._codex_snapshot_source is not None:
                try:
                    craw = self._codex_snapshot_source.take(
                        full=full, store_only=self._codex_engine is not None
                    )
                except Exception:
                    self.switcher._logger.debug("menubar codex snapshot failed", exc_info=True)
                else:
                    codex_snap = _adapt_snapshot(craw)
                    self._log_usage(codex_snap, "codex")
                    self.codex_snapshot = codex_snap
                    dirty = True
            if dirty:
                self._dirty = True  # picked up by on_sync_tick on the main thread
        finally:
            self._refreshing = False

    # Mirrors menubar.run.MenuBarApp._log_usage.
    def _log_usage(self, snap, provider):
        """Log each account's session/weekly limits when they change.

        Runs on every refresh (background thread; the logger is thread-safe)
        but de-dupes per (provider, account num) on the (5h, 7d) percentages
        so an idle machine doesn't churn the rotating log with identical
        lines -- namespaced by provider since Claude and Codex accounts
        both number from 1.
        """
        for num, email, _is_active, _display, last_good, _alias, _disabled, _fetched_at in snap["accounts"]:
            key = _usage_log_key(last_good)
            dedupe_key = (provider, num)
            if key == (None, None) or self._last_usage_log.get(dedupe_key) == key:
                continue
            line = format_usage_log(email, last_good)
            if line:
                self.switcher._logger.info(line)
                self._last_usage_log[dedupe_key] = key

    # Mirrors menubar.run.MenuBarApp._detect_active_change.
    def _detect_active_change(self):
        # Reflect account switches from any source (menu, CLI, auto engine)
        # within ~1s. Detecting *which* account is active is a cheap local
        # read of ~/.claude.json -- no Keychain or usage API -- so we can do
        # it on every tick. We gate the read on the file's mtime (a cheap
        # stat) so a large config isn't parsed each second, and only kick a
        # refresh when the active email actually changed (Claude Code rewrites
        # this file often for unrelated reasons).
        if self._refreshing:
            return  # a worker is already in-flight; it refreshes the marker
        try:
            mtime = self._config_path.stat().st_mtime
        except OSError:
            return
        if mtime == self._config_mtime:
            return
        self._config_mtime = mtime
        current = self.switcher._get_current_account()
        email = current[0] if current else None
        if email and email != self.snapshot.get("active_email"):
            self.refresh_async()

    # Mirrors menubar.run.MenuBarApp._detect_codex_active_change.
    def _detect_codex_active_change(self):
        # Codex mirror of _detect_active_change, and it needs the same
        # identity guard for a sharper reason: refresh_async() snapshots
        # *both* providers, so refreshing on every auth.json write would
        # make each unrelated Codex token refresh drag a Claude usage API
        # fetch along with it. current_account_number() is the Codex
        # _get_current_account(): auth.json + sequence.json reads and an
        # in-memory match, no network or Keychain, so it is cheap enough to
        # run whenever the mtime moves.
        if self.codex_switcher is None or self._refreshing:
            return
        try:
            mtime = self.codex_switcher.auth_file.stat().st_mtime
        except OSError:
            return
        if mtime == self._codex_auth_mtime:
            return
        self._codex_auth_mtime = mtime
        try:
            current = self.codex_switcher.current_account_number()
        except Exception:
            return  # unreadable auth store; keep the last good snapshot
        active = next(
            (
                num
                for num, _email, is_active, *_rest in self.codex_snapshot["accounts"]
                if is_active
            ),
            None,
        )
        # Unlike the Claude guard this also fires on current=None (a codex
        # logout), which is a real change the menu should reflect.
        if current != active:
            self.refresh_async()

    # Mirrors menubar.run.MenuBarApp._start_engine.
    def _start_engine(self):
        """Run the core AutoSwitchEngine (live) in a background thread."""
        if self._stopped or self._engine is not None:
            return
        try:
            engine = AutoSwitchEngine(
                self.switcher,
                load_settings(self.switcher.backup_dir),
                self._on_engine_event,
                dry_run=False,
            )
        except Exception as e:  # never let a bad start crash the menu bar
            self.switcher._logger.warning("auto-switch engine failed to start: %s", e)
            self.ui.notify("Auto-switch failed to start", str(e))
            return
        self._engine = engine
        self._start_engine_thread(engine, self._run_engine)

    def _start_engine_thread(self, engine, target):
        self._engine_threads = [(e, t) for e, t in self._engine_threads if t.is_alive()]
        thread = self._spawn(target=target, args=(engine,), daemon=True)
        self._engine_threads.append((engine, thread))
        thread.start()

    # Mirrors menubar.run.MenuBarApp._run_engine.
    def _run_engine(self, engine):
        try:
            engine.run_loop()
        except Exception:
            self.switcher._logger.debug("auto-switch engine crashed", exc_info=True)

    # Mirrors menubar.run.MenuBarApp._stop_engine.
    def _stop_engine(self):
        if self._engine is not None:
            self._engine.stop()
            self._engine = None

    # Mirrors menubar.run.MenuBarApp._restart_engine.
    def _restart_engine(self):
        """Apply changed core settings by restarting the running engine."""
        if self._engine is not None:
            self._stop_engine()
            self._start_engine()

    # Mirrors menubar.run.MenuBarApp._on_engine_event.
    def _on_engine_event(self, event):
        # Runs on the engine thread; must not raise. Queue for the main
        # thread, which surfaces notifications and reacts on the sync tick.
        with self._event_lock:
            self._engine_events.append(event)

    # Mirrors menubar.run.MenuBarApp._drain_engine_events.
    def _drain_engine_events(self):
        with self._event_lock:
            events, self._engine_events = self._engine_events, []
        for ev in events:
            if ev.kind == "switch" and not getattr(ev, "dry_run", False):
                self.ui.notify("Auto-switched account", ev.human())
                self.refresh_async()  # reflect the switch promptly
            elif ev.kind == "account-quarantined":
                self.ui.notify("Account quarantined", ev.human())
            elif ev.kind == "all-exhausted":
                self.ui.notify("All accounts exhausted", ev.human())
            elif ev.kind == "config-warning":
                # e.g. an autoswitch.model name no account reports — the
                # engine emits it once per run; dropping it would leave a
                # menu-bar user with a silently inert filter.
                self.ui.notify("Configuration warning", ev.human())

    # Mirrors menubar.run.MenuBarApp._start_codex_engine.
    def _start_codex_engine(self):
        """Run CodexAutoSwitchEngine (live) in a background thread."""
        if self._stopped or self._codex_engine is not None or self.codex_switcher is None:
            return
        try:
            engine = CodexAutoSwitchEngine(
                self.codex_switcher,
                load_settings(self.codex_switcher.backup_dir),
                self._on_codex_engine_event,
                dry_run=False,
            )
        except Exception as e:  # never let a bad start crash the menu bar
            self.switcher._logger.warning("codex auto-switch engine failed to start: %s", e)
            self.ui.notify("Codex auto-switch failed to start", str(e))
            return
        self._codex_engine = engine
        self._start_engine_thread(engine, self._run_codex_engine)

    # Mirrors menubar.run.MenuBarApp._run_codex_engine.
    def _run_codex_engine(self, engine):
        try:
            engine.run_loop()
        except Exception:
            self.switcher._logger.debug("codex auto-switch engine crashed", exc_info=True)

    # Mirrors menubar.run.MenuBarApp._stop_codex_engine.
    def _stop_codex_engine(self):
        if self._codex_engine is not None:
            self._codex_engine.stop()
            self._codex_engine = None

    # Mirrors menubar.run.MenuBarApp._restart_codex_engine.
    def _restart_codex_engine(self):
        """Apply changed core settings by restarting the running engine."""
        if self._codex_engine is not None:
            self._stop_codex_engine()
            self._start_codex_engine()

    # Mirrors menubar.run.MenuBarApp._on_codex_engine_event.
    def _on_codex_engine_event(self, event):
        with self._event_lock:
            self._codex_engine_events.append(event)

    # Mirrors menubar.run.MenuBarApp._drain_codex_engine_events.
    def _drain_codex_engine_events(self):
        with self._event_lock:
            events, self._codex_engine_events = self._codex_engine_events, []
        for ev in events:
            if ev.kind == "switch" and not getattr(ev, "dry_run", False):
                self.ui.notify("Codex auto-switched account", ev.human())
                self.refresh_async()
            elif ev.kind == "all-exhausted":
                self.ui.notify("All Codex accounts exhausted", ev.human())

    # Mirrors menubar.run.MenuBarApp._threshold.
    def _threshold(self) -> int:
        """Current auto-switch threshold from core settings (for the menu)."""
        try:
            return int(load_settings(self.switcher.backup_dir).threshold)
        except Exception:
            return 0

    # Mirrors menubar.run.MenuBarApp._start_claude_work.
    def _start_claude_work(self, key=None, on=False):
        self._claude_busy = True
        self._spawn(
            target=self._claude_work, args=(key, on), daemon=True
        ).start()

    # Mirrors menubar.run.MenuBarApp._claude_work.
    def _claude_work(self, key, on):
        from claude_swap.claude_integration import is_enabled, set_enabled

        try:
            if key is not None:
                try:
                    message = set_enabled(self.switcher.backup_dir, key, on)
                    self._claude_note = (True, message)
                except Exception as e:
                    self._claude_note = (False, f"Couldn't change {key}: {e}")
            self._claude_state = {k: is_enabled(k) for k in self._claude_state}
        finally:
            self._claude_busy = False
            self._dirty = True

    # Mirrors on_sync_tick; the shell applies the returned dirty state.
    def tick(self) -> bool:
        note, self._claude_note = self._claude_note, None
        if note is not None:
            ok, message = note
            if ok:
                self.ui.notify("Claude Code", message)
            else:
                self._post(partial(self.ui.alert, message))
        self._detect_active_change()
        self._detect_codex_active_change()
        self._drain_engine_events()
        self._drain_codex_engine_events()
        dirty, self._dirty = self._dirty, False
        return dirty

    # Mirrors the refresh_timer cadence.
    def due_for_refresh(self):
        return not self._stopped and not self._refreshing and self._now() >= self._next_refresh

    # Mirrors on_quit.
    def shutdown(self):
        if self._stopped:
            return
        self._stopped = True
        self._stop_engine()
        self._stop_codex_engine()
        # stop() requests exit; it does not join an in-flight switch transaction.
        # Keep retired threads too (e.g. after a threshold restart). Signal all
        # engines first, then share one bounded wait across both providers.
        deadline = time.monotonic() + self._drain_seconds
        pending = list(self._engine_threads)
        while pending:
            for engine, thread in pending:
                # Codex run_loop clears its stop flag on entry, unlike Claude.
                # Re-signal during the join to cover a delayed thread startup.
                engine.stop()
                thread.join(timeout=max(0, min(0.1, deadline - time.monotonic())))
            pending = [(e, t) for e, t in pending if t.is_alive()]
            if time.monotonic() >= deadline:
                if pending:
                    self.switcher._logger.warning("Timed out waiting for auto-switch shutdown")
                    try:
                        self.ui.notify("Quit", "An auto-switch was still running after 60 s; "
                                       "ccswap exited anyway — run `ccswap list` to check account state.")
                    except Exception:
                        pass
                break
        self._engine_threads = pending

    # Mirrors _save_and_rebuild and _guard.
    def _save_and_rebuild(self):
        self.settings.save(self.settings_path)
        self._dirty = True

    def _guard(self, fn):
        try:
            fn()
            return True
        except ClaudeSwitchError as exc:
            self.ui.alert(str(exc))
            return False

    # Mirrors _notify_switched, _notify_codex_switched and switch callbacks.
    def _switch_action(self, fn, codex=False):
        if self._guard(fn):
            if codex:
                self.ui.notify("Codex account switched", _codex_restart_hint())
            else:
                self.ui.notify("Account switched", "Switch takes effect within ~30s — restart Claude Code to apply immediately.")
            self.refresh_async()

    def switch_to(self, num):
        self._switch_action(lambda: self.switcher.switch_to(str(num)))

    def switch(self, strategy):
        self._switch_action(lambda: self.switcher.switch(strategy=strategy))

    def codex_switch_to(self, num):
        self._switch_action(lambda: self.codex_switcher.switch_to(str(num)), codex=True)

    def codex_rotate(self):
        self._switch_action(lambda: self.codex_switcher.switch(strategy=None), codex=True)

    # Mirrors _make_remove / _make_codex_remove.
    def remove(self, num):
        if self.ui.confirm("Remove account", f"Remove account {num}?", "Remove"):
            if self._guard(lambda: self.switcher.remove_account(str(num), assume_yes=True)):
                self.refresh_async()

    def codex_remove(self, num):
        if self.ui.confirm("Remove account", f"Remove Codex account {num}?", "Remove"):
            if self._guard(lambda: self.codex_switcher.remove_account(str(num), assume_yes=True)):
                self.refresh_async()

    # Mirrors _make_toggle_disabled / _make_codex_toggle_disabled.
    def toggle_disabled(self, num, disabled):
        if self._guard(lambda: self.switcher.set_account_disabled(str(num), not disabled)):
            self.refresh_async()

    def codex_toggle_disabled(self, num, disabled):
        if self._guard(lambda: self.codex_switcher.set_account_disabled(str(num), not disabled)):
            self.refresh_async()

    # Mirrors on_add_login / on_codex_add_login; never prompt on stdin.
    def add_login(self):
        if self._guard(lambda: self.switcher.add_account(slot=None, assume_yes=True)):
            self.refresh_async()

    def codex_add_login(self):
        if self._guard(lambda: self.codex_switcher.add_account(slot=None, assume_yes=True)):
            self.refresh_async()

    # Mirrors on_add_token, with UI-neutral prompts.
    def add_token(self):
        title = "Add account from setup-token"
        email = self.ui.prompt(title, "Email for this token:")
        if not email or not email.strip():
            return
        token = self.ui.prompt(title, "Setup token (sk-ant-oat01-…):", secret=True)
        if not token or not token.strip():
            return
        if self._guard(lambda: self.switcher.add_account_from_token(
            token=token.strip(), email=email.strip(), slot=None, assume_yes=True,
        )):
            self.refresh_async()

    # Mirrors on_refresh_creds, with platform-specific credential guidance.
    def refresh_creds(self):
        if self.switcher._get_current_account() is None:
            self.ui.alert("No active Claude Code login detected. Log in first.")
            return
        try:
            self.switcher.add_account(slot=None, assume_yes=True)
        except CredentialReadError:
            if self.platform == "darwin":
                message = ("Couldn't read the active credential. If the menu bar is running "
                           "as a background/login agent, macOS blocks its Keychain access — "
                           "quit and relaunch it from a Terminal with: ccswap --menubar")
            else:
                message = ("Couldn't read the active credential (~/.claude/.credentials.json). "
                           "Run `claude` in a terminal and log in first.")
            self.ui.alert(message)
            return
        except ClaudeSwitchError as exc:
            self.ui.alert(str(exc))
            return
        self.refresh_async()

    # Mirrors on_toggle_name, on_toggle_scoped, _make_title_pct, _make_interval.
    def toggle_name(self):
        self.settings.show_account_name = not self.settings.show_account_name
        self._save_and_rebuild()

    def toggle_scoped(self):
        self.settings.title_scoped = not self.settings.title_scoped
        self._save_and_rebuild()

    def set_title_pct(self, mode):
        self.settings.title_pct = mode
        self._save_and_rebuild()

    def set_interval(self, secs):
        self.settings.refresh_interval = secs
        self._next_refresh = self._now() + secs
        self._save_and_rebuild()

    # Mirrors on_toggle_autoswitch / on_toggle_codex_autoswitch.
    def toggle_autoswitch(self):
        self.settings.auto_switch_enabled = not self.settings.auto_switch_enabled
        self._save_and_rebuild()
        if self.settings.auto_switch_enabled:
            self._start_engine()
        else:
            self._stop_engine()

    def toggle_codex_autoswitch(self):
        if self.codex_switcher is None:
            return
        self.settings.codex_auto_switch_enabled = not self.settings.codex_auto_switch_enabled
        self._save_and_rebuild()
        if self.settings.codex_auto_switch_enabled:
            self._start_codex_engine()
        else:
            self._stop_codex_engine()

    # Mirrors _make_claude_toggle / _make_threshold.
    def toggle_claude(self, key):
        if not self._claude_busy and self._claude_state[key] is not None:
            self._start_claude_work(key, not self._claude_state[key])
            self._dirty = True

    def set_threshold(self, pct):
        try:
            set_setting(self.switcher.backup_dir, "autoswitch.threshold", str(pct))
        except Exception as exc:
            self.ui.alert(f"Couldn't set threshold: {exc}")
            return
        self._restart_engine()
        self._restart_codex_engine()
        self._dirty = True

    # Mirrors _history_menu / on_open_log.
    def history_entries(self):
        try:
            text = self.log_path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        return parse_switch_history(text)

    def open_log(self):
        if self.log_path.exists():
            subprocess.run(["explorer", f"/select,{self.log_path}"], check=False, **no_window_kwargs())
        else:
            os.startfile(self.log_path.parent)


def build_menu_model(ctrl) -> list[MenuNode]:
    """Mirrors rebuild_menu and its submenu helpers, without GUI objects."""
    def sep():
        return MenuNode(separator=True)

    def info(label):
        return MenuNode(label, enabled=False)

    def accounts(codex=False):
        snap = ctrl.codex_snapshot if codex else ctrl.snapshot
        switch = ctrl.codex_switch_to if codex else ctrl.switch_to
        return [MenuNode(format_account_label(n, email, display, now=ctrl._now(),
                         alias=alias, disabled=disabled, fetched_at=fetched_at),
                         partial(switch, n), checked=active)
                for n, email, active, display, _, alias, disabled, fetched_at in snap['accounts']] or [
                    info("No managed Codex accounts" if codex else "No managed accounts")]

    def management(codex=False):
        snap = ctrl.codex_snapshot if codex else ctrl.snapshot
        add = ctrl.codex_add_login if codex else ctrl.add_login
        remove = ctrl.codex_remove if codex else ctrl.remove
        toggle = ctrl.codex_toggle_disabled if codex else ctrl.toggle_disabled
        adds = [MenuNode("From current login", add)]
        if not codex and hasattr(ctrl.switcher, "add_account_from_token"):
            adds.append(MenuNode("From setup-token…", ctrl.add_token))
        removes, disables = [], []
        for n, email, _, _, _, alias, disabled, _ in snap['accounts']:
            name = f"{alias}  ({email})" if alias and not codex else email
            removes.append(MenuNode(f"{n}  {name}", partial(remove, n)))
            disables.append(MenuNode(f"{n}  {name}", partial(toggle, n, disabled), checked=disabled))
        return [MenuNode("Add account", children=adds),
                MenuNode("Disable / enable account", children=disables or [info("No managed accounts")]),
                MenuNode("Remove account", children=removes or [info("No managed accounts")])]

    settings = ctrl.settings
    pct_labels = {"off": "None", "5h": "Session (5h)", "7d": "Weekly (7d)", "both": "Both (5h · 7d)"}
    interval_labels = {30: "30 seconds", 60: "60 seconds", 300: "5 minutes"}
    current = ctrl._threshold()
    options = [
        MenuNode("Show account name in menu bar", ctrl.toggle_name, checked=settings.show_account_name),
        MenuNode("Title percentage", children=[MenuNode(pct_labels[m], partial(ctrl.set_title_pct, m),
                 checked=settings.title_pct == m, radio=True) for m in TITLE_PCT_CHOICES]),
        MenuNode("Show model limits in title", ctrl.toggle_scoped, checked=settings.title_scoped),
        MenuNode("Refresh interval", children=[MenuNode(interval_labels[s], partial(ctrl.set_interval, s),
                 checked=settings.refresh_interval == s, radio=True) for s in REFRESH_CHOICES]),
        MenuNode("Auto-switch accounts", ctrl.toggle_autoswitch, checked=settings.auto_switch_enabled),
        MenuNode("Auto-switch Codex accounts", ctrl.toggle_codex_autoswitch,
                 checked=bool(ctrl.codex_switcher and settings.codex_auto_switch_enabled),
                 enabled=ctrl.codex_switcher is not None),
        MenuNode("Auto-switch threshold", children=[MenuNode(f"{p}%", partial(ctrl.set_threshold, p),
                 checked=current == p, radio=True) for p in AUTO_THRESHOLD_CHOICES]),
    ]
    for key, label in (("claude.statusline", "Claude statusline"), ("claude.mod", "Claude Code mod")):
        state = ctrl._claude_state[key]
        known = state is not None and not ctrl._claude_busy
        options.append(MenuNode(label if known else f"{label} (checking…)",
                       partial(ctrl.toggle_claude, key) if known else None,
                       checked=bool(state), enabled=known))
    codex = ([*accounts(True), sep(), MenuNode("Rotate to next", ctrl.codex_rotate),
              sep(), *management(True)] if ctrl.codex_switcher is not None else [info("Codex unavailable")])
    history = [info(line) for line in ctrl.history_entries()] or [info("No switches logged yet")]
    return [*accounts(), sep(), MenuNode("Rotate to next", partial(ctrl.switch, None)),
            MenuNode("Switch to best", partial(ctrl.switch, "best")),
            MenuNode("Next available", partial(ctrl.switch, "next-available")), sep(),
            MenuNode("Codex", children=codex), sep(), *management(),
            MenuNode("Refresh current credentials", ctrl.refresh_creds),
            MenuNode("Switch history", children=[*history, sep(), MenuNode("Open full log…", ctrl.open_log)]),
            sep(), MenuNode("Settings", children=options),
            MenuNode("Refresh now", partial(ctrl.refresh_async, full=True), default=True),
            MenuNode("Quit", ctrl.shutdown)]
