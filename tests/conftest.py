# Copyright (c) 2025 Marc Allgeier (fidpa)
# SPDX-License-Identifier: MIT
# https://github.com/fidpa/netgear-lm1200-sms-gateway
"""Local stand-ins for the two remote ends: the LM1200 modem and the Telegram Bot API."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qsl

import pytest

REPO = Path(__file__).resolve().parent.parent


class LocalServer(HTTPServer):
    def __init__(self, handler):
        super().__init__(("127.0.0.1", 0), handler)
        self.address = f"127.0.0.1:{self.server_port}"


class Handler(BaseHTTPRequestHandler):
    def form(self) -> list[tuple[str, str]]:
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        return parse_qsl(body, keep_blank_values=True)

    def answer(self, status: int, body: str = "") -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")  # The LM1200 labels its JSON this way
        self.send_header("Content-Length", str(len(body.encode())))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


def serve(handler):
    server = LocalServer(handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def telegram():
    """Collects the form fields of every request; `statuses` holds the answers to give first."""

    class Telegram(Handler):
        def do_POST(self):
            self.server.requests.append(self.form())
            self.answer(self.server.statuses.pop(0) if self.server.statuses else 200)

    server = serve(Telegram)
    server.requests, server.statuses = [], []
    yield server
    server.shutdown()
    server.server_close()


class Modem(Handler):
    """
    Answers like an LM1200, measured on 2026-12-24: login 204, wrong password 400.
    A session that is not logged in gets HTTP 200 without a message list, and the
    list ends with an empty object.
    """

    def do_GET(self):
        if self.server.get_statuses:
            return self.answer(self.server.get_statuses.pop(0))
        if self.server.logged_in:
            data = {"session": {"userRole": "Admin", "secToken": "1"}, "sms": {"msgs": [*self.server.inbox, {}]}}
        else:
            data = {"session": {"userRole": "Guest", "secToken": "1"}, "sms": {"end": {}}}
        self.answer(200, json.dumps(data))

    def do_POST(self):
        self.server.logins += 1
        if self.server.login_statuses:
            return self.answer(self.server.login_statuses.pop(0))
        if dict(self.form())["session.password"] != "secret":
            return self.answer(400, "Bad Request")
        self.server.logged_in = True
        self.answer(204)


@pytest.fixture
def modem():
    """`get_statuses` and `login_statuses` hold answers to give before the normal ones."""
    server = serve(Modem)
    server.inbox, server.get_statuses, server.login_statuses = [], [], []
    server.logged_in, server.logins = False, 0
    yield server
    server.shutdown()
    server.server_close()


def write_executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def install_curl(tmp_path: Path, telegram) -> None:
    """The real curl, pointed at the local server instead of Telegram. Logs its arguments."""
    write_executable(
        tmp_path / "bin/curl",
        f"""#!/bin/bash
cd {shlex.quote(str(tmp_path))}
printf '%s\\n' "$@" >> curl_args
args=()
while (($#)); do
    if [[ "$1" == "--config" ]]; then
        sed 's|https://api.telegram.org|http://{telegram.address}|' "$2" > curl_config
        args+=(--config curl_config)
        shift 2
    else
        args+=("$1")
        shift
    fi
done
exec {shlex.quote(shutil.which("curl"))} "${{args[@]}}"
""",
    )


@pytest.fixture
def wrapper(tmp_path, telegram, modem):
    """Return a function that runs the installed wrapper with the given arguments and config lines."""
    shutil.copytree(REPO / "src", tmp_path / "app/src", ignore=shutil.ignore_patterns("__pycache__"))
    write_executable(
        tmp_path / "app/venv/bin/python", f'#!/bin/bash\nexec {shlex.quote(sys.executable)} "$@"\n'
    )
    install_curl(tmp_path, telegram)
    (tmp_path / "state").mkdir()

    def run(*args: str, config: str = "", **env: str):
        config_file = tmp_path / "config.env"
        config_file.write_text(
            f"NETGEAR_IP={modem.address}\nNETGEAR_ADMIN_PASSWORD=secret\nSMS_STATE_DIR={tmp_path / 'state'}\n"
            "TELEGRAM_BOT_TOKEN=bot-token\nTELEGRAM_CHAT_ID=4711\nSMS_RETRY_ENABLED=false\n" + config
        )
        base = {"PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}", "LC_ALL": "C.UTF-8",
                "CONFIG_FILE": str(config_file)}
        return subprocess.run(
            ["bash", str(tmp_path / "app/src/netgear_sms_wrapper.sh"), *args],
            env=base | env, cwd=tmp_path, capture_output=True, text=True, timeout=60,
        )

    return run


def sms(id: int, text: str) -> dict:
    """One message as the modem reports it."""
    return {"id": str(id), "sender": "+491700000", "rxTime": f"24/12/26 10:00:{id:02}", "text": text, "read": False}
