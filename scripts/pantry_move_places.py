#!/usr/bin/env python3
"""Move pantry items between places in bulk: a one-off the owner runs.

Made for the Spice Rack split (2026-12), when about 65 items moved from the
pantry to the new spice rack. Any later bulk move can reuse it.

Run it inside the orchestrator container while it keeps running:

    docker exec -i brain-orchestrator python scripts/pantry_move_places.py - < moves.json
    docker exec -i brain-orchestrator python scripts/pantry_move_places.py --apply - < moves.json

``moves.json`` is ``{"moves": [[item_id, "spice_rack"], ...]}``. It holds ids
only, never names.

Without ``--apply`` it is a dry run: it prints what would move and what would
be skipped, and writes nothing.

``--apply`` does three things, in this order, all in one new folder,
``/app/data/app-backup-pantry-move-<stamp>/`` (host ``data/app/``):

1. It snapshots ``brain_state.db`` into it (sqlite3's backup API, safe while
   the orchestrator writes). The nightly backup skips ``app-backup-*``
   folders (``backup_state.EXCLUDE_DIR_PREFIXES``), so this full copy of the
   state is not carried into every archive: delete the folder once the move
   is checked.
2. It asks the live orchestrator to move the items (``POST /api/pantry/move``
   → ``pantry_manager.move_items``: one transaction, one ledger row per item).
3. It prints the undo moves and writes them to ``undo.json`` (each moved id
   with its old place). Run this script again with ``--apply`` on that file to
   undo.

The move runs in the orchestrator, not here: importing ``pantry_manager``
would import ``shared``, which opens Chroma and loads the embedding model in a
second process (``docs/MEMPALACE.md``: Chroma is not safe for two writers).
This file uses only the standard library.

Output is counts and ids only, never item names: it can end up in a terminal
scrollback or a session log.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

DB_PATH = os.environ.get("STATE_DB_PATH", "/app/data/brain_state.db")
# Fixed, not configurable: the bearer token only ever goes to this process's own orchestrator.
API_URL = "http://127.0.0.1:8888/api/pantry/move"
ENV_FILE = "/app/.env"
TIMEOUT_S = 60


def _token() -> Optional[str]:
    """API_TOKEN from the environment, else from the orchestrator's .env."""
    tok = os.environ.get("API_TOKEN", "").strip()
    if tok:
        return tok
    try:
        for line in Path(ENV_FILE).read_text().splitlines():
            key, sep, val = line.partition("=")
            if sep and key.strip() == "API_TOKEN":
                return val.strip().strip("'\"") or None
    except OSError:
        return None
    return None


def load_moves(source: str) -> List[List[Any]]:
    raw = sys.stdin.read() if source == "-" else Path(source).read_text()
    data = json.loads(raw)
    moves = data.get("moves") if isinstance(data, dict) else None
    if not isinstance(moves, list) or not moves:
        raise ValueError('expected {"moves": [[id, place], ...]} with at least one move')
    return moves


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an error: urllib would carry the Authorization header along."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def post_moves(moves: List[List[Any]], dry_run: bool, token: str) -> Dict[str, Any]:
    body = json.dumps({"moves": moves, "dry_run": dry_run}).encode()
    req = urllib.request.Request(
        API_URL,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    try:
        with _OPENER.open(req, timeout=TIMEOUT_S) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            answer = json.loads(e.read())
        except ValueError:
            answer = None
        if isinstance(answer, dict) and answer.get("error"):
            return {**answer, "ok": False}
        return {"ok": False, "error": f"HTTP {e.code}"}
    except (urllib.error.URLError, OSError, ValueError) as e:
        # Orchestrator down or restarting, or a timeout. A timeout after the server
        # committed leaves no undo file: the ledger rows (note "move") hold each old place.
        return {"ok": False, "error": f"no answer from the orchestrator ({type(e).__name__})"}


def backup_db(db_path: str, dest: str) -> None:
    """A consistent copy of a live WAL database (sqlite3's online backup)."""
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def undo_moves(result: Dict[str, Any]) -> List[List[Any]]:
    """The moves that put every moved item back where it was."""
    return [[m["id"], m["from"]] for m in result.get("moved", [])]


def summary(result: Dict[str, Any], applied: bool) -> str:
    moved = result.get("moved", [])
    by_target: Dict[str, List[int]] = {}
    for m in moved:
        by_target.setdefault(m["to"], []).append(m["id"])
    verb = "Moved" if applied else "Would move"
    lines = [f"{verb} {len(moved)} item(s)."]
    for place, ids in sorted(by_target.items()):
        lines.append(f"  to {place}: {len(ids)}: {sorted(ids)}")
    for reason, ids in sorted((result.get("skipped") or {}).items()):
        lines.append(f"  skipped ({reason}): {len(ids)}: {sorted(ids)}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Move pantry items between places (dry run unless --apply).")
    ap.add_argument("moves", help='JSON file {"moves": [[id, place], ...]}, or - for stdin')
    ap.add_argument("--apply", action="store_true", help="back up the state DB, move, write the undo file")
    args = ap.parse_args(argv)

    try:
        moves = load_moves(args.moves)
    except (OSError, ValueError) as e:
        print(f"Can't read the moves: {e}", file=sys.stderr)
        return 2
    token = _token()
    if not token:
        print("API_TOKEN not found (environment or /app/.env).", file=sys.stderr)
        return 2

    preview = post_moves(moves, True, token)
    if not preview.get("ok"):
        print(f"Refused: {preview.get('error', 'unknown error')}", file=sys.stderr)
        return 1
    print(summary(preview, applied=False))
    if not args.apply:
        print("Dry run: nothing changed. Add --apply to move.")
        return 0
    if not preview.get("moved"):
        print("Nothing to move.")
        return 0

    # From the dry run, in case the apply's answer never arrives: what an undo would be.
    print(f"Undo moves if needed (from the dry run): {json.dumps({'moves': undo_moves(preview)})}")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    folder = Path(DB_PATH).parent / f"app-backup-pantry-move-{stamp}"
    backup = folder / Path(DB_PATH).name
    undo_path = folder / "undo.json"
    old_umask = os.umask(0o077)  # the snapshot and undo file hold personal data: owner-only
    try:
        folder.mkdir()  # never reuses a folder: an existing one fails here, before anything moves
        backup_db(DB_PATH, str(backup))
        print(f"Backup: {backup}")
        result = post_moves(moves, False, token)
        if not result.get("ok"):
            print(f"Refused: {result.get('error', 'unknown error')}. Nothing moved.", file=sys.stderr)
            return 1
        undo = json.dumps({"moves": undo_moves(result)})
        print(f"Undo moves (ids and old places): {undo}")  # also here, in case the file write fails
        undo_path.write_text(undo)
    finally:
        os.umask(old_umask)
    print(summary(result, applied=True))
    print(f"Undo: docker exec brain-orchestrator python scripts/pantry_move_places.py --apply {undo_path}")
    print(f"Once the move is checked, delete {folder} (a full copy of the state, not in the nightly backup).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
