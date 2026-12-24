# Copyright (c) 2025 Marc Allgeier (fidpa)
# SPDX-License-Identifier: MIT
# https://github.com/fidpa/netgear-lm1200-sms-gateway
"""Runs `check` against a local modem: errors, retries, the message list and the archive."""

import json
import sys
from datetime import datetime
from pathlib import Path

import pytest
from conftest import sms

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import netgear_sms_poller as poller  # noqa: E402


@pytest.fixture
def check(tmp_path, monkeypatch, modem):
    """Return a function that runs one `check` and returns its exit code."""
    monkeypatch.setattr(poller, "API_URL", f"http://{modem.address}/api/model.json")
    monkeypatch.setattr(poller, "LOGIN_URL", f"http://{modem.address}/Forms/config")
    monkeypatch.setattr(poller, "NETGEAR_PASSWORD", "secret")
    monkeypatch.setattr(poller, "STATE_FILE", tmp_path / "sms-poller-state.json")
    monkeypatch.setattr(poller, "SMS_STORAGE_DIR", tmp_path)
    monkeypatch.setattr(sys, "argv", ["netgear_sms_poller.py", "check"])
    monkeypatch.setenv("SMS_RETRY_ENABLED", "true")
    monkeypatch.setenv("SMS_RETRY_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("SMS_RETRY_INITIAL_DELAY", "0")
    monkeypatch.delenv("SMS_ENCRYPTION_ENABLED", raising=False)
    return poller.main


def state() -> dict:
    return json.loads(poller.STATE_FILE.read_text())


def archive() -> Path:
    return poller.SMS_STORAGE_DIR / f"sms-inbox-{datetime.now():%Y-%m}.json"


@pytest.mark.parametrize("status", [503, 429])
@pytest.mark.parametrize("answers", ["get_statuses", "login_statuses"])
def test_busy_modem_is_retried(check, modem, answers, status):
    modem.inbox = [sms(1, "hello")]
    setattr(modem, answers, [status, status])

    assert check() == 2


def test_retries_end(check, modem):
    modem.get_statuses = [503] * 10

    assert check() == 1
    assert len(modem.get_statuses) == 7


def test_wrong_password_fails_without_retry(check, modem, monkeypatch, caplog):
    monkeypatch.setattr(poller, "NETGEAR_PASSWORD", "wrong")

    assert check() == 1
    assert modem.logins == 1
    assert "Login failed with HTTP 400" in caplog.text


@pytest.mark.parametrize("status", [200, 204, 302])
def test_login_without_effect_is_not_an_empty_inbox(check, modem, status, caplog):
    modem.login_statuses = [status]

    assert check() == 1
    assert "userRole: Guest" in caplog.text
    assert not poller.STATE_FILE.exists()  # No last_check, so `health` cannot report HEALTHY


def test_empty_inbox(check):
    assert check() == 0
    assert state()["total_sms_received"] == 0
    assert state()["last_check"] > 0


def test_end_marker_is_not_an_sms(check, modem):
    modem.inbox = [sms(1, "hello")]

    assert check() == 2
    assert state()["total_sms_received"] == 1
    assert state()["latest_sms"]["content"] == "hello"
    assert check() == 0


def test_sms_text_is_not_logged(check, modem, caplog):
    caplog.set_level("DEBUG")
    modem.inbox = [sms(1, "Code 471199")]

    assert check() == 2
    assert "SMS #1 from +491700000" in caplog.text
    assert "471199" not in caplog.text


@pytest.mark.parametrize("damaged", [b"", b'[{"content": "old"', b"\xff\xfe", b"{}", b'["text"]', b"null"])
def test_damaged_archive_is_kept(check, modem, damaged):
    archive().write_bytes(damaged)
    modem.inbox = [sms(1, "hello")]

    assert check() == 2
    assert [m["content"] for m in json.loads(archive().read_text())] == ["hello"]
    kept = list(archive().parent.glob("*.corrupt-*"))
    assert [f.read_bytes() for f in kept] == [damaged]


def test_intact_archive_is_extended(check, modem):
    modem.inbox = [sms(1, "first")]
    check()
    modem.inbox.append(sms(2, "second"))
    check()

    assert [m["content"] for m in json.loads(archive().read_text())] == ["first", "second"]
    assert not list(archive().parent.glob("*.corrupt-*"))
