#!/usr/bin/env python3
"""QuotaPool end-to-end demo — 100% local, fake upstream, fake keys.

Spins up a fake "provider" on localhost that rate-limits the FIRST key
once, then runs a real QuotaPool server in front of it and fires 3 chat
requests through the pool:

  request 1 -> key #1 answers
  request 2 -> key #1 gets a 429, pool fails over to key #2 transparently
  request 3 -> key #1 is on cooldown, key #2 answers directly

Then it prints the pool's /status. Run:  python examples/demo_local.py
"""

import json
import os
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from quotapool.core import Config, Pool, ProviderConfig, CooldownConfig
from quotapool.server import serve

SEEN = []
FAILED_ONCE = set()


class FakeUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _reply(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        auth = self.headers.get("Authorization", "")
        SEEN.append(auth)
        key = auth.replace("Bearer ", "")
        if key == "demo-key-1" and SEEN.count("Bearer demo-key-1") == 2:
            FAILED_ONCE.add(key)
            print(f"  [fake upstream] 429 for {key} (simulated rate limit)")
            self._reply(429, {"error": {"message": "rate limited"}})
            return
        print(f"  [fake upstream] 200 for {key}")
        self._reply(200, {"choices": [{"message": {
            "role": "assistant", "content": f"answer served by {key}"}}]})


def chat(port, model="gemini-demo"):
    body = json.dumps({"model": model,
                       "messages": [{"role": "user", "content": "hi"}]}).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/chat/completions", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def main():
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstreamHandler)
    up_port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    os.environ["DEMO_GEMINI_1"] = "demo-key-1"
    os.environ["DEMO_GEMINI_2"] = "demo-key-2"

    config = Config(
        host="127.0.0.1", port=0,
        routing=[("gemini-*", "gemini")],
        providers={"gemini": ProviderConfig(
            name="gemini",
            base_url=f"http://127.0.0.1:{up_port}/v1/chat/completions",
            keys_env=["DEMO_GEMINI_1", "DEMO_GEMINI_2"],
        )},
        cooldown=CooldownConfig(rate_limit_seconds=60, quota_seconds=3600),
    )
    pool = Pool(config)
    server = serve(pool)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"QuotaPool demo on 127.0.0.1:{port} -> fake upstream :{up_port}\n")

    for i in (1, 2, 3):
        status, payload = chat(port)
        content = payload["choices"][0]["message"]["content"]
        print(f"request {i}: HTTP {status} — {content}")

    req = urllib.request.Request(f"http://127.0.0.1:{port}/status")
    with urllib.request.urlopen(req, timeout=10) as resp:
        print("\n/status:")
        print(resp.read().decode())

    server.shutdown()
    upstream.shutdown()
    print("Demo done: 3/3 requests succeeded, one 429 absorbed by failover.")


if __name__ == "__main__":
    main()
