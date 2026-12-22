"""
Read-only access to the user's spreadsheet files (the `sheet_files` tool).

LibreOffice on Jupiter (libreoffice/docker-compose.yml) saves .ods / .xlsx files
into one folder, mounted here read-only at SHEET_FILES_DIR. Jess lists that
folder and reads a tab: the last SAVED version, with formula RESULTS (the values
the spreadsheet program stored), never the formulas. There is no write path, so
nothing can clash with a sheet the user has open.

The files are untrusted input: the LibreOffice container parses documents from
anywhere and can write any file into the folder. So:
  - top level of the folder only, regular files only, opened O_NOFOLLOW: a
    planted symlink can't point at this container's own files (/app/.env);
  - a file is found by matching the directory listing, never by building a path
    from what the model said;
  - each file is parsed in a child process (sheet_parser.py) with no
    environment, a memory and CPU limit and a timeout: a zip or XML bomb ends
    that process, not this one. One parse runs at a time.
Callers frame names and cells as untrusted data. Nothing here logs either.

Never raises: every entry point returns {"success": True, ...} or
{"success": False, "error": reason} and bumps
``bgw_sheet_files_total{action,result}`` exactly once.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import sys
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Tuple

from orchestrator.config import settings as _settings

logger = logging.getLogger(__name__)

EXTENSIONS = (".ods", ".xlsx", ".xlsm")
MAX_FILES = 100
MAX_FILE_BYTES = 10 * 1024 * 1024
_TIMEOUT_S = 20
_PARSER = str(Path(__file__).with_name("sheet_parser.py"))
# One OpenBLAS thread: openpyxl imports numpy, whose per-core buffers would
# eat the child's memory limit.
_PARSER_ENV = {"OPENBLAS_NUM_THREADS": "1"}

# The user (or the model) named something that isn't there: not a fault.
_MISSES = frozenset({"no_file", "unknown_file", "ambiguous_file", "unknown_tab", "busy", "disabled"})

_parsing = False


class _SheetError(Exception):
    def __init__(self, reason: str, **extra: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.extra = extra


def _count(action: str, result: str) -> None:
    from orchestrator.metrics import SHEET_FILES_TOTAL

    SHEET_FILES_TOTAL.labels(action=action, result=result).inc()


def _saved_at(st: os.stat_result) -> float:
    return min(max(st.st_mtime, 0.0), 4e9)  # a file's date can be any number


def _listing() -> List[Dict[str, Any]]:
    """Spreadsheets in the folder, newest first."""
    found = []
    try:
        with os.scandir(_settings.sheet_files_dir) as entries:
            for e in entries:
                if e.name.startswith(".") or not e.name.lower().endswith(EXTENSIONS):
                    continue
                # Control characters, line breaks, or bytes that aren't UTF-8.
                if any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in e.name):
                    continue
                try:
                    if not e.is_file(follow_symlinks=False):
                        continue
                    st = e.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                found.append({"name": e.name, "modified": _saved_at(st)})
    except OSError as exc:
        raise _SheetError("folder_unavailable") from exc
    found.sort(key=lambda f: f["modified"], reverse=True)
    return found


def _key(name: str) -> str:
    # NFC: a Mac can upload "é" as two characters.
    return unicodedata.normalize("NFC", name).strip().lower()


def _match(wanted: str, names: List[str]) -> str:
    """The one file the model means: exact name, then name without extension,
    then a unique part of a name. Case-insensitive."""
    key = _key(wanted)
    if not key:
        raise _SheetError("no_file", files=names)
    lowered = [(n, _key(n)) for n in names]
    for hits in (
        [n for n, low in lowered if low == key],
        [n for n, low in lowered if os.path.splitext(low)[0] == key],
        [n for n, low in lowered if key in low],
    ):
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise _SheetError("ambiguous_file", files=hits)
    raise _SheetError("unknown_file", files=names)


def _open(name: str) -> Tuple[bytes, float]:
    """The file's bytes and saved time. ``name`` comes from _listing()."""
    path = os.path.join(_settings.sheet_files_dir, name)
    try:
        # O_NONBLOCK: a FIFO swapped in after the listing must not hang the open.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise _SheetError("unreadable") from exc
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _SheetError("unreadable")
        data = f.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise _SheetError("too_large")
    return data, _saved_at(st)


async def _parse(data: bytes, ext: str, tab: str, start_row: int) -> Dict[str, Any]:
    global _parsing
    if _parsing:
        raise _SheetError("busy")
    _parsing = True
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-IB",
            _PARSER,
            ext,
            str(start_row),
            tab.replace("\0", "")[:300],
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=_PARSER_ENV,
            cwd="/",
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(data), timeout=_TIMEOUT_S)
        except TimeoutError as exc:
            raise _SheetError("timeout") from exc
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    finally:
        _parsing = False
    if proc.returncode != 0:  # killed by a limit, or crashed on it
        raise _SheetError("too_large")
    result = json.loads(out)
    if not result.pop("success"):
        raise _SheetError(result.pop("error"), **result)
    return result


async def _read(file: str, tab: str, start_row: int) -> Dict[str, Any]:
    def load() -> Tuple[str, bytes, float]:
        name = _match(file, [f["name"] for f in _listing()])
        return (name, *_open(name))

    name, data, modified = await asyncio.to_thread(load)
    ext = os.path.splitext(name)[1].lower()
    return {"file": name, "modified": modified, **await _parse(data, ext, tab, start_row)}


async def _list() -> Dict[str, Any]:
    files = await asyncio.to_thread(_listing)
    return {"files": files[:MAX_FILES], "more": len(files) > MAX_FILES}


async def _run(action: str, func: Any, *args: Any) -> Dict[str, Any]:
    try:
        if not _settings.sheet_files_enabled:
            raise _SheetError("disabled")
        result = await func(*args)
    except _SheetError as exc:
        reason, extra = exc.reason, exc.extra
        cause = type(exc.__cause__).__name__ if exc.__cause__ else reason
    except Exception as exc:  # noqa: BLE001 — never raises; metric fires once
        reason, extra, cause = "other", {}, type(exc).__name__
    else:
        _count(action, "ok")
        return {"success": True, **result}
    _count(action, reason)
    level = logging.INFO if reason in _MISSES else logging.WARNING
    logger.log(level, "[SHEETS] %s failed: %s (%s)", action, reason, cause)
    return {"success": False, "error": reason, **extra}


async def list_files() -> Dict[str, Any]:
    """{"success": True, "files": [{"name", "modified"}], "more": bool}, newest first."""
    return await _run("list", _list)


async def read_tab(file: str, tab: str = "", start_row: int = 1) -> Dict[str, Any]:
    """One page of a tab's non-empty rows from ``start_row``:
    {"success": True, "file", "modified", "tabs", "tab",
    "rows": [[row number, {column letter: text}]],
    "more": another page follows, "capped": the tab goes on past the last row we
    read, "wide": it has filled columns past the last one we read}."""
    return await _run("read", _read, file, tab, start_row)
