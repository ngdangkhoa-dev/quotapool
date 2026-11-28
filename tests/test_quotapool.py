"""QuotaPool tests — everything runs against a FAKE upstream on localhost.

No real API keys, no external network. Fake keys are the literal strings
"test-key-1" / "test-key-2".
"""

import json
import os
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from quotapool.core import Pool, load_config
from quotapool.server import serve

KEY1 = "test-key-1"
KEY2 = "test-key-2"


# ---------------------------------------------------------------------------
# Fake upstream
# ---------------------------------------------------------------------------

class FakeUpstream:
    """Records Authorization headers; per-key behaviour is configurable."""

    def __init__(self):
        self.auth_seen: list[str] = []
        self.always_429: set[str] = set()       # keys that always get a 429
        self.fail_once: set[str] = set()        # keys that 429 only once
        self._failed_once: set[str] = set()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _reply(self, status, payload, extra_headers=None):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                self.rfile.read(length)
                auth = self.headers.get("Authorization", "")
                outer.auth_seen.append(auth)
                key = auth.replace("Bearer ", "")
                if key in outer.always_429 or (
                    key in outer.fail_once and key not in outer._failed_once
                ):
                    outer._failed_once.add(key)
                    self._reply(429, {"error": {"message": "rate limited"}})
                    return
                self._reply(200, {
                    "id": "chatcmpl-fake",
                    "choices": [{"message": {"role": "assistant",
                                             "content": f"ok from {key}"}}],
                })

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

CONFIG_TEMPLATE = """
[server]
host = "127.0.0.1"
port = 0

[routing]
"gemini-*" = "gemini"
"openai/*" = "groq"
"llama-*" = "groq"

[providers.gemini]
base_url = "http://127.0.0.1:{port}/v1/chat/completions"
keys_env = ["QP_TEST_GEMINI_1", "QP_TEST_GEMINI_2"]

[providers.groq]
base_url = "http://127.0.0.1:{port}/v1/chat/completions"
keys_env = ["QP_TEST_GROQ_1"]

[cooldown]
rate_limit_seconds = 60
quota_seconds = 3600
"""


@pytest.fixture()
def upstream():
    up = FakeUpstream()
    yield up
    up.stop()


@pytest.fixture()
def pool_server(tmp_path, upstream, monkeypatch):
    monkeypatch.setenv("QP_TEST_GEMINI_1", KEY1)
    monkeypatch.setenv("QP_TEST_GEMINI_2", KEY2)
    monkeypatch.setenv("QP_TEST_GROQ_1", "groq-key-1")
    config_path = tmp_path / "quotapool.toml"
    config_path.write_text(CONFIG_TEMPLATE.format(port=upstream.port))
    config = load_config(str(config_path))
    pool = Pool(config)
    state_path = str(tmp_path / ".quotapool" / "state.json")
    server = serve(pool, state_path=state_path)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield pool, f"http://127.0.0.1:{port}", state_path
    server.shutdown()
    server.server_close()


def post_chat(base: str, model: str):
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "hello"}],
    }).encode()
    req = urllib.request.Request(
        base + "/v1/chat/completions", data=body, method="POST"
    )
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def get(base: str, path: str, accept: str = "application/json"):
    req = urllib.request.Request(base + path)
    req.add_header("Accept", accept)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, resp.headers.get("Content-Type"), resp.read()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_routing_by_model_prefix(pool_server, upstream):
    _, base, _ = pool_server
    status, payload = post_chat(base, "gemini-2.5-flash")
    assert status == 200
    # gemini provider keys were used, not the groq key
    assert upstream.auth_seen[-1] in (f"Bearer {KEY1}", f"Bearer {KEY2}")
    status, _ = post_chat(base, "llama-3.3-70b")
    assert status == 200
    assert upstream.auth_seen[-1] == "Bearer groq-key-1"


def test_unknown_model_rejected(pool_server):
    _, base, _ = pool_server
    status, payload = post_chat(base, "mystery-model-x")
    assert status == 400
    assert "no routing rule" in payload["error"]["message"]


def test_round_robin_across_two_keys(pool_server, upstream):
    _, base, _ = pool_server
    post_chat(base, "gemini-a")
    post_chat(base, "gemini-a")
    post_chat(base, "gemini-a")
    assert upstream.auth_seen == [
        f"Bearer {KEY1}", f"Bearer {KEY2}", f"Bearer {KEY1}",
    ]


def test_429_failover_and_cooldown(pool_server, upstream):
    pool, base, _ = pool_server
    upstream.fail_once.add(KEY1)
    status, payload = post_chat(base, "gemini-a")
    assert status == 200                      # rescued by key 2
    assert payload["choices"][0]["message"]["content"] == f"ok from {KEY2}"
    gemini = pool.providers["gemini"]
    k1 = gemini.keys[0]
    assert k1.errors_429 == 1
    import time
    assert not k1.healthy(time.time())        # key 1 is on cooldown now
    # Next request must skip the cooling key entirely.
    upstream.auth_seen.clear()
    post_chat(base, "gemini-a")
    assert upstream.auth_seen == [f"Bearer {KEY2}"]


def test_all_keys_cooling_returns_clear_429(pool_server, upstream):
    _, base, _ = pool_server
    upstream.always_429.update({KEY1, KEY2})
    status, payload = post_chat(base, "gemini-a")
    assert status == 429
    assert "429" in payload["error"]["message"]
    # And now both are on cooldown: a second request fails fast, still 429.
    status, payload = post_chat(base, "gemini-a")
    assert status == 429
    assert "cooldown" in payload["error"]["message"]


def test_status_counts_after_requests(pool_server):
    _, base, _ = pool_server
    post_chat(base, "gemini-a")
    post_chat(base, "gemini-a")
    post_chat(base, "llama-x")
    status, ctype, raw = get(base, "/status")
    assert status == 200 and "application/json" in ctype
    data = json.loads(raw)
    keys = data["providers"]["gemini"]["keys"]
    assert keys["gemini#1"]["requests"] == 1
    assert keys["gemini#2"]["requests"] == 1
    assert data["providers"]["groq"]["keys"]["groq#1"]["requests"] == 1


def test_status_html_for_browsers(pool_server):
    _, base, _ = pool_server
    status, ctype, raw = get(base, "/status", accept="text/html")
    assert status == 200 and "text/html" in ctype
    assert b"QuotaPool status" in raw
    assert KEY1.encode() not in raw and KEY2.encode() not in raw


def test_state_file_contains_no_keys(pool_server, tmp_path):
    _, base, state_path = pool_server
    post_chat(base, "gemini-a")
    post_chat(base, "gemini-a")
    with open(state_path, encoding="utf-8") as fh:
        content = fh.read()
    assert KEY1 not in content and KEY2 not in content
    assert "groq-key-1" not in content
    data = json.loads(content)
    assert data["providers"]["gemini"]["gemini#1"]["requests"] == 1


def test_missing_env_keys_are_skipped(tmp_path, upstream, monkeypatch):
    monkeypatch.delenv("QP_TEST_GEMINI_1", raising=False)
    monkeypatch.setenv("QP_TEST_GEMINI_2", KEY2)
    monkeypatch.setenv("QP_TEST_GROQ_1", "groq-key-1")
    config_path = tmp_path / "quotapool.toml"
    config_path.write_text(CONFIG_TEMPLATE.format(port=upstream.port))
    pool = Pool(load_config(str(config_path)))
    labels = [k.label for k in pool.providers["gemini"].keys]
    assert labels == ["gemini#2"]


def test_quota_keyword_gets_long_cooldown(pool_server, upstream):
    """A 429 whose body mentions a daily quota cools the key down longer
    than a plain rate-limit 429 (keyword heuristic)."""
    pool, base, _ = pool_server
    import quotapool.core as core

    # Monkey-level check of the heuristic itself:
    short = core._cooldown_seconds(None, b"rate limited, slow down",
                                   pool.config.cooldown)
    long = core._cooldown_seconds(None, b"daily quota exhausted for today",
                                  pool.config.cooldown)
    assert short == 60
    assert long == 3600
