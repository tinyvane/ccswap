"""Contract tests for Antigravity Linux Secret Service (GNOME Keyring / KWallet) support."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ccswap import agy, linux_secret


def _auth(email: str = "one@example.com", access: str = "tok-1", refresh: str = "ref-1") -> dict:
    return {
        "auth_method": "consumer",
        "id_token_email": email,
        "token": {
            "access_token": access,
            "refresh_token": refresh,
            "expiry": "2099-01-01T00:00:00Z",
        },
    }


def test_conftest_guards_real_linux_secret():
    assert linux_secret.get_password("gemini", "antigravity") is None
    linux_secret.set_password("gemini", "antigravity", "fake-secret")
    assert linux_secret.get_password("gemini", "antigravity") == "fake-secret"
    assert linux_secret.delete_password("gemini", "antigravity") is True
    assert linux_secret.get_password("gemini", "antigravity") is None


@pytest.mark.no_keychain_fake
def test_linux_secret_rejects_non_linux(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(linux_secret.LinuxSecretError, match="only available on Linux"):
        linux_secret.get_password("gemini", "antigravity")


@pytest.mark.no_keychain_fake
def test_linux_secret_dbus_roundtrip_and_locked_error(monkeypatch):
    from dbus_fast import MessageType, Variant
    import dbus_fast.aio

    monkeypatch.setattr(sys, "platform", "linux")
    items: dict[tuple[str, str], tuple[str, bytes]] = {}
    locked_items: dict[tuple[str, str], list[str]] = {}
    collection_locked = {"value": False}
    sessions_closed: list[str] = []

    class _FakeBus:
        def __init__(self, **kwargs):
            pass

        async def connect(self):
            return self

        def disconnect(self):
            pass

        async def call(self, msg):
            if msg.member == "OpenSession":
                return SimpleNamespace(
                    message_type=MessageType.METHOD_RETURN,
                    body=[Variant("s", ""), "/org/freedesktop/secrets/session/s1"],
                )
            if msg.member == "Close":
                sessions_closed.append(msg.path)
                return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[])
            if msg.member == "Get" and msg.body == [linux_secret.COLLECTION_IFACE, "Locked"]:
                return SimpleNamespace(
                    message_type=MessageType.METHOD_RETURN,
                    body=[Variant("b", collection_locked["value"])],
                )
            if msg.member == "SearchItems":
                attrs = msg.body[0]
                key = (attrs["service"], attrs["username"])
                unlocked = [items[key][0]] if key in items else []
                locked = locked_items.get(key, [])
                return SimpleNamespace(
                    message_type=MessageType.METHOD_RETURN,
                    body=[unlocked, locked],
                )
            if msg.member == "GetSecret":
                for path, blob in items.values():
                    if path == msg.path:
                        return SimpleNamespace(
                            message_type=MessageType.METHOD_RETURN,
                            body=[[msg.body[0], b"", blob, "text/plain; charset=utf8"]],
                        )
                return SimpleNamespace(message_type=MessageType.ERROR, body=["not found"])
            if msg.member == "CreateItem":
                props, secret_struct, replace = msg.body
                assert replace is True
                attrs = props[f"{linux_secret.ITEM_IFACE}.Attributes"].value
                key = (attrs["service"], attrs["username"])
                path = f"/org/freedesktop/secrets/collection/login/{len(items) + 1}"
                items[key] = (path, bytes(secret_struct[2]))
                return SimpleNamespace(
                    message_type=MessageType.METHOD_RETURN,
                    body=[path, "/"],
                )
            if msg.member == "Delete":
                for k, (path, _) in list(items.items()):
                    if path == msg.path:
                        del items[k]
                        break
                return SimpleNamespace(
                    message_type=MessageType.METHOD_RETURN,
                    body=["/"],
                )
            raise AssertionError(f"Unexpected D-Bus call: {msg.member}")

    monkeypatch.setattr(dbus_fast.aio, "MessageBus", _FakeBus)

    assert linux_secret.get_password("gemini", "antigravity") is None
    linux_secret.set_password("gemini", "antigravity", "hello-utf8-✓")
    assert linux_secret.get_password("gemini", "antigravity") == "hello-utf8-✓"
    assert linux_secret.delete_password("gemini", "antigravity") is True
    assert linux_secret.delete_password("gemini", "antigravity") is False
    assert len(sessions_closed) == 2

    # Locked item must raise rather than silently return None.
    locked_items[("gemini", "antigravity")] = ["/org/freedesktop/secrets/collection/login/9"]
    with pytest.raises(linux_secret.LinuxSecretError, match="locked"):
        linux_secret.get_password("gemini", "antigravity")

    # Locked collection must refuse writes.
    collection_locked["value"] = True
    with pytest.raises(linux_secret.LinuxSecretError, match="locked"):
        linux_secret.set_password("gemini", "antigravity", "secret")


@pytest.mark.no_keychain_fake
def test_linux_secret_falls_back_to_secret_tool_when_dbus_fast_missing(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(linux_secret, "_has_dbus_fast", lambda: False)
    monkeypatch.setattr(linux_secret.shutil, "which", lambda name: "/usr/bin/secret-tool" if name == "secret-tool" else None)

    store: dict[tuple[str, str], str] = {}

    def fake_run(cmd, **kwargs):
        action = cmd[1]
        if action == "store":
            store[(cmd[4], cmd[6])] = kwargs["input"]
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if action == "lookup":
            val = store.get((cmd[3], cmd[5]))
            return SimpleNamespace(returncode=0 if val is not None else 1, stdout=val or "", stderr="")
        if action == "clear":
            store.pop((cmd[3], cmd[5]), None)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(cmd)

    monkeypatch.setattr(linux_secret.subprocess, "run", fake_run)

    assert linux_secret.get_password("gemini", "antigravity") is None
    linux_secret.set_password("gemini", "antigravity", "payload")
    assert linux_secret.get_password("gemini", "antigravity") == "payload"
    assert linux_secret.delete_password("gemini", "antigravity") is True
    assert linux_secret.get_password("gemini", "antigravity") is None


def test_agy_linux_add_and_switch_via_secret_service(monkeypatch, tmp_path):
    monkeypatch.setattr(agy.sys, "platform", "linux")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(agy.paths, "get_backup_root", lambda: tmp_path / ".claude-swap-backup")
    for k in agy._SSH_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.delenv("AGY_ADC_AUTH", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_GEMINI_DIR", raising=False)

    # First login uses go-keyring-base64 wrapper as produced by zalando/go-keyring.
    first = _auth("first@example.com", "tok-1", "ref-1")
    wrapped = "go-keyring-base64:" + base64.b64encode(json.dumps(first).encode()).decode()
    linux_secret.set_password("gemini", "antigravity", wrapped)

    switcher = agy.AgyAccountSwitcher()
    switcher.add_account()

    second = _auth("second@example.com", "tok-2", "ref-2")
    linux_secret.set_password("gemini", "antigravity", json.dumps(second))
    switcher.add_account()

    # Switch back to account 1 and verify Secret Service was updated and verified.
    result = switcher.switch_to("1")
    assert result["switched"] is True
    assert result["to"]["email"] == "first@example.com"
    stored = json.loads(linux_secret.get_password("gemini", "antigravity"))
    assert stored["id_token_email"] == "first@example.com"


def test_agy_linux_rejects_fallback_conflict_and_keyring_error(monkeypatch, tmp_path):
    monkeypatch.setattr(agy.sys, "platform", "linux")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(agy.paths, "get_backup_root", lambda: tmp_path / ".claude-swap-backup")
    for k in agy._SSH_KEYS:
        monkeypatch.delenv(k, raising=False)

    linux_secret.set_password("gemini", "antigravity", json.dumps(_auth("live@example.com")))
    fallback = tmp_path / agy._RELATIVE_AUTH
    fallback.parent.mkdir(parents=True)
    fallback.write_text(json.dumps(_auth("stale@example.com")), encoding="utf-8")

    switcher = agy.AgyAccountSwitcher()
    with pytest.raises(agy.AgyError, match="Linux Secret Service and fallback file conflict"):
        switcher.add_account()

    fallback.unlink()

    def boom(service, account):
        raise linux_secret.LinuxSecretError("locked")

    monkeypatch.setattr(linux_secret, "get_password", boom)
    with pytest.raises(agy.AgyError, match="Cannot read Antigravity Linux Secret Service"):
        switcher.add_account()
