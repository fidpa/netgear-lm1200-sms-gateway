# Copyright (c) 2025 Marc Allgeier (fidpa)
# SPDX-License-Identifier: MIT
# https://github.com/fidpa/netgear-lm1200-sms-gateway
"""
Runs the real wrapper against a prepared state file and checks what Telegram receives.

Only the edges are replaced: the poller's `check` run (needs a modem) and the
Telegram host. The decryption step uses the real poller module, and the real
curl encodes the request, which a local HTTP server then decodes.
"""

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

SRC = Path(__file__).resolve().parent.parent / "src"


def write_executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


@pytest.fixture
def telegram():
    """Local stand-in for the Telegram API; collects the form fields of every request."""
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            requests.append(parse_qsl(body, keep_blank_values=True))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.requests = requests
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def forward(tmp_path, telegram):
    """Return a function that forwards one stored SMS through the wrapper."""

    def run(content: str, key: bytes | None = None, install_dir: str = "app", **extra_env: str):
        app = tmp_path / install_dir
        shutil.copytree(SRC, app / "src", ignore=shutil.ignore_patterns("__pycache__"))
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        state = {"latest_sms": {"number": "+491", "time": "now", "content": content}}
        (state_dir / "sms-poller-state.json").write_text(json.dumps(state))

        # Exit code 2 = "new SMS"; every other call reaches the real interpreter.
        write_executable(
            app / "venv/bin/python",
            "#!/bin/bash\n"
            '[[ "${2:-}" == "check" ]] && exit 2\n'
            f"printf '%s\\n' \"$@\" >> {shlex.quote(str(tmp_path / 'python_args'))}\n"
            f'exec {shlex.quote(sys.executable)} "$@"\n',
        )
        # The real curl, pointed at the local server instead of Telegram.
        local = f"http://127.0.0.1:{telegram.server_port}"
        write_executable(
            tmp_path / "bin/curl",
            "#!/bin/bash\n"
            f"printf '%s\\n' \"$@\" >> {shlex.quote(str(tmp_path / 'curl_args'))}\n"
            f'exec {shlex.quote(shutil.which("curl"))} "${{@/#https:\\/\\/api.telegram.org/{local}}}"\n',
        )

        env = {
            "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "LC_ALL": "C.UTF-8",
            "CONFIG_FILE": str(tmp_path / "no-config"),
            "SMS_STATE_DIR": str(state_dir),
            "NETGEAR_ADMIN_PASSWORD": "dummy",
            "TELEGRAM_BOT_TOKEN": "dummy",
            "TELEGRAM_CHAT_ID": "4711",
        }
        if key is not None:
            env |= {
                "SMS_ENCRYPTION_ENABLED": "true",
                "SMS_ENCRYPTION_KEY_FILE": str(tmp_path / "no-key-file"),
                "SMS_ENCRYPTION_KEY": key.decode(),
            }
        return subprocess.run(
            ["bash", str(app / "src/netgear_sms_wrapper.sh")],
            env=env | extra_env, cwd=tmp_path, capture_output=True, text=True, timeout=60,
        )

    return run


def assert_arrived(result, telegram, content: str) -> None:
    """Exactly one request with exactly our two fields, and the text unchanged."""
    assert result.returncode == 0, result.stderr
    expected = f"[SMS Gateway] 📱 New SMS\n\nFrom: +491\nTime: now\n\n{content}"
    assert telegram.requests == [[("chat_id", "4711"), ("text", expected)]]


def test_sms_text_is_not_executed(forward, telegram, tmp_path):
    marker = tmp_path / "executed"
    content = f"""ENC:'+str(open("{marker}", "w").close())+'"""
    result = forward(content)

    assert not marker.exists(), "SMS text ran as Python code"
    assert_arrived(result, telegram, content)


@pytest.mark.parametrize("content", [
    "ENC: it's here",
    'ENC:"""quotes"""',
    "ENC:back\\nslash \\x41",
    "ENC:two\nlines\r\nthree",
    "ENC:$(id) `id` ${HOME}",
    "ENC:Grüße 📱",
])
def test_plain_text_with_prefix_arrives_unchanged(forward, telegram, content):
    assert_arrived(forward(content), telegram, content)


@pytest.mark.parametrize("content", [
    "Code 1234&chat_id=666",
    "a=b&text=other&parse_mode=HTML",
    "1+1 = 100%, %26 stays",
    "two\nlines",
    "@/etc/hostname",
    "Grüße 📱",
])
def test_sms_text_stays_one_form_field(forward, telegram, content):
    assert_arrived(forward(content), telegram, content)


@pytest.mark.parametrize("content", ["Code <1234>", "&lt;b&gt;", '<a href="https://example.org">Bank</a>'])
def test_sms_text_is_not_sent_as_markup(forward, telegram, content):
    # assert_arrived rejects a parse_mode field: Telegram refuses a message with a
    # stray "<" in HTML mode, and a sender could hide a link behind harmless text.
    assert_arrived(forward(content), telegram, content)


def test_sms_text_is_not_in_process_arguments(forward, tmp_path):
    forward("ENC:code 471199")

    python_args = (tmp_path / "python_args").read_text()
    assert "decrypt_sms_content" in python_args  # The decryption step did run
    assert "471199" not in python_args
    assert "471199" not in (tmp_path / "curl_args").read_text()


def test_poller_messages_do_not_end_up_in_the_sms(forward, telegram):
    # An invalid level makes the poller module print a warning when it is imported.
    result = forward("ENC:hello", LOG_LEVEL="LOUD")

    assert "Invalid LOG_LEVEL" in result.stderr
    assert_arrived(result, telegram, "ENC:hello")


def test_install_path_is_not_executed(forward, telegram):
    assert_arrived(forward("ENC:hello", install_dir="it's here"), telegram, "ENC:hello")


def test_encrypted_sms_is_decrypted(forward, telegram):
    fernet = pytest.importorskip("cryptography.fernet")
    key = fernet.Fernet.generate_key()
    # The sender's own prefix must survive: only the outer layer is removed.
    text = "ENC:it's 123456"
    stored = "ENC:" + fernet.Fernet(key).encrypt(text.encode()).decode()

    assert_arrived(forward(stored, key), telegram, text)


def test_wrong_key_fails_and_sends_nothing(forward, telegram):
    fernet = pytest.importorskip("cryptography.fernet")
    stored = "ENC:" + fernet.Fernet(fernet.Fernet.generate_key()).encrypt(b"123456").decode()
    result = forward(stored, fernet.Fernet.generate_key())

    assert result.returncode == 1
    assert "Failed to decrypt SMS content" in result.stderr
    assert "Invalid key or corrupted data" in result.stderr
    assert telegram.requests == []
