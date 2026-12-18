"""Shared fixtures and helpers for the agent-handoff-board test-suite."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_handoff_board.mcp_server import create_http_server  # noqa: E402
from agent_handoff_board.store import HandoffStore  # noqa: E402


# ---------------------------------------------------------------------------
# store fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "board.db"


@pytest.fixture
def store(db_path: Path):
    s = HandoffStore(db_path)
    yield s
    s.close()


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


class HTTPHelper:
    """Tiny client around urllib for the live HTTP server tests."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url

    def request(
        self,
        method: str,
        path: str,
        body=None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, object, dict[str, str], bytes]:
        url = self.base_url + path
        data: bytes | None = None
        hdrs = dict(headers or {})
        if body is not None:
            if isinstance(body, (dict, list)):
                data = json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            elif isinstance(body, str):
                data = body.encode("utf-8")
            else:
                data = body
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read()
                status = resp.status
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:  # 4xx/5xx still carry a body
            raw = exc.read()
            status = exc.code
            resp_headers = {k.lower(): v for k, v in exc.headers.items()}
        parsed: object = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                parsed = raw.decode("utf-8", "replace")
        return status, parsed, resp_headers, raw

    def get(self, path: str, **kw):
        return self.request("GET", path, **kw)

    def post(self, path: str, body=None, **kw):
        return self.request("POST", path, body=body, **kw)

    def rpc(self, payload, **kw):
        return self.request("POST", "/mcp", body=payload, **kw)


@pytest.fixture
def http_server_factory(db_path: Path):
    """Start real BoardHTTPServer instances on an ephemeral port, one per call."""

    started: list[tuple] = []

    def _make(**kwargs):
        store = HandoffStore(db_path)
        server = create_http_server(store, "127.0.0.1", 0, quiet=True, **kwargs)
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        started.append((server, thread, store))
        host, port = server.server_address[:2]
        return HTTPHelper(f"http://127.0.0.1:{port}"), server

    yield _make

    for server, thread, store in started:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.close()


@pytest.fixture
def http(http_server_factory):
    helper, _server = http_server_factory()
    return helper


# ---------------------------------------------------------------------------
# MCP stdio subprocess client
# ---------------------------------------------------------------------------


class StdioClient:
    """Drives ``python -m agent_handoff_board --db <db> mcp --stdio``."""

    def __init__(self, db_path: Path) -> None:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "agent_handoff_board", "--db", str(db_path), "mcp", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
            cwd=str(REPO_ROOT),
        )
        self._lines: "queue.Queue[str | None]" = queue.Queue()
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader.start()
        self._next_id = 0

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def send_raw(self, text: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(text + "\n")
        self.proc.stdin.flush()

    def send(self, message) -> None:
        self.send_raw(json.dumps(message, ensure_ascii=False))

    def recv(self, timeout: float = 15.0):
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:  # pragma: no cover - failure path
            stderr = ""
            if self.proc.poll() is not None and self.proc.stderr is not None:
                stderr = self.proc.stderr.read()
            raise AssertionError(f"timed out waiting for stdio response; stderr={stderr!r}")
        if line is None:  # pragma: no cover - failure path
            stderr = self.proc.stderr.read() if self.proc.stderr is not None else ""
            raise AssertionError(f"stdio server closed stdout; stderr={stderr!r}")
        return json.loads(line)

    def notify(self, method: str, params=None) -> None:
        message: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)

    def request(self, method: str, params=None, req_id=None):
        if req_id is None:
            self._next_id += 1
            req_id = self._next_id
        message: dict = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        return self.recv()

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        response = self.request("tools/call", {"name": name, "arguments": arguments or {}})
        assert "result" in response, response
        return response["result"]

    def initialize(self) -> dict:
        response = self.request(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        )
        self.notify("notifications/initialized")
        return response

    def close(self) -> None:
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        except OSError:  # pragma: no cover
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover
            self.proc.kill()
            self.proc.wait(timeout=5)


@pytest.fixture
def stdio_client(db_path: Path):
    client = StdioClient(db_path)
    try:
        yield client
    finally:
        client.close()
