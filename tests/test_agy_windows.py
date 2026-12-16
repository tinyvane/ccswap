"""Contract tests for Antigravity (Gemini) Windows support and disabled-bucket parsing."""

from __future__ import annotations

import base64
import ctypes
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ccswap import agy, windows_cred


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


def _usage_payload_with_disabled_bucket() -> dict:
    """Matches real agy 1.5.20 `/usage --output-format json` when weekly is exhausted."""
    return {
        "conversation_id": "",
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 0.58,
                                "reset_time": "2099-12-08T07:36:39Z",
                            },
                            {
                                "id": "gemini-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": 0.80,
                                "reset_time": "2099-12-02T15:45:44Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 0,
                                "reset_time": "2099-12-07T17:53:51Z",
                            },
                            {
                                "id": "3p-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "disabled": True,
                                "remaining_fraction": 1,
                            },
                        ],
                    },
                ],
            },
        },
    }


def test_parse_usage_skips_disabled_bucket_without_reset_time():
    parsed = agy.parse_usage(_usage_payload_with_disabled_bucket())
    ids = [w["bucket_id"] for w in parsed["scoped"]]
    assert ids == ["gemini-weekly", "gemini-5h", "3p-weekly"]
    gemini_weekly = parsed["scoped"][0]
    assert gemini_weekly["group"] == "Gemini Models"
    assert gemini_weekly["window"] == "weekly"
    assert gemini_weekly["pct"] == pytest.approx(42.0)
    assert gemini_weekly["resets_at"] == "2099-12-08T07:36:39Z"


def test_parse_usage_rejects_non_disabled_bucket_missing_reset_time():
    doc = _usage_payload_with_disabled_bucket()
    del doc["command"]["data"]["groups"][0]["buckets"][0]["reset_time"]
    with pytest.raises(agy.AgyError, match="invalid or unavailable quota"):
        agy.parse_usage(doc)


def test_parse_usage_rejects_when_all_buckets_disabled():
    doc = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "disabled": True,
                                "remaining_fraction": 1,
                            }
                        ],
                    }
                ]
            },
        },
    }
    with pytest.raises(agy.AgyError, match="invalid or unavailable quota"):
        agy.parse_usage(doc)


def test_conftest_guards_real_windows_cred():
    # Autouse conftest fixture must isolate windows_cred to an in-memory fake.
    assert windows_cred.get_password("gemini", "antigravity") is None
    windows_cred.set_password("gemini", "antigravity", "fake-secret")
    assert windows_cred.get_password("gemini", "antigravity") == "fake-secret"
    assert windows_cred.delete_password("gemini", "antigravity") is True
    assert windows_cred.get_password("gemini", "antigravity") is None


@pytest.mark.no_keychain_fake
def test_windows_cred_target_utf8_roundtrip_and_limits(monkeypatch):
    stored: dict[str, tuple[str, int, bytes]] = {}
    freed: list[int] = []

    class _FakeAdvapi:
        def __init__(self) -> None:
            self.last_error = 0

        def CredReadW(self, target, cred_type, flags, ptr_out):
            assert cred_type == windows_cred.CRED_TYPE_GENERIC
            assert flags == 0
            entry = stored.get(target)
            if entry is None:
                self.last_error = windows_cred.ERROR_NOT_FOUND
                return 0
            user, persist, blob = entry
            buf = (ctypes.c_ubyte * len(blob))(*blob)
            cred = windows_cred.CREDENTIALW()
            cred.Type = cred_type
            cred.TargetName = target
            cred.UserName = user
            cred.Persist = persist
            cred.CredentialBlobSize = len(blob)
            cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
            # Keep buffer alive until CredFree
            cred._keep = buf
            ptr_out._obj.value = ctypes.addressof(cred)
            self._live = cred
            return 1

        def CredFree(self, ptr):
            freed.append(ctypes.cast(ptr, ctypes.c_void_p).value or 0)
            self._live = None

        def CredWriteW(self, cred_ptr, flags):
            assert flags == 0
            cred = cred_ptr._obj
            assert cred.Type == windows_cred.CRED_TYPE_GENERIC
            assert cred.Persist == windows_cred.CRED_PERSIST_LOCAL_MACHINE
            blob = bytes(cred.CredentialBlob[: cred.CredentialBlobSize])
            stored[cred.TargetName] = (cred.UserName, cred.Persist, blob)
            return 1

        def CredDeleteW(self, target, cred_type, flags):
            assert cred_type == windows_cred.CRED_TYPE_GENERIC
            if target not in stored:
                self.last_error = windows_cred.ERROR_NOT_FOUND
                return 0
            del stored[target]
            return 1

    fake = _FakeAdvapi()
    monkeypatch.setattr(windows_cred.sys, "platform", "win32")
    monkeypatch.setattr(windows_cred, "_advapi32", lambda: fake)
    # The mock provides this Windows-only ctypes function on every test platform.
    monkeypatch.setattr(windows_cred.ctypes, "get_last_error", lambda: fake.last_error, raising=False)

    assert windows_cred.get_password("gemini", "antigravity") is None
    windows_cred.set_password("gemini", "antigravity", '{"hello":"世界"}')
    assert "gemini:antigravity" in stored
    assert stored["gemini:antigravity"][0] == "antigravity"
    assert stored["gemini:antigravity"][2] == '{"hello":"世界"}'.encode("utf-8")
    assert windows_cred.get_password("gemini", "antigravity") == '{"hello":"世界"}'
    assert len(freed) == 1
    assert windows_cred.delete_password("gemini", "antigravity") is True
    assert windows_cred.delete_password("gemini", "antigravity") is False

    oversized = "x" * (windows_cred.CRED_MAX_CREDENTIAL_BLOB_SIZE + 1)
    with pytest.raises(windows_cred.WindowsCredError, match="size"):
        windows_cred.set_password("gemini", "antigravity", oversized)


@pytest.fixture
def win_agy_provider(temp_home, monkeypatch):
    for key in agy._SSH_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("AGY_ADC_AUTH", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_GEMINI_DIR", raising=False)
    monkeypatch.setattr(agy, "sys", SimpleNamespace(platform="win32"))
    fake_binary = str((Path.home() / "synthetic-agy.exe").absolute())
    monkeypatch.setattr(agy.shutil, "which", lambda name: fake_binary if name == "agy" else None)
    return agy.AgyAccountSwitcher()


def test_win32_agy_add_list_usage_and_switch(win_agy_provider, monkeypatch):
    first = _auth("one@example.com", "a1", "r1")
    second = _auth("two@example.com", "a2", "r2")
    windows_cred.set_password("gemini", "antigravity", json.dumps(first))

    win_agy_provider.add_account()

    windows_cred.set_password("gemini", "antigravity", json.dumps(second))
    win_agy_provider.add_account()

    seen_calls: list[dict] = []

    def fake_run(cmd, **kwargs):
        seen_calls.append({"cmd": cmd, "kwargs": kwargs})
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(_usage_payload_with_disabled_bucket()),
            stderr="",
        )

    monkeypatch.setattr(agy.spawn, "run", fake_run)
    monkeypatch.setenv("TEMP", r"C:\Temp")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("AGY_CLI_DISABLE_AUTO_UPDATE", "false")
    monkeypatch.setattr(agy.winproc, "no_window_kwargs", lambda: {"creationflags": 0x08000000})

    payload = win_agy_provider.list_payload()
    assert payload["provider"] == "agy"
    assert payload["activeAccountNumber"] == 2
    assert len(payload["accounts"]) == 2
    assert payload["accounts"][0]["error"] is None
    assert len(payload["accounts"][0]["windows"]) == 3
    assert seen_calls, "expected agy /usage subprocess invocation"
    env = seen_calls[0]["kwargs"]["env"]
    assert env["SSH_TTY"] == "/dev/ccswap-usage"
    assert env["TEMP"] == r"C:\Temp"
    assert all(call["kwargs"]["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true" for call in seen_calls)
    assert os.environ["AGY_CLI_DISABLE_AUTO_UPDATE"] == "false"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert seen_calls[0]["kwargs"].get("creationflags") == 0x08000000

    # Switch back to account 1 and verify Windows Credential Manager was updated
    switched = win_agy_provider.switch_to("1", json_output=True)
    assert switched["to"]["email"] == "one@example.com"
    stored = json.loads(windows_cred.get_password("gemini", "antigravity"))
    assert stored["id_token_email"] == "one@example.com"


def test_win32_agy_accepts_go_keyring_base64_prefix(win_agy_provider):
    doc = _auth("b64@example.com")
    encoded = "go-keyring-base64:" + base64.b64encode(json.dumps(doc).encode("utf-8")).decode("ascii")
    windows_cred.set_password("gemini", "antigravity", encoded)
    win_agy_provider.add_account()
    status = win_agy_provider.status(json_output=True)
    assert status["email"] == "b64@example.com"


def test_win32_agy_fallback_conflict_and_marker_fail_closed(win_agy_provider):
    doc = _auth("one@example.com")
    windows_cred.set_password("gemini", "antigravity", json.dumps(doc))
    win_agy_provider.add_account()

    fallback = Path.home() / agy._RELATIVE_AUTH
    other = _auth("one@example.com", refresh="other-ref")
    win_agy_provider._write(fallback, other)
    with pytest.raises(agy.AgyError, match="Windows Credential Manager and fallback file conflict"):
        win_agy_provider._native()
    assert fallback.exists()
    fallback.unlink()

    # A leftover file holding the same login is moved aside, not left to win later.
    win_agy_provider._write(fallback, doc)
    assert win_agy_provider._native().backend == "wincred"
    assert not fallback.exists()
    assert json.loads((win_agy_provider.backup_dir / "stale-fallback.json").read_text()) == doc

    marker = fallback.parent / "cache/antigravity-keyring-unavailable"
    agy._private_dir(marker.parent)
    marker.write_text("1", encoding="utf-8")
    with pytest.raises(agy.AgyError, match="keyring-unavailable"):
        win_agy_provider._native()


def test_win32_agy_preflight_rejects_oversized_credential(win_agy_provider):
    big = _auth("big@example.com", access="a" * 3000)
    login = agy.NativeLogin("wincred", None)
    with pytest.raises(agy.AgyError, match="Windows Credential Manager write size"):
        win_agy_provider._preflight(login, agy.Credential.parse(big))
