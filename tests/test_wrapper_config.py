# Copyright (c) 2025 Marc Allgeier (fidpa)
# SPDX-License-Identifier: MIT
# https://github.com/fidpa/netgear-lm1200-sms-gateway
"""Runs the real wrapper with a real config file: settings, failure alerts and actions."""

import json
import re
import time

import pytest
from conftest import REPO

ALERT = "SMS Poller Error"


def failing_runs_until_alert(wrapper, telegram, modem, **kwargs) -> int | None:
    modem.get_statuses = [500] * 9
    for count in range(1, 6):
        assert wrapper(**kwargs).returncode == 1
        if any(ALERT in value for request in telegram.requests for _, value in request):
            return count
    return None


@pytest.mark.parametrize("line, expected", [
    ("SMS_FAILURE_THRESHOLD=2  # Alert after 2 failures", 2),
    ("SMS_FAILURE_THRESHOLD=4", 4),
    ("SMS_FAILURE_THRESHOLD=abc", 3),
    ("SMS_FAILURE_THRESHOLD=0", 3),
    ("", 3),
])
def test_failure_threshold_comes_from_the_config_file(wrapper, telegram, modem, line, expected):
    # systemd passes the line on as written, with the comment as part of the value
    env = dict([line.split("=", 1)]) if line else {}
    assert failing_runs_until_alert(wrapper, telegram, modem, config=line, **env) == expected


def test_health_without_state(wrapper, modem):
    result = wrapper("health")

    assert (result.returncode, result.stdout) == (2, "DOWN: State file missing\n")
    assert modem.logins == 0


def test_health_uses_state_dir_and_threshold_from_the_config_file(wrapper, tmp_path):
    state = {"last_processed_sms_id": 0, "max_sms_id_seen": 0, "processed_hashes": [], "last_check": time.time() - 60}
    (tmp_path / "state/sms-poller-state.json").write_text(json.dumps(state))

    assert wrapper("health").returncode == 0
    result = wrapper("health", config="HEALTH_CHECK_STALE_THRESHOLD=30\n")
    assert result.returncode == 1
    assert result.stdout.startswith("DEGRADED: Stale state")


def test_unknown_action_is_refused(wrapper, modem):
    assert "invalid choice" in wrapper("halth").stderr
    assert modem.logins == 0


@pytest.mark.parametrize("args", [(), ("check",)])
def test_check_is_the_default(wrapper, modem, args):
    assert wrapper(*args).returncode == 0
    assert modem.logins == 1


def test_password_is_required_only_for_check(wrapper):
    no_password = "NETGEAR_ADMIN_PASSWORD=\n"
    assert "NETGEAR_ADMIN_PASSWORD not set" in wrapper(config=no_password).stderr
    assert wrapper("status", config=no_password).returncode == 0


def test_example_config_has_no_comment_behind_a_value():
    # systemd reads KEY=value  # comment as the value "value  # comment"
    lines = (REPO / "config/config.example.env").read_text().splitlines()
    assert [line for line in lines if re.match(r"\w+=.*#", line)] == []
