# Copyright (c) 2025 Marc Allgeier (fidpa)
# SPDX-License-Identifier: MIT
# https://github.com/fidpa/netgear-lm1200-sms-gateway
"""Runs wrapper and poller together: every SMS reaches Telegram, also after a failed attempt."""

import fcntl
import json
import sys
from pathlib import Path

import pytest
from conftest import REPO, sms

sys.path.insert(0, str(REPO / "src"))

import netgear_sms_poller as poller  # noqa: E402


@pytest.fixture
def state_file(tmp_path) -> Path:
    return tmp_path / "state/sms-poller-state.json"


def waiting(state_file) -> list[str]:
    return [entry["content"] for entry in json.loads(state_file.read_text())["pending_sms"]]


def received(telegram) -> list[str]:
    """The last line of every message Telegram got, accepted or not."""
    return [dict(request)["text"].splitlines()[-1] for request in telegram.requests]


def test_every_sms_of_a_run_arrives_in_order(wrapper, telegram, modem, state_file):
    modem.inbox = [sms(1, "one"), sms(2, "two"), sms(3, "three")]

    assert wrapper().returncode == 0
    assert received(telegram) == ["one", "two", "three"]
    assert waiting(state_file) == []


def test_sms_are_not_rate_limited(wrapper, telegram, modem):
    modem.inbox = [sms(1, "one")]
    wrapper(config="RATE_LIMIT_SECONDS=300\n")
    modem.inbox.append(sms(2, "two"))
    wrapper(config="RATE_LIMIT_SECONDS=300\n")

    assert received(telegram) == ["one", "two"]


@pytest.mark.parametrize("status", [401, 429, 500])
def test_failed_sms_is_sent_by_the_next_run(wrapper, telegram, modem, state_file, status):
    modem.inbox = [sms(1, "one"), sms(2, "two")]
    telegram.statuses = [status]

    assert wrapper().returncode == 1
    assert received(telegram) == ["one"]  # The second would fail for the same reason
    assert waiting(state_file) == ["one", "two"]

    assert wrapper().returncode == 0  # No new SMS in this run
    assert received(telegram) == ["one", "one", "two"]
    assert waiting(state_file) == []

    assert wrapper().returncode == 0
    assert len(telegram.requests) == 3


def test_unreachable_telegram_keeps_the_sms(wrapper, telegram, modem, state_file):
    modem.inbox = [sms(1, "one")]
    telegram.server_close()

    result = wrapper()
    assert result.returncode == 1
    assert "Telegram not reachable" in result.stderr
    assert waiting(state_file) == ["one"]


def test_refused_sms_does_not_block_the_others(wrapper, telegram, modem, state_file):
    modem.inbox = [sms(1, "one"), sms(2, "two"), sms(3, "three")]
    telegram.statuses = [400]

    assert wrapper().returncode == 1
    assert received(telegram) == ["one", "two", "three"]
    assert waiting(state_file) == ["one"]


def test_failed_forwarding_counts_as_failure(wrapper, telegram, modem):
    modem.inbox = [sms(1, "one")]
    telegram.statuses = [500, 500]

    wrapper(config="SMS_FAILURE_THRESHOLD=2\n")
    wrapper(config="SMS_FAILURE_THRESHOLD=2\n")
    assert "SMS not forwarded" in received(telegram)[-1]


def test_without_telegram_nothing_waits(wrapper, telegram, modem, state_file):
    modem.inbox = [sms(1, "one")]

    assert wrapper(config="TELEGRAM_BOT_TOKEN=\n").returncode == 0
    assert waiting(state_file) == []
    assert telegram.requests == []


def test_state_of_an_older_version(wrapper, telegram, modem, state_file):
    modem.inbox = [sms(1, "one")]
    wrapper()
    state = json.loads(state_file.read_text())
    del state["pending_sms"]
    state_file.write_text(json.dumps(state))
    modem.inbox.append(sms(2, "two"))

    assert wrapper().returncode == 0
    assert received(telegram) == ["one", "two"]


def test_queue_is_encrypted(wrapper, telegram, modem, state_file):
    fernet = pytest.importorskip("cryptography.fernet")
    config = f"SMS_ENCRYPTION_ENABLED=true\nSMS_ENCRYPTION_KEY_FILE=/none\nSMS_ENCRYPTION_KEY={fernet.Fernet.generate_key().decode()}\n"
    modem.inbox = [sms(1, "Grüße 471199")]
    telegram.statuses = [500]

    wrapper(config=config)
    assert "471199" not in state_file.read_text()
    assert waiting(state_file)[0].startswith("ENC:")

    assert wrapper(config=config).returncode == 0
    assert received(telegram)[-1] == "Grüße 471199"


def test_second_run_leaves_the_work_to_the_first(wrapper, modem, tmp_path):
    with open(tmp_path / "state/.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = wrapper()

    assert result.returncode == 0
    assert "Another run is still active" in result.stderr
    assert modem.logins == 0
    assert wrapper().returncode == 0
    assert modem.logins == 1


def test_curl_arguments(wrapper, modem, tmp_path):
    modem.inbox = [sms(1, "one")]
    wrapper()

    args = (tmp_path / "curl_args").read_text()
    assert "--max-time" in args
    assert "bot-token" not in args
    assert "bot-token/sendMessage" in (tmp_path / "curl_config").read_text()  # The token did arrive


def test_long_sms_is_shortened_only_for_telegram():
    state = poller.SMSPollerState()
    text = "📱" * 3000  # 6000 units for Telegram
    state.update_with_new_sms(poller.SMSMessage(1, "+491", "now", text, False), None)

    queued = state.pending_sms[0]["content"]
    assert len(queued.encode("utf-16-le")) // 2 < 3600
    assert queued.startswith("📱" * 1750 + "\n[shortened")
    assert state.latest_sms["content"] == text


def test_queue_is_bounded(caplog):
    state = poller.SMSPollerState()
    for i in range(poller.PENDING_MAX_SIZE + 2):
        state.update_with_new_sms(poller.SMSMessage(i, "+491", "now", str(i), False), None)

    assert len(state.pending_sms) == poller.PENDING_MAX_SIZE
    assert state.pending_sms[0]["content"] == "2"
    assert "queue is full" in caplog.text
