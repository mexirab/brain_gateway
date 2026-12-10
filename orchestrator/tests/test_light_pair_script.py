"""scripts/light_pair.py hands the QR payload to its renderer before it waits.

The runbook pipes the script into ``qrencode``, which only draws once its input
ends. The script must therefore close its end of the pipe right after printing
the payload, while it is still polling for the phone's approval. With the
original ``sys.stdout.close()`` the pipe stayed open (fd 1 is opened with
``closefd=False``), so the QR only appeared after the pairing window had closed.

Runs the real script against a fake orchestrator on a loopback port.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "light_pair.py"
DEVICE_ID = "7e307fbd-1111-4222-8333-444455556666"
FAKE_LIGHT_TOKEN = "t" * 43
FAKE_API_TOKEN = "a" * 43


class _FakeOrchestrator(BaseHTTPRequestHandler):
    approved = threading.Event()

    def _send(self, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.headers.get("Authorization") != f"Bearer {FAKE_API_TOKEN}":
            self.send_error(401)
            return
        if self.path == "/api/light/devices":
            devices = [{"id": DEVICE_ID, "approved": True, "name": "TLP301"}] if self.approved.is_set() else []
            self._send({"devices": devices, "pairing_open": True})
            return
        self.send_error(404)

    def do_POST(self) -> None:
        if self.headers.get("Authorization") != f"Bearer {FAKE_API_TOKEN}":
            self.send_error(401)
            return
        if self.path == "/api/light/pairing":
            self._send({"ok": True, "seconds": 60})
            return
        self.send_error(404)

    def log_message(self, *args) -> None:  # keep test output quiet
        pass


@pytest.fixture
def fake_orchestrator() -> Iterator[int]:
    _FakeOrchestrator.approved.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeOrchestrator)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def _stderr_after_kill(proc: subprocess.Popen) -> str:
    """Stop the script and return what it said, for a failing assert's message."""
    if proc.poll() is None:
        proc.kill()
    _, err = proc.communicate()
    return err.decode(errors="replace")


def test_payload_pipe_ends_while_waiting_for_approval(fake_orchestrator: int, tmp_path: Path) -> None:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "API_TOKEN": FAKE_API_TOKEN,
        "LIGHT_TOKEN": FAKE_LIGHT_TOKEN,
        "SERVICE_ORCHESTRATOR_PORT": str(fake_orchestrator),
    }
    url = "https://jupiter.example.ts.net:10000/light/v1"
    proc = subprocess.Popen(
        [sys.executable, str(_SCRIPT), "--url", url, "--env-file", str(tmp_path / "missing.env")],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        got: dict = {}

        def read_stdout() -> None:
            got["out"] = proc.stdout.read()  # returns only at EOF, like qrencode

        reader = threading.Thread(target=read_stdout, daemon=True)
        reader.start()
        reader.join(timeout=30)  # well under the fake's 60 s window

        if reader.is_alive():
            pytest.fail("stdout never reached EOF while the script waited for approval")
        if proc.poll() is not None:
            pytest.fail(f"the script stopped before the phone was approved: {_stderr_after_kill(proc)}")
        payload = json.loads(got["out"].decode().strip())
        assert payload == {"url": url, "token": FAKE_LIGHT_TOKEN}

        _FakeOrchestrator.approved.set()
        _, err = proc.communicate(timeout=20)
        stderr = err.decode(errors="replace")
        assert proc.returncode == 0, stderr
        assert "Approved device 7e307fbd" in stderr
        assert FAKE_LIGHT_TOKEN not in stderr
        assert FAKE_API_TOKEN not in stderr
    finally:
        if proc.poll() is None:
            _stderr_after_kill(proc)
        proc.stdout.close()
