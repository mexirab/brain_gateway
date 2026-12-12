#!/usr/bin/env python3
"""Pair, list, approve and remove Light Phones for the "Jess" tool (docs/LIGHT_PHONE.md).

Run on Jupiter, in the checkout (it reads ./.env and talks to the local
orchestrator with API_TOKEN):

    # open a pairing window and show the QR the tool scans
    python3 scripts/light_pair.py --url https://<jupiter>.<tailnet>.ts.net:10000/light/v1 | qrencode -t ansiutf8

    # re-pair a phone that's already approved (e.g. after a token rotation): no window
    python3 scripts/light_pair.py --url https://<jupiter>.<tailnet>.ts.net:10000/light/v1 --no-window | qrencode -t ansiutf8

    python3 scripts/light_pair.py --list
    python3 scripts/light_pair.py --approve 0f8e7d6c     # the first 8+ characters of the id
    python3 scripts/light_pair.py --remove 0f8e7d6c

Pairing opens a window (LIGHT_PAIRING_WINDOW_SECONDS, default 10 min) in which
the first new phone that registers is approved; outside it a new phone waits
for --approve. After showing the QR the script waits for that approval and
prints the approved phone's id and name: check it matches the id the tool you
scanned with shows. Each Light tool (Jess, Shopping, ...) pairs as its own
device: run the script once per tool. The Budget and Comms apps are never approved by a
window: the script prints its id and the --approve command to run.
The server refuses a window while LIGHT_PREVIOUS_TOKEN is set (use --no-window).
The QR payload is ``{"url": ".../light/v1", "token": "<LIGHT_TOKEN>"}`` and IS
the phone's key: it's only printed into a pipe (e.g. qrencode), never to a
bare terminal unless you pass --force. Don't screenshot or paste it, and don't
let a rendered QR reach captured output (an AI agent's shell, a log): the QR is
the token too. docs/LIGHT_PHONE.md step 7 has a PNG recipe for those cases.

Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

# Apps a pairing window never approves (light_push.LOCKED_TOOLS): tool key → name shown.
LOCKED_APPS = {"budget": "Budget", "comms": "Comms"}


def _env(path: str) -> dict:
    values = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                key, sep, value = line.strip().partition("=")
                if sep and not key.startswith("#"):
                    values[key.strip()] = value.strip().strip("'\"")
    except FileNotFoundError:
        pass
    return values


def _setting(env: dict, name: str, default: str = "") -> str:
    return os.environ.get(name) or env.get(name) or default


def _api(env: dict, method: str, path: str, body: dict | None = None) -> dict:
    port = _setting(env, "SERVICE_ORCHESTRATOR_PORT", "8888")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {_setting(env, 'API_TOKEN')}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 — fixed local URL
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read() or b"{}") | {"http_status": e.code}
        except ValueError:
            return {"ok": False, "error": f"http_{e.code}"}
    except OSError as e:
        return {"ok": False, "error": f"orchestrator unreachable ({type(e).__name__})"}


def _resolve(env: dict, prefix: str) -> str | None:
    if len(prefix) < 8:
        print("Give at least the first 8 characters of the device id", file=sys.stderr)
        return None
    devices = _api(env, "GET", "/api/light/devices").get("devices") or []
    matches = [d["id"] for d in devices if d["id"].startswith(prefix.lower())]
    if len(matches) != 1:
        print(f"{len(matches)} devices match {prefix!r}; see --list", file=sys.stderr)
        return None
    return matches[0]


def _end_stdout() -> None:
    """Close the pipe to the QR renderer so it draws while we keep waiting.

    ``sys.stdout.close()`` isn't enough: Python opens fd 1 with ``closefd=False``,
    so the pipe stays open and ``qrencode`` only drew the QR after the window had
    closed. Point fd 1 at /dev/null instead: that closes our end of the pipe, and
    a stray print afterwards goes nowhere instead of failing.
    """
    sys.stdout.flush()
    devnull = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull, sys.stdout.fileno())
    finally:
        os.close(devnull)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", help="public base URL, ending in /light/v1 (pairing)")
    parser.add_argument("--list", action="store_true", help="list devices")
    parser.add_argument("--approve", metavar="ID", help="approve a waiting device")
    parser.add_argument("--remove", metavar="ID", help="remove a device")
    parser.add_argument("--env-file", default=".env", help="where to read API_TOKEN / LIGHT_TOKEN (default ./.env)")
    parser.add_argument("--force", action="store_true", help="print the pairing payload to a terminal anyway")
    parser.add_argument("--no-window", action="store_true", help="show the QR without opening a pairing window")
    args = parser.parse_args()
    env = _env(args.env_file)
    if not _setting(env, "API_TOKEN"):
        print("API_TOKEN not found (environment or --env-file)", file=sys.stderr)
        return 2

    if args.list:
        out = _api(env, "GET", "/api/light/devices")
        if not out.get("ok", True) and "devices" not in out:
            print(out, file=sys.stderr)
            return 1
        print(f"pairing window open: {out.get('pairing_open')}")
        for d in out.get("devices") or []:
            print(
                f"{d['id'][:8]}  {'approved' if d['approved'] else 'WAITING '}  push={d['push_state']}"
                f" ({d.get('push_host') or '-'})  last_seen={d['last_seen_at']}"
                f"  tool={d.get('tool') or '-'}  {d['name']!r}"
            )
        return 0
    for flag, method, suffix in (("approve", "POST", "/approve"), ("remove", "DELETE", "")):
        prefix = getattr(args, flag)
        if prefix:
            device_id = _resolve(env, prefix)
            if not device_id:
                return 1
            out = _api(env, method, f"/api/light/devices/{device_id}{suffix}")
            print(out)
            return 0 if out.get("ok") else 1

    if not args.url:
        parser.error("--url is required to pair (or use --list / --approve / --remove)")
    parts = urlsplit(args.url)
    if parts.scheme != "https" or not parts.hostname or not parts.path.rstrip("/").endswith("/light/v1"):
        print("--url must be https://<host>[:port]/light/v1", file=sys.stderr)
        return 2
    token = _setting(env, "LIGHT_TOKEN")
    if len(token) < 32:
        print("LIGHT_TOKEN is missing or shorter than 32 characters", file=sys.stderr)
        return 2
    if sys.stdout.isatty() and not args.force:
        print("Refusing to print the phone's key to the terminal: pipe it into a QR renderer,", file=sys.stderr)
        print("  e.g. ... | qrencode -t ansiutf8   (or pass --force)", file=sys.stderr)
        return 2
    payload = json.dumps({"url": args.url.rstrip("/"), "token": token}, separators=(",", ":"))
    if args.no_window:
        print(payload)
        print("No pairing window: this only re-pairs a phone that's already approved.", file=sys.stderr)
        return 0
    devices_before = _api(env, "GET", "/api/light/devices").get("devices") or []
    before = {d["id"] for d in devices_before if d["approved"]}
    known = {d["id"] for d in devices_before}
    opened = _api(env, "POST", "/api/light/pairing")
    if not opened.get("ok"):
        if opened.get("error") == "previous_token_set":
            print("LIGHT_PREVIOUS_TOKEN is set: no new phones until it's cleared. To re-pair an", file=sys.stderr)
            print("already-approved phone, run again with --no-window.", file=sys.stderr)
        else:
            print(f"Couldn't open a pairing window: {opened}", file=sys.stderr)
        return 1
    print(payload, flush=True)
    _end_stdout()  # EOF: the QR renderer draws now, while we wait
    print(f"Pairing window open for {opened['seconds'] // 60} min. Scan the QR with the tool to pair.", file=sys.stderr)
    deadline = time.monotonic() + opened["seconds"]
    while time.monotonic() < deadline:
        time.sleep(3)
        listing = _api(env, "GET", "/api/light/devices")
        new = [d for d in (listing.get("devices") or []) if d["approved"] and d["id"] not in before]
        # Budget and Comms (light_push.LOCKED_TOOLS) are never approved by a window: say how to approve.
        locked = [
            d
            for d in (listing.get("devices") or [])
            if not d["approved"] and d["id"] not in known and d.get("tool") in LOCKED_APPS
        ]
        if locked and not new:
            for d in locked:
                app = LOCKED_APPS[d["tool"]]
                print(
                    f"{app} device {d['id'][:8]} ({d['name']!r}) is waiting: a pairing window never approves the "
                    f"{app} app.",
                    file=sys.stderr,
                )
            if len(locked) > 1:
                # Only one app scanned this code; the other holds the token. Approve neither.
                print(
                    "More than one is waiting, so one isn't yours: approve none, remove them (--remove) and rotate "
                    "LIGHT_TOKEN (docs/LIGHT_PHONE.md → Rotating the token).",
                    file=sys.stderr,
                )
                return 1
            d = locked[0]
            app = LOCKED_APPS[d["tool"]]
            print(
                f"If the {app} app shows the same id, approve it: python3 scripts/light_pair.py --approve {d['id'][:8]}",
                file=sys.stderr,
            )
            return 0
        if new:
            d = new[0]
            print(
                f"Approved device {d['id'][:8]} ({d['name']!r}, tool={d.get('tool') or '-'})."
                " Check the tool you scanned with shows the same id;",
                file=sys.stderr,
            )
            print("if it doesn't, remove it (--remove) and rotate LIGHT_TOKEN.", file=sys.stderr)
            return 0
        if listing.get("pairing_open") is False:
            break
    print("No phone paired in the window. Run again to retry.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
