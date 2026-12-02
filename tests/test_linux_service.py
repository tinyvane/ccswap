"""Unit tests for the Linux systemd user service (ccswap.linux_service)."""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ccswap import linux_service as service
from ccswap.exceptions import ClaudeSwitchError


def test_require_linux_rejects_other_platforms(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(ClaudeSwitchError, match="only available on Linux"):
        service.status()


def test_build_unit_pins_program_escapes_values_and_forwards_proxies():
    unit = service.build_unit(
        program=["/home/user/.local/bin/ccswap"],
        env={
            "HTTPS_PROXY": "http://user:p%ss@proxy:8080",
            "no_proxy": "localhost,127.0.0.1",
            "SECRET_UNRELATED": "should-not-appear",
        },
    )
    assert 'ExecStart="/home/user/.local/bin/ccswap" "menubar"' in unit
    assert "Restart=on-failure" in unit
    assert "SuccessExitStatus=0 3 4" in unit
    assert "WantedBy=graphical-session.target" in unit
    assert "HTTPS_PROXY=http://user:p%%ss@proxy:8080" in unit
    assert "no_proxy=localhost,127.0.0.1" in unit
    assert "SECRET_UNRELATED" not in unit


def test_status_parses_systemctl_show(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    unit = service.unit_path(home=tmp_path)
    unit.parent.mkdir(parents=True)
    unit.write_text("[Unit]\n", encoding="utf-8")

    monkeypatch.setattr(
        service,
        "_systemctl",
        lambda *args: SimpleNamespace(
            returncode=0,
            stdout=(
                "LoadState=loaded\n"
                "ActiveState=active\n"
                "SubState=running\n"
                "MainPID=9876\n"
                "UnitFileState=enabled\n"
            ),
            stderr="",
        ),
    )

    info = service.status(home=tmp_path)
    assert info["installed"] is True
    assert info["enabled"] is True
    assert info["loaded"] is True
    assert info["state"] == "running"
    assert info["pid"] == 9876
    assert info["unit"] == str(unit)


def test_install_writes_owner_only_unit_and_starts_service(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    calls = []

    def fake_systemctl(*args):
        calls.append(args)
        if args[0] == "show":
            return SimpleNamespace(
                returncode=0,
                stdout="ActiveState=active\nSubState=running\nMainPID=1234\nUnitFileState=enabled\n",
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(service, "_systemctl", fake_systemctl)
    result = service.install(home=tmp_path, program=["/usr/local/bin/ccswap"], env={})

    unit = service.unit_path(home=tmp_path)
    assert unit.exists()
    assert (unit.stat().st_mode & 0o777) == 0o600
    assert calls[:3] == [("daemon-reload",), ("enable", service.LABEL), ("restart", service.LABEL)]
    assert result["state"] == "running" and result["pid"] == 1234


def test_uninstall_disables_and_removes_unit(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    unit = service.unit_path(home=tmp_path)
    unit.parent.mkdir(parents=True)
    unit.write_text("[Unit]\n", encoding="utf-8")

    calls = []

    def fake_systemctl(*args):
        calls.append(args)
        if args[0] == "show":
            active = "inactive" if ("disable", "--now", service.LABEL) in calls else "active"
            return SimpleNamespace(
                returncode=0,
                stdout=f"ActiveState={active}\nSubState=dead\nMainPID=0\nUnitFileState=enabled\n",
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(service, "_systemctl", fake_systemctl)
    result = service.uninstall(home=tmp_path)

    assert not unit.exists()
    assert result["was_loaded"] is True
    assert result["removed_unit"] is True
    assert ("disable", "--now", service.LABEL) in calls
    assert ("daemon-reload",) in calls


def test_restart_running_signals_sigusr1_only_for_matching_marker(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    unit = service.unit_path(home=tmp_path)
    unit.parent.mkdir(parents=True)
    unit.write_text("[Unit]\n", encoding="utf-8")
    monkeypatch.setattr(service, "status", lambda label=service.LABEL, home=None: {"pid": 5555})
    kill_mock = Mock()
    monkeypatch.setattr(os, "kill", kill_mock)

    # Without marker -> does not signal
    assert service.restart_running(backup_dir=tmp_path, home=tmp_path) == {service.LABEL: False}
    kill_mock.assert_not_called()

    # With mismatched marker -> does not signal
    (tmp_path / service.RESTART_MARKER).write_text("9999", encoding="utf-8")
    assert service.restart_running(backup_dir=tmp_path, home=tmp_path) == {service.LABEL: False}
    kill_mock.assert_not_called()

    # With matching marker -> sends SIGUSR1
    (tmp_path / service.RESTART_MARKER).write_text("5555", encoding="utf-8")
    assert service.restart_running(backup_dir=tmp_path, home=tmp_path) == {service.LABEL: True}
    kill_mock.assert_called_once_with(5555, signal.SIGUSR1)
