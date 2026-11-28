"""QuotaPool HTTP server: OpenAI-compatible endpoint + /status page."""

from __future__ import annotations

import html
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .core import Pool, forward_chat_completion


def _status_html(pool: Pool) -> bytes:
    state = pool.state_dict()
    rows = []
    for provider, info in state.items():
        for label, k in info["keys"].items():
            if k["healthy"]:
                status = "healthy"
            else:
                status = f"cooldown {k['cooldown_remaining_seconds']:.0f}s"
            last = (
                time.strftime("%H:%M:%S", time.localtime(k["last_used"]))
                if k["last_used"]
                else "—"
            )
            rows.append(
                "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td>"
                "<td>{}</td><td>{}</td></tr>".format(
                    html.escape(provider),
                    html.escape(label),
                    k["requests"],
                    k["errors_429"],
                    html.escape(status),
                    last,
                )
            )
    if not rows:
        rows.append('<tr><td colspan="6">No keys configured.</td></tr>')
    page = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>QuotaPool status</title>
<style>
body {{ font-family: system-ui, sans-serif; background: #0f1419; color: #e6e6e6;
       margin: 2rem auto; max-width: 760px; padding: 0 1rem; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ border: 1px solid #2b3644; padding: .45rem .6rem; text-align: left; }}
th {{ background: #182230; }}
h1 {{ font-size: 1.3rem; }}
p.note {{ color: #9fb0c0; font-size: .9rem; }}
</style></head><body>
<h1>QuotaPool status</h1>
<p class="note">Counters only. Keys are shown by label — key values never
appear here, in logs, or in the state file.</p>
<table><tr><th>Provider</th><th>Key</th><th>Requests</th><th>429s</th>
<th>Status</th><th>Last used</th></tr>
{rows}
</table></body></html>""".format(rows="\n".join(rows))
    return page.encode("utf-8")


def make_handler(pool: Pool, state_path: str | None):
    class QuotaPoolHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # keep stdout clean of key data
            pass

        def _send(self, status: int, body: bytes, content_type: str):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path.rstrip("/") != "/v1/chat/completions":
                self._send(404, b'{"error": {"message": "not found"}}',
                           "application/json")
                return
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length) if length else b"{}"
            result = forward_chat_completion(pool, body)
            if state_path:
                pool.save_state(state_path)
            self._send(result.status, result.body, result.content_type)

        def do_GET(self):
            if self.path.rstrip("/") == "/status":
                accept = self.headers.get("Accept", "")
                if "text/html" in accept:
                    self._send(200, _status_html(pool), "text/html; charset=utf-8")
                else:
                    payload = json.dumps(
                        {"providers": pool.state_dict()}, indent=2
                    ).encode("utf-8")
                    self._send(200, payload, "application/json")
            elif self.path in ("/", ""):
                self._send(200, _status_html(pool), "text/html; charset=utf-8")
            else:
                self._send(404, b'{"error": {"message": "not found"}}',
                           "application/json")

    return QuotaPoolHandler


def serve(pool: Pool, state_path: str | None = None) -> ThreadingHTTPServer:
    handler = make_handler(pool, state_path)
    server = ThreadingHTTPServer((pool.config.host, pool.config.port), handler)
    return server
