"""QuotaPool core: config loading, key pools, routing, upstream forwarding.

Design rules (also stated in the README):
- API keys live ONLY in environment variables. The config file names the
  variables; it never contains a key value.
- Key values are never written to disk, logs, status output or error bodies.
  Keys are referred to by labels such as "gemini#2".
- The state file stores counters only — never prompts, responses or keys.
"""

from __future__ import annotations

import fnmatch
import json
import os
import threading
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass, field

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

DEFAULT_QUOTA_KEYWORDS = [
    "quota",
    "daily",
    "per day",
    "resource_exhausted",
    "resource has been exhausted",
]


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

@dataclass
class ProviderConfig:
    name: str
    base_url: str
    keys_env: list[str]
    user_agent: str | None = None


@dataclass
class CooldownConfig:
    rate_limit_seconds: float = 60.0
    quota_seconds: float = 3600.0
    quota_keywords: list[str] = field(
        default_factory=lambda: list(DEFAULT_QUOTA_KEYWORDS)
    )


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 8799
    upstream_timeout: float = 120.0
    routing: list[tuple[str, str]] = field(default_factory=list)
    providers: dict[str, ProviderConfig] = field(default_factory=dict)
    cooldown: CooldownConfig = field(default_factory=CooldownConfig)


def load_config(path: str) -> Config:
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)

    cfg = Config()
    server = raw.get("server", {})
    cfg.host = str(server.get("host", cfg.host))
    cfg.port = int(server.get("port", cfg.port))
    cfg.upstream_timeout = float(server.get("upstream_timeout", cfg.upstream_timeout))

    for pattern, provider in raw.get("routing", {}).items():
        cfg.routing.append((str(pattern), str(provider)))

    for name, pdata in raw.get("providers", {}).items():
        cfg.providers[name] = ProviderConfig(
            name=name,
            base_url=str(pdata["base_url"]),
            keys_env=[str(k) for k in pdata.get("keys_env", [])],
            user_agent=pdata.get("user_agent"),
        )

    cd = raw.get("cooldown", {})
    if cd:
        cfg.cooldown = CooldownConfig(
            rate_limit_seconds=float(cd.get("rate_limit_seconds", 60.0)),
            quota_seconds=float(cd.get("quota_seconds", 3600.0)),
            quota_keywords=[
                str(k).lower()
                for k in cd.get("quota_keywords", DEFAULT_QUOTA_KEYWORDS)
            ],
        )
    return cfg


# --------------------------------------------------------------------------
# Key pool
# --------------------------------------------------------------------------

@dataclass
class KeyEntry:
    label: str            # e.g. "gemini#1" — safe to display anywhere
    value: str            # the actual key — NEVER logged or persisted
    requests: int = 0
    errors_429: int = 0
    last_used: float | None = None
    cooldown_until: float = 0.0

    def healthy(self, now: float) -> bool:
        return now >= self.cooldown_until

    def cooldown_remaining(self, now: float) -> float:
        return max(0.0, self.cooldown_until - now)


class ProviderPool:
    def __init__(self, config: ProviderConfig, environ: dict | None = None):
        self.config = config
        env = os.environ if environ is None else environ
        self.keys: list[KeyEntry] = []
        for idx, env_name in enumerate(config.keys_env, start=1):
            value = env.get(env_name, "").strip()
            if value:
                self.keys.append(
                    KeyEntry(label=f"{config.name}#{idx}", value=value)
                )
        self._rr = 0
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self.keys)

    def ordered_candidates(self, now: float) -> list[KeyEntry]:
        """Healthy keys in round-robin order starting at the RR pointer."""
        with self._lock:
            if not self.keys:
                return []
            start = self._rr % len(self.keys)
            rotated = self.keys[start:] + self.keys[:start]
            return [k for k in rotated if k.healthy(now)]

    def advance_past(self, key: KeyEntry) -> None:
        with self._lock:
            if key in self.keys:
                self._rr = (self.keys.index(key) + 1) % len(self.keys)


class Pool:
    """All providers + routing + counters + state persistence."""

    def __init__(self, config: Config, environ: dict | None = None):
        self.config = config
        self.providers: dict[str, ProviderPool] = {
            name: ProviderPool(pcfg, environ)
            for name, pcfg in config.providers.items()
        }
        self._state_lock = threading.Lock()

    # -- routing -----------------------------------------------------------
    def route(self, model: str) -> str | None:
        for pattern, provider in self.config.routing:
            if fnmatch.fnmatchcase(model, pattern):
                return provider
        return None

    # -- state file (counters only) ---------------------------------------
    def state_dict(self) -> dict:
        now = time.time()
        out: dict = {}
        for name, pool in self.providers.items():
            keys = {}
            for k in pool.keys:
                keys[k.label] = {
                    "requests": k.requests,
                    "errors_429": k.errors_429,
                    "last_used": k.last_used,
                    "cooldown_remaining_seconds": round(k.cooldown_remaining(now), 1),
                    "healthy": k.healthy(now),
                }
            out[name] = {"keys": keys, "key_count": len(pool.keys)}
        return out

    def save_state(self, path: str) -> None:
        """Persist counters only. Key values are never part of the state."""
        data = {"providers": {}}
        for name, pool in self.providers.items():
            data["providers"][name] = {
                k.label: {
                    "requests": k.requests,
                    "errors_429": k.errors_429,
                    "last_used": k.last_used,
                }
                for k in pool.keys
            }
        with self._state_lock:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, sort_keys=True)
            os.replace(tmp, path)

    def load_state(self, path: str) -> None:
        if not os.path.exists(path):
            return
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return
        for name, keys in data.get("providers", {}).items():
            pool = self.providers.get(name)
            if pool is None:
                continue
            by_label = {k.label: k for k in pool.keys}
            for label, counters in keys.items():
                entry = by_label.get(label)
                if entry is not None:
                    entry.requests = int(counters.get("requests", 0))
                    entry.errors_429 = int(counters.get("errors_429", 0))
                    entry.last_used = counters.get("last_used")


# --------------------------------------------------------------------------
# Forwarding
# --------------------------------------------------------------------------

@dataclass
class ForwardResult:
    status: int
    body: bytes
    content_type: str = "application/json"
    provider: str | None = None
    key_label: str | None = None


def _cooldown_seconds(
    headers, body: bytes, cooldown: CooldownConfig
) -> float:
    """Pick a cooldown length for a 429.

    Retry-After wins when present. Otherwise, if the error body smells like
    a daily-quota exhaustion (simple keyword heuristic — documented as such),
    use the long quota cooldown; else the short rate-limit cooldown.
    """
    retry_after = None
    if headers is not None:
        retry_after = headers.get("Retry-After")
    if retry_after:
        try:
            return max(1.0, float(retry_after))
        except (TypeError, ValueError):
            pass
    text = body.decode("utf-8", errors="replace").lower()
    if any(word in text for word in cooldown.quota_keywords):
        return cooldown.quota_seconds
    return cooldown.rate_limit_seconds


def forward_chat_completion(
    pool: Pool, body: bytes, timeout: float | None = None
) -> ForwardResult:
    """Forward one OpenAI-style chat completion through the pool.

    On a 429 from the upstream, the key is put on cooldown and the next
    healthy key of the same provider is tried within the same request.
    """
    timeout = pool.config.upstream_timeout if timeout is None else timeout
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return ForwardResult(
            400, b'{"error": {"message": "QuotaPool: request body is not valid JSON"}}'
        )
    model = str(payload.get("model", ""))
    provider_name = pool.route(model)
    if provider_name is None:
        msg = f"QuotaPool: no routing rule matches model '{model}'"
        return ForwardResult(
            400,
            json.dumps({"error": {"message": msg}}).encode("utf-8"),
        )
    provider_pool = pool.providers.get(provider_name)
    if provider_pool is None or len(provider_pool) == 0:
        msg = (
            f"QuotaPool: provider '{provider_name}' has no keys available "
            "(check the environment variables named in the config)"
        )
        return ForwardResult(
            503, json.dumps({"error": {"message": msg}}).encode("utf-8"),
            provider=provider_name,
        )

    now = time.time()
    candidates = provider_pool.ordered_candidates(now)
    if not candidates:
        msg = (
            f"QuotaPool: all keys for provider '{provider_name}' are on "
            "cooldown right now"
        )
        return ForwardResult(
            429, json.dumps({"error": {"message": msg}}).encode("utf-8"),
            provider=provider_name,
        )

    pcfg = provider_pool.config
    user_agent = pcfg.user_agent or BROWSER_USER_AGENT
    last_result: ForwardResult | None = None

    for key in candidates:
        req = urllib.request.Request(pcfg.base_url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {key.value}")
        req.add_header("User-Agent", user_agent)
        key.requests += 1
        key.last_used = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp_body = resp.read()
                status = resp.status
                ctype = resp.headers.get("Content-Type", "application/json")
        except urllib.error.HTTPError as exc:
            resp_body = exc.read()
            status = exc.code
            ctype = exc.headers.get("Content-Type", "application/json") if exc.headers else "application/json"
            if status == 429:
                key.errors_429 += 1
                key.cooldown_until = time.time() + _cooldown_seconds(
                    exc.headers, resp_body, pool.config.cooldown
                )
                provider_pool.advance_past(key)
                last_result = ForwardResult(
                    status, resp_body, ctype, provider_name, key.label
                )
                continue
        except urllib.error.URLError as exc:
            msg = (
                f"QuotaPool: cannot reach upstream for provider "
                f"'{provider_name}': {exc.reason}"
            )
            return ForwardResult(
                502, json.dumps({"error": {"message": msg}}).encode("utf-8"),
                provider=provider_name, key_label=key.label,
            )
        provider_pool.advance_past(key)
        return ForwardResult(status, resp_body, ctype, provider_name, key.label)

    # Every candidate returned 429.
    assert last_result is not None
    msg = (
        f"QuotaPool: all keys for provider '{provider_name}' returned 429 "
        "and are now on cooldown"
    )
    return ForwardResult(
        429, json.dumps({"error": {"message": msg}}).encode("utf-8"),
        provider=provider_name, key_label=last_result.key_label,
    )
