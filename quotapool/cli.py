"""QuotaPool command line: serve / status / check."""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__
from .core import Config, Pool, load_config
from .server import serve as make_server

DEFAULT_CONFIG = "quotapool.toml"
DEFAULT_STATE = os.path.join(".quotapool", "state.json")


def _load(config_path: str) -> Config:
    if not os.path.exists(config_path):
        raise SystemExit(
            f"QuotaPool: config file not found: {config_path}\n"
            "Copy examples/quotapool.toml to quotapool.toml and edit it."
        )
    return load_config(config_path)


def cmd_serve(args) -> int:
    config = _load(args.config)
    if args.port:
        config.port = args.port
    if args.host:
        config.host = args.host
    pool = Pool(config)
    pool.load_state(args.state)
    total_keys = sum(len(p) for p in pool.providers.values())
    if total_keys == 0:
        print(
            "QuotaPool: WARNING — no keys found in the environment; "
            "every request will fail until at least one key variable is set.",
            file=sys.stderr,
        )
    server = make_server(pool, state_path=args.state)
    print(
        f"QuotaPool {__version__} listening on "
        f"http://{config.host}:{config.port} "
        f"({total_keys} key(s) across {len(pool.providers)} provider(s))"
    )
    print("POST /v1/chat/completions   GET /status   Ctrl-C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nQuotaPool stopped.")
    return 0


def cmd_status(args) -> int:
    config = _load(args.config)
    pool = Pool(config)
    pool.load_state(args.state)
    state = pool.state_dict()
    print(f"{'Provider':<14}{'Key':<16}{'Requests':>9}{'429s':>6}  Status")
    print("-" * 64)
    for provider, info in state.items():
        if info["key_count"] == 0:
            print(f"{provider:<14}(no keys in environment)")
            continue
        for label, k in info["keys"].items():
            status = (
                "healthy"
                if k["healthy"]
                else f"cooldown {k['cooldown_remaining_seconds']:.0f}s"
            )
            print(
                f"{provider:<14}{label:<16}{k['requests']:>9}"
                f"{k['errors_429']:>6}  {status}"
            )
    if not os.path.exists(args.state):
        print(f"(no state file yet at {args.state} — counters start at zero)")
    return 0


def cmd_check(args) -> int:
    config = _load(args.config)
    ok = True
    print("QuotaPool config check (key values are never printed):")
    for name, pcfg in config.providers.items():
        present = [e for e in pcfg.keys_env if os.environ.get(e, "").strip()]
        missing = [e for e in pcfg.keys_env if e not in present]
        print(f"  {name}: {len(present)}/{len(pcfg.keys_env)} key variable(s) set"
              f"  -> {pcfg.base_url}")
        for env_name in missing:
            print(f"    - {env_name}: not set (skipped)")
        if not present:
            ok = False
    print("Routing rules:")
    for pattern, provider in config.routing:
        mark = "" if provider in config.providers else "  <-- UNKNOWN PROVIDER"
        print(f"  {pattern} -> {provider}{mark}")
        if provider not in config.providers:
            ok = False
    print("OK — ready to serve." if ok else
          "Problems found above — fix them before serving.")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="quotapool",
        description="One local endpoint for all your own AI API keys.",
    )
    parser.add_argument("--version", action="version",
                        version=f"quotapool {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="run the local proxy server")
    p_serve.add_argument("--config", default=DEFAULT_CONFIG)
    p_serve.add_argument("--state", default=DEFAULT_STATE)
    p_serve.add_argument("--host", default=None)
    p_serve.add_argument("--port", type=int, default=None)
    p_serve.set_defaults(func=cmd_serve)

    p_status = sub.add_parser("status", help="print counters from the state file")
    p_status.add_argument("--config", default=DEFAULT_CONFIG)
    p_status.add_argument("--state", default=DEFAULT_STATE)
    p_status.set_defaults(func=cmd_status)

    p_check = sub.add_parser("check", help="validate config and key availability")
    p_check.add_argument("--config", default=DEFAULT_CONFIG)
    p_check.set_defaults(func=cmd_check)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
