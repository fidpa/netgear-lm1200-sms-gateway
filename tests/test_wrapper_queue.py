# Copyright (c) 2025 Marc Allgeier (fidpa)
# SPDX-License-Identifier: MIT
# https://github.com/fidpa/netgear-lm1200-sms-gateway
"""Runs wrapper and poller together: every SMS reaches Telegram, also after a failed attempt."""

import fcntl
import hashlib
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


@pytest.mark.parametrize("field", ["text", "sender", "rxTime"])
def test_half_an_emoji_does_not_block_the_inbox(wrapper, telegram, modem, state_file, field):
    modem.inbox = [sms(1, "one") | {field: "halb \ud83d"}, sms(2, "two")]

    assert wrapper().returncode == 0
    assert "halb \ufffd" in dict(telegram.requests[0])["text"]
    assert received(telegram)[-1] == "two"
    assert waiting(state_file) == []
    # Hash, archive and state file hold the same text
    [archive] = state_file.parent.glob("sms-inbox-*.json")
    hashes = [poller.compute_sms_hash_dict(message) for message in json.loads(archive.read_text())]
    assert json.loads(state_file.read_text())["processed_hashes"] == hashes

    assert wrapper().returncode == 0
    assert len(telegram.requests) == 2


def test_null_text_does_not_block_the_inbox(wrapper, telegram, modem, state_file):
    modem.inbox = [sms(1, "one") | {"text": None}, sms(2, "two")]

    assert wrapper().returncode == 0
    first, second = [dict(request)["text"] for request in telegram.requests]
    assert first.endswith("Time: 24/12/26 10:00:01\n\n")
    assert second.endswith("two")
    assert waiting(state_file) == []


@pytest.mark.parametrize("change", [{}, {"sender": None}, {"rxTime": None}])
def test_sms_that_got_through_before_keeps_its_hash(wrapper, telegram, modem, state_file, change):
    """A new hash would send every SMS in the inbox again after an update."""
    message = sms(1, "Code 📱 471199") | change
    modem.inbox = [message]

    assert wrapper().returncode == 0
    hashed = f"{message['sender']}|{message['rxTime']}|{message['text']}"
    assert json.loads(state_file.read_text())["processed_hashes"] == [hashlib.sha256(hashed.encode()).hexdigest()[:16]]
    assert received(telegram) == ["Code 📱 471199"]


def test_waiting_sms_does_not_wait_for_the_modem(wrapper, telegram, modem, state_file):
    modem.inbox = [sms(1, "Код 471199")]
    telegram.statuses = [500, 500]
    wrapper()
    failures = state_file.parent / "failure_count"

    modem.get_statuses = [500]
    assert wrapper().returncode == 1
    assert waiting(state_file) == ["Код 471199"]
    assert failures.read_text().strip() == "2"  # One run, one failure

    modem.get_statuses = [500]
    # The check of the state file prints this SMS, also where the locale cannot
    result = wrapper(config="SMS_FAILURE_THRESHOLD=9\n", PYTHONIOENCODING="ascii")  # No alert in between
    assert result.returncode == 1  # The modem still fails
    assert received(telegram) == ["Код 471199"] * 3
    assert waiting(state_file) == []
    assert failures.read_text().strip() == "3"


@pytest.mark.parametrize("damage", ["truncated", "not-a-state"])
def test_damaged_state_file_is_not_touched(wrapper, telegram, modem, state_file, damage):
    modem.inbox = [sms(1, "one")]
    telegram.statuses = [500]
    wrapper()
    state = json.loads(state_file.read_text())
    del state["last_processed_sms_id"]  # Valid JSON with a queue jq could still send
    damaged = json.dumps(state).encode()
    if damage == "truncated":
        damaged = damaged[:-20]
    state_file.write_bytes(damaged)

    assert wrapper().returncode == 1
    assert state_file.read_bytes() == damaged
    assert len(telegram.requests) == 1


def test_unreachable_modem_on_the_first_run(wrapper, modem, state_file):
    modem.get_statuses = [500]

    result = wrapper()
    assert result.returncode == 1
    assert "waiting SMS" not in result.stderr
    assert not state_file.exists()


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
