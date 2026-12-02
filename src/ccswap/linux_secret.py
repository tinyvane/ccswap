"""Linux Secret Service (GNOME Keyring / KWallet) credentials compatible with
Antigravity's Go keyring client (``zalando/go-keyring``).

Importing this module does not connect to D-Bus or access credentials.
Items are stored in the default Secret Service collection with attributes
``{"service": service, "username": account}`` and UTF-8 secret payloads.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import shutil
import subprocess
import sys

SECRETS_BUS = "org.freedesktop.secrets"
SECRETS_PATH = "/org/freedesktop/secrets"
DEFAULT_COLLECTION_PATH = "/org/freedesktop/secrets/aliases/default"
SERVICE_IFACE = "org.freedesktop.Secret.Service"
COLLECTION_IFACE = "org.freedesktop.Secret.Collection"
ITEM_IFACE = "org.freedesktop.Secret.Item"
SESSION_IFACE = "org.freedesktop.Secret.Session"
PROPS_IFACE = "org.freedesktop.DBus.Properties"


class LinuxSecretError(OSError):
    """A Linux Secret Service operation failed without exposing its secret."""


SECRET_ERRORS = (LinuxSecretError, OSError)


def _require_linux() -> None:
    if sys.platform != "linux":
        raise LinuxSecretError("Linux Secret Service is only available on Linux")


def _run_coro(coro):
    """Run an async D-Bus operation safely whether or not a loop is active."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _has_dbus_fast() -> bool:
    try:
        import dbus_fast  # noqa: F401
        import dbus_fast.aio  # noqa: F401
    except ImportError:
        return False
    return True


async def _call_ok(bus, msg, context: str):
    from dbus_fast import MessageType

    try:
        reply = await bus.call(msg)
    except Exception:
        raise LinuxSecretError(context) from None
    if reply.message_type == MessageType.ERROR:
        raise LinuxSecretError(context)
    return reply


async def _open_session(bus) -> str:
    from dbus_fast import Message, Variant

    reply = await _call_ok(
        bus,
        Message(
            destination=SECRETS_BUS,
            path=SECRETS_PATH,
            interface=SERVICE_IFACE,
            member="OpenSession",
            signature="sv",
            body=["plain", Variant("s", "")],
        ),
        "Cannot open Linux Secret Service session",
    )
    if not reply.body or len(reply.body) < 2 or not isinstance(reply.body[1], str):
        raise LinuxSecretError("Invalid Linux Secret Service session reply")
    return reply.body[1]


async def _close_session(bus, session_path: str) -> None:
    from dbus_fast import Message

    try:
        await bus.call(
            Message(
                destination=SECRETS_BUS,
                path=session_path,
                interface=SESSION_IFACE,
                member="Close",
            )
        )
    except Exception:
        pass


async def _search_items(bus, service: str, account: str) -> tuple[list[str], list[str]]:
    from dbus_fast import Message

    reply = await _call_ok(
        bus,
        Message(
            destination=SECRETS_BUS,
            path=SECRETS_PATH,
            interface=SERVICE_IFACE,
            member="SearchItems",
            signature="a{ss}",
            body=[{"service": service, "username": account}],
        ),
        "Cannot search Linux Secret Service",
    )
    if not reply.body or len(reply.body) < 2:
        raise LinuxSecretError("Invalid Linux Secret Service search reply")
    return list(reply.body[0]), list(reply.body[1])


async def _collection_locked(bus, collection_path: str) -> bool:
    from dbus_fast import Message

    reply = await _call_ok(
        bus,
        Message(
            destination=SECRETS_BUS,
            path=collection_path,
            interface=PROPS_IFACE,
            member="Get",
            signature="ss",
            body=[COLLECTION_IFACE, "Locked"],
        ),
        "Cannot inspect Linux Secret Service default collection",
    )
    if not reply.body:
        raise LinuxSecretError("Invalid Linux Secret Service collection reply")
    val = reply.body[0]
    return bool(getattr(val, "value", val))


async def _dbus_get_password(service: str, account: str) -> str | None:
    from dbus_fast import BusType, Message
    from dbus_fast.aio import MessageBus

    try:
        bus = await MessageBus(bus_type=BusType.SESSION).connect()
    except Exception:
        raise LinuxSecretError("Cannot connect to desktop session D-Bus") from None
    try:
        unlocked, locked = await _search_items(bus, service, account)
        if not unlocked:
            if locked:
                raise LinuxSecretError("Linux Secret Service keyring is locked")
            return None
        session = await _open_session(bus)
        try:
            reply = await _call_ok(
                bus,
                Message(
                    destination=SECRETS_BUS,
                    path=unlocked[0],
                    interface=ITEM_IFACE,
                    member="GetSecret",
                    signature="o",
                    body=[session],
                ),
                "Cannot read Linux Secret Service credential",
            )
        finally:
            await _close_session(bus, session)
        if not reply.body or len(reply.body[0]) < 3:
            raise LinuxSecretError("Invalid Linux Secret Service secret payload")
        raw_bytes = bytes(reply.body[0][2])
        try:
            return raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise LinuxSecretError("Linux Secret Service credential is not valid UTF-8") from None
    finally:
        bus.disconnect()


async def _dbus_set_password(service: str, account: str, secret: str) -> None:
    from dbus_fast import BusType, Message, Variant
    from dbus_fast.aio import MessageBus

    try:
        bus = await MessageBus(bus_type=BusType.SESSION).connect()
    except Exception:
        raise LinuxSecretError("Cannot connect to desktop session D-Bus") from None
    try:
        if await _collection_locked(bus, DEFAULT_COLLECTION_PATH):
            raise LinuxSecretError("Linux Secret Service keyring is locked")
        session = await _open_session(bus)
        try:
            props = {
                f"{ITEM_IFACE}.Label": Variant("s", f"Password for '{account}' on '{service}'"),
                f"{ITEM_IFACE}.Attributes": Variant("a{ss}", {"service": service, "username": account}),
            }
            secret_struct = [session, b"", secret.encode("utf-8"), "text/plain; charset=utf8"]
            reply = await _call_ok(
                bus,
                Message(
                    destination=SECRETS_BUS,
                    path=DEFAULT_COLLECTION_PATH,
                    interface=COLLECTION_IFACE,
                    member="CreateItem",
                    signature="a{sv}(oayays)b",
                    body=[props, secret_struct, True],
                ),
                "Cannot write Linux Secret Service credential",
            )
        finally:
            await _close_session(bus, session)
        if not reply.body or len(reply.body) < 2:
            raise LinuxSecretError("Invalid Linux Secret Service write reply")
        item_path, prompt_path = reply.body[0], reply.body[1]
        if prompt_path != "/" or item_path == "/":
            raise LinuxSecretError("Linux Secret Service requires interactive unlock")
    finally:
        bus.disconnect()


async def _dbus_delete_password(service: str, account: str) -> bool:
    from dbus_fast import BusType, Message
    from dbus_fast.aio import MessageBus

    try:
        bus = await MessageBus(bus_type=BusType.SESSION).connect()
    except Exception:
        raise LinuxSecretError("Cannot connect to desktop session D-Bus") from None
    try:
        unlocked, locked = await _search_items(bus, service, account)
        if not unlocked:
            if locked:
                raise LinuxSecretError("Linux Secret Service keyring is locked")
            return False
        for path in unlocked:
            reply = await _call_ok(
                bus,
                Message(
                    destination=SECRETS_BUS,
                    path=path,
                    interface=ITEM_IFACE,
                    member="Delete",
                ),
                "Cannot delete Linux Secret Service credential",
            )
            if reply.body and reply.body[0] != "/":
                raise LinuxSecretError("Linux Secret Service requires interactive unlock")
        return True
    finally:
        bus.disconnect()


def _secret_tool_get(service: str, account: str) -> str | None:
    proc = subprocess.run(
        ["secret-tool", "lookup", "service", service, "username", account],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        return proc.stdout
    if proc.returncode == 1 and not proc.stderr.strip():
        return None
    raise LinuxSecretError("Cannot read Linux Secret Service via secret-tool")


def _secret_tool_set(service: str, account: str, secret: str) -> None:
    proc = subprocess.run(
        [
            "secret-tool", "store",
            f"--label=Password for '{account}' on '{service}'",
            "service", service,
            "username", account,
        ],
        input=secret,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise LinuxSecretError("Cannot write Linux Secret Service via secret-tool")


def _secret_tool_delete(service: str, account: str) -> bool:
    existed = _secret_tool_get(service, account) is not None
    if not existed:
        return False
    proc = subprocess.run(
        ["secret-tool", "clear", "service", service, "username", account],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise LinuxSecretError("Cannot delete Linux Secret Service via secret-tool")
    return True


def get_password(service: str, account: str) -> str | None:
    _require_linux()
    if _has_dbus_fast():
        return _run_coro(_dbus_get_password(service, account))
    if shutil.which("secret-tool"):
        return _secret_tool_get(service, account)
    raise LinuxSecretError(
        "Linux Secret Service requires 'dbus-fast' (install ccswap[menubar]) or 'secret-tool'"
    )


def set_password(service: str, account: str, secret: str) -> None:
    _require_linux()
    if _has_dbus_fast():
        _run_coro(_dbus_set_password(service, account, secret))
        return
    if shutil.which("secret-tool"):
        _secret_tool_set(service, account, secret)
        return
    raise LinuxSecretError(
        "Linux Secret Service requires 'dbus-fast' (install ccswap[menubar]) or 'secret-tool'"
    )


def delete_password(service: str, account: str) -> bool:
    _require_linux()
    if _has_dbus_fast():
        return _run_coro(_dbus_delete_password(service, account))
    if shutil.which("secret-tool"):
        return _secret_tool_delete(service, account)
    raise LinuxSecretError(
        "Linux Secret Service requires 'dbus-fast' (install ccswap[menubar]) or 'secret-tool'"
    )
