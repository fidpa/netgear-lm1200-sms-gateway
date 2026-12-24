# Copyright (c) 2025 Marc Allgeier (fidpa)
# SPDX-License-Identifier: MIT
"""A damaged state file must be reported, never replaced by an empty state."""

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import netgear_sms_poller as poller  # noqa: E402

SMS = poller.SMSMessage(id=7, number="+491700000", time="26/12/24 10:00", content="Code 1234", read=False)


def valid_state(**overrides) -> dict:
    state = {
        "last_processed_sms_id": 7,
        "max_sms_id_seen": 7,
        "last_check": time.time(),
        "total_sms_received": 1,
        "last_sms_timestamp": time.time(),
        "latest_sms": {},
        "processed_hashes": [poller.compute_sms_hash(SMS)],
    }
    return state | overrides


DAMAGED = {
    "empty": b"",
    "truncated": json.dumps(valid_state()).encode()[:-20],
    "not-utf8": b"\xff\xfe\x00",
    "null": b"null",
    "list": b"[]",
    "empty-object": b"{}",
    "hashes-null": json.dumps(valid_state(processed_hashes=None)).encode(),
    "hashes-string": json.dumps(valid_state(processed_hashes="abc")).encode(),
    "last-check-string": json.dumps(valid_state(last_check="gestern")).encode(),
}


@pytest.fixture
def state_file(tmp_path, monkeypatch):
    """Redirect all files to tmp_path and replace the modem by an inbox with one SMS."""
    path = tmp_path / "sms-poller-state.json"
    monkeypatch.setattr(poller, "STATE_FILE", path)
    monkeypatch.setattr(poller, "SMS_STORAGE_DIR", tmp_path)
    for name in ("HEALTH_CHECK_STALE_THRESHOLD", "HEALTH_CHECK_PING_MODEM", "SMS_ENCRYPTION_ENABLED"):
        monkeypatch.delenv(name, raising=False)

    async def login(session):
        return True

    async def fetch_sms_list(session):
        return [SMS]

    monkeypatch.setattr(poller, "login", login)
    monkeypatch.setattr(poller, "fetch_sms_list", fetch_sms_list)
    return path


def run(monkeypatch, action: str) -> int:
    monkeypatch.setattr(sys, "argv", ["netgear_sms_poller.py", action])
    return poller.main()


@pytest.fixture(params=DAMAGED.values(), ids=DAMAGED.keys())
def damaged_file(request, state_file):
    state_file.write_bytes(request.param)
    return state_file


def test_health_reports_down(damaged_file, monkeypatch, capsys):
    assert run(monkeypatch, "health") == 2
    assert capsys.readouterr().out.startswith("DOWN: State file corrupt")


def test_check_fails_and_leaves_everything_untouched(damaged_file, monkeypatch):
    before = damaged_file.read_bytes()
    assert run(monkeypatch, "check") == 1
    assert damaged_file.read_bytes() == before
    assert list(damaged_file.parent.iterdir()) == [damaged_file]


def test_status_fails_instead_of_showing_zeros(damaged_file, monkeypatch, capsys):
    assert run(monkeypatch, "status") == 1
    assert "Total SMS Received" not in capsys.readouterr().out


def test_reset_recovers(damaged_file, monkeypatch):
    assert run(monkeypatch, "reset") == 0
    assert run(monkeypatch, "check") == 2
    assert run(monkeypatch, "check") == 0


def test_valid_state_is_healthy_and_deduplicates(state_file, monkeypatch, capsys):
    state_file.write_text(json.dumps(valid_state()))
    assert run(monkeypatch, "health") == 0
    assert capsys.readouterr().out.startswith("HEALTHY")
    assert run(monkeypatch, "check") == 0


def test_first_run_without_state_file(state_file, monkeypatch):
    assert run(monkeypatch, "health") == 2
    assert run(monkeypatch, "check") == 2
    assert run(monkeypatch, "check") == 0


def test_v1_0_state_is_still_migrated(state_file):
    old = valid_state()
    del old["processed_hashes"], old["max_sms_id_seen"]
    old["last_check"] = 0  # integers are valid timestamps
    state_file.write_text(json.dumps(old))
    state = poller.load_state()
    assert (state.max_sms_id_seen, state.processed_hashes) == (7, [])
