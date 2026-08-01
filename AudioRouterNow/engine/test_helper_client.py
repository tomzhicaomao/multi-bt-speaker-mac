"""
test_helper_client.py — protocol tests for the Config-Socket client.

The helper daemon is a C binary; these tests exercise the Python side of the
JSON-lines protocol against a fake UNIX socket server, verifying payloads,
auth-token handling, response parsing, and error paths — without spawning
the real helper.
"""

import json
import os
import socket
import threading
import time
import uuid

import pytest

import helper_client as hc


class MockHelperServer:
    """Tiny threaded UNIX-socket server that records requests and replies
    per command (or via a callable)."""

    def __init__(self, sock_path, responses=None, response_fn=None):
        self.sock_path = sock_path
        self.responses = responses or {}
        self.response_fn = response_fn
        self.received = []
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            os.unlink(sock_path)
        except OSError:
            pass
        self._srv.bind(sock_path)
        self._srv.listen(16)
        self._stop = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            with conn:
                data = b""
                while b"\n" not in data:
                    chunk = conn.recv(8192)
                    if not chunk:
                        break
                    data += chunk
                    if len(data) > 1_000_000:
                        break
                line = data.split(b"\n", 1)[0]
                try:
                    payload = json.loads(line.decode("utf-8"))
                except Exception:
                    payload = {"cmd": "?"}
                self.received.append(payload)
                if self.response_fn is not None:
                    resp = self.response_fn(payload)
                else:
                    cmd = payload.get("cmd")
                    resp = self.responses.get(cmd, {"ok": False, "error": "unknown command"})
                if isinstance(resp, bytes):
                    conn.sendall(resp)
                else:
                    # Compact separators — matches the C helper's output, which
                    # the client matches byte-wise (e.g. '"pong":true').
                    conn.sendall((json.dumps(resp, separators=(",", ":")) + "\n").encode("utf-8"))

    def close(self):
        self._stop = True
        try:
            self._srv.close()
        except OSError:
            pass
        try:
            os.unlink(self.sock_path)
        except OSError:
            pass


@pytest.fixture
def helper_env(tmp_path, monkeypatch):
    """Patch the socket/token paths (socket must be a SHORT path — macOS
    AF_UNIX sockets reject paths longer than ~104 chars)."""
    sock = f"/tmp/arn_test_{os.getpid()}_{uuid.uuid4().hex[:8]}.sock"
    token = str(tmp_path / "helper.token")
    monkeypatch.setattr(hc, "CONFIG_SOCKET", sock)
    monkeypatch.setattr(hc, "TOKEN_PATH", token)
    yield {"sock": sock, "token": token, "tmp": tmp_path}
    try:
        os.unlink(sock)
    except OSError:
        pass


def make_client(token_value="a" * 64):
    """Write a token file and build a client (server not required)."""
    hc.TOKEN_PATH and open(hc.TOKEN_PATH, "w").write(token_value)
    return hc.HelperClient()


def start_server(responses=None, response_fn=None):
    return MockHelperServer(hc.CONFIG_SOCKET, responses=responses, response_fn=response_fn)


# ── token loading ─────────────────────────────────────────────────────────

def test_load_token_missing_file(tmp_path, monkeypatch, helper_env):
    client = hc.HelperClient()
    assert client._auth_token is None


def test_load_token_reads_file(helper_env):
    open(hc.TOKEN_PATH, "w").write("deadbeef\n")
    client = hc.HelperClient()
    assert client._auth_token == "deadbeef"


# ── basic commands ────────────────────────────────────────────────────────

def test_ping(helper_env):
    srv = start_server({"ping": {"ok": True, "pong": True}})
    try:
        client = hc.HelperClient()
        assert client.ping() is True
        assert srv.received[0] == {"cmd": "ping"}
    finally:
        srv.close()


def test_ping_failure_returns_false(helper_env):
    srv = start_server({"ping": {"ok": False, "error": "x"}})
    try:
        client = hc.HelperClient()
        assert client.ping() is False
    finally:
        srv.close()


def test_get_status_parses_fields(helper_env):
    status = {
        "ok": True, "ready": True, "ring_frames": 42, "ioproc_calls": 7,
        "reconnect_count": 0, "ioproc_age_ms": 12, "safe_take": 1,
        "truncated": False, "version": "3.3.1",
        "active": [{"uid": "AAA:output", "ch_offset": 0, "delay_ms": 150,
                    "channel_route": "left", "crossover": "full",
                    "crossover_freq_hz": 200, "mc_channel": 0}],
    }
    srv = start_server({"get_status": status})
    try:
        client = hc.HelperClient()
        got = client.get_status()
        assert got["ready"] is True
        assert got["version"] == "3.3.1"
        assert got["active"][0]["delay_ms"] == 150
        assert srv.received[0] == {"cmd": "get_status"}
    finally:
        srv.close()


# ── multichannel / DSP command payloads (the "1+2" protocol bridge) ───────

def test_set_delay_payload_with_token(helper_env):
    srv = start_server(response_fn=lambda p: {"ok": True, "delay_ms": p.get("delay_ms")})
    try:
        client = make_client("tok123")
        resp = client.set_delay("AA:BB:CC:output", 150)
        assert resp == {"ok": True, "delay_ms": 150}
        assert srv.received[0] == {
            "cmd": "set_delay", "uid": "AA:BB:CC:output", "delay_ms": 150, "token": "tok123",
        }
    finally:
        srv.close()


def test_set_channel_route_payload(helper_env):
    srv = start_server(response_fn=lambda p: {"ok": True, "route": p.get("route")})
    try:
        client = make_client()
        resp = client.set_channel_route("AA:BB:CC:output", "left")
        assert resp["route"] == "left"
        assert srv.received[0]["cmd"] == "set_channel_route"
        assert srv.received[0]["route"] == "left"
        assert srv.received[0]["token"] is not None
    finally:
        srv.close()


def test_set_crossover_payload(helper_env):
    srv = start_server(response_fn=lambda p: {"ok": True, "crossover": p.get("type"), "freq_hz": p.get("freq_hz")})
    try:
        client = make_client()
        resp = client.set_crossover("AA:BB:CC:output", "lowpass", 180)
        assert resp["freq_hz"] == 180
        assert srv.received[0] == {
            "cmd": "set_crossover", "uid": "AA:BB:CC:output",
            "type": "lowpass", "freq_hz": 180, "token": client._auth_token,
        }
    finally:
        srv.close()


def test_set_multichannel_payload(helper_env):
    srv = start_server(response_fn=lambda p: {"ok": True, "mc_channel": p.get("channel")})
    try:
        client = make_client()
        resp = client.set_multichannel("AA:BB:CC:output", 4)
        assert resp["mc_channel"] == 4
        assert srv.received[0] == {
            "cmd": "set_multichannel", "uid": "AA:BB:CC:output", "channel": 4,
            "token": client._auth_token,
        }
        # channel 0 disables the mapping
        client.set_multichannel("AA:BB:CC:output", 0)
        assert srv.received[1]["channel"] == 0
    finally:
        srv.close()


def test_test_tone_payload(helper_env):
    srv = start_server(response_fn=lambda p: {"ok": True, "test_tone": True})
    try:
        client = make_client()
        client.test_tone("AA:BB:CC:output", freq_hz=1000, duration_ms=500)
        assert srv.received[0] == {
            "cmd": "test_tone", "freq_hz": 1000, "duration_ms": 500,
            "uid": "AA:BB:CC:output", "token": client._auth_token,
        }
        # uid-less broadcast form
        client.test_tone()
        assert "uid" not in srv.received[1]
    finally:
        srv.close()


def test_set_outputs_payload(helper_env):
    srv = start_server(response_fn=lambda p: {"ok": True, "added": 2})
    try:
        client = make_client()
        specs = [hc.OutputSpec("AAA:output", 0), hc.OutputSpec("BBB:output", 2)]
        resp = client.set_outputs(specs)
        assert resp["added"] == 2
        payload = srv.received[0]
        assert payload["cmd"] == "set_outputs"
        assert payload["token"] == client._auth_token
        assert payload["outputs"] == [{"uid": "AAA:output", "ch_offset": 0},
                                      {"uid": "BBB:output", "ch_offset": 2}]
    finally:
        srv.close()


def test_set_sample_rate_and_shutdown_payloads(helper_env):
    srv = start_server(response_fn=lambda p: {"ok": True, "rate": p.get("rate", 48000),
                                  "shutting_down": p.get("cmd") == "shutdown"})
    try:
        client = make_client()
        client.set_sample_rate(96000)
        assert srv.received[0] == {"cmd": "set_sample_rate", "rate": 96000, "token": client._auth_token}
        client.shutdown()
        assert srv.received[1] == {"cmd": "shutdown", "token": client._auth_token}
    finally:
        srv.close()


# ── UTF-8 UIDs (ensure_ascii=False contract) ──────────────────────────────

def test_set_delay_utf8_uid_not_escaped(helper_env):
    srv = start_server(response_fn=lambda p: {"ok": True, "delay_ms": p.get("delay_ms")})
    try:
        client = make_client()
        uid = "Pebble-V3:串行号:output"  # CJK chars embedded in CoreAudio UID
        client.set_delay(uid, 80)
        assert srv.received[0]["uid"] == uid
    finally:
        srv.close()


# ── auth retry ────────────────────────────────────────────────────────────

def test_auth_error_reloads_token_and_retries(helper_env):
    """First attempt with the stale token → {"error":"auth"}; the client must
    reload the token file and retry once with the fresh token."""
    open(hc.TOKEN_PATH, "w").write("old_token")
    responses_seen = []

    def responder(p):
        responses_seen.append(p)
        if p.get("token") == "old_token":
            return {"ok": False, "error": "auth"}
        return {"ok": True, "delay_ms": 100}

    srv = start_server(response_fn=responder)
    try:
        client = hc.HelperClient()
        assert client._auth_token == "old_token"
        # rotate the token file before the call — the retry must pick it up
        open(hc.TOKEN_PATH, "w").write("new_token")
        resp = client.set_delay("UID", 100)
        assert resp == {"ok": True, "delay_ms": 100}
        assert [p.get("token") for p in responses_seen] == ["old_token", "new_token"]
        assert client._auth_token == "new_token"
    finally:
        srv.close()


# ── error paths ───────────────────────────────────────────────────────────

def test_send_to_missing_socket_returns_none_from_public_api(helper_env):
    # No server is started → connection refused.
    client = hc.HelperClient()
    assert client.set_delay("UID", 100) is None
    assert client.get_status() is None


def test_invalid_json_response_raises(helper_env):
    srv = MockHelperServer(hc.CONFIG_SOCKET, responses={})
    try:
        # raw handler that writes non-JSON bytes
        srv.response_fn = lambda p: b"not json at all\n"
        client = hc.HelperClient()
        with pytest.raises(RuntimeError):
            client._send_no_lock({"cmd": "get_status"})
    finally:
        srv.close()


# ── version check ─────────────────────────────────────────────────────────

def test_check_helper_version(helper_env):
    cases = [
        ({"ok": True, "version": "3.3.1"}, True),
        ({"ok": True, "version": "3.4.0"}, True),
        ({"ok": True, "version": "3.2.9"}, False),
        ({"ok": True}, False),                       # no version field
        ({"ok": True, "version": "abc"}, False),     # unparsable
    ]
    for status, expected in cases:
        srv = start_server({"get_status": status})
        try:
            client = hc.HelperClient()
            assert client._check_helper_version() is expected, status
        finally:
            srv.close()


# ── readiness / lifecycle ─────────────────────────────────────────────────

def test_wait_for_ready_polls_until_ready(helper_env):
    state = {"calls": 0}

    def responder(p):
        state["calls"] += 1
        return {"ok": True, "ready": state["calls"] >= 3, "version": "3.3.1"}

    srv = start_server(response_fn=responder)
    try:
        client = hc.HelperClient()
        assert client._wait_for_ready(timeout=5.0) is True
        assert state["calls"] >= 3
    finally:
        srv.close()


def test_wait_for_ready_timeout(helper_env):
    srv = start_server({"get_status": {"ok": True, "ready": False, "version": "3.3.1"}})
    try:
        client = hc.HelperClient()
        assert client._wait_for_ready(timeout=0.6) is False
    finally:
        srv.close()


def test_ensure_running_with_alive_socket_returns_true_without_spawn(helper_env, monkeypatch):
    srv = start_server({"get_status": {"ok": True, "ready": True, "version": "3.3.1"},
                        "ping": {"ok": True, "pong": True}})
    try:
        spawn_called = []
        monkeypatch.setattr(hc, "_find_helper_binary",
                            lambda: spawn_called.append(1) or None)
        client = hc.HelperClient()
        assert client.ensure_running() is True
        assert spawn_called == []  # never reached the spawn path
    finally:
        srv.close()


def test_ensure_running_without_binary_returns_false(helper_env, monkeypatch):
    monkeypatch.setattr(hc, "_find_helper_binary", lambda: None)
    client = hc.HelperClient()
    assert client.ensure_running() is False
