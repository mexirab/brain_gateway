"""
Turns one spreadsheet file into rows: the child process behind sheet_files.py.

Runs as ``python -I sheet_parser.py <ext> <start_row> <tab>`` with the file on
stdin; prints one JSON object. The file is untrusted, so the parent starts this with an empty environment and a
timeout, and the limits below cap memory and CPU: a zip or XML bomb kills this
process, not the orchestrator. Imports nothing from the orchestrator and prints
nothing but the result (its stderr is discarded: openpyxl warnings quote cells).
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import io
import json
import resource
import sys
import zipfile
from collections.abc import Iterator
from typing import Any
from xml.etree import ElementTree

MEMORY_LIMIT = 768 * 1024 * 1024
CPU_LIMIT_S = 8
MAX_UNPACKED_BYTES = 60 * 1024 * 1024
MAX_ROWS = 5000  # last row number shown
MAX_COLS = 60
MAX_CELL = 300
MAX_TABS = 200
PAGE_ROWS = 200

_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # how a password-protected .xlsx is wrapped
_OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
_TABLE = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"

# (row number, {column letter: text}, whether cells past MAX_COLS were dropped)
Row = tuple[int, dict[str, str], bool]


class SheetError(Exception):
    def __init__(self, reason: str, **extra: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.extra = extra


def column_letter(index: int) -> str:
    """0 → A, 25 → Z, 26 → AA."""
    out = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        out = chr(65 + rem) + out
    return out


def _pick_tab(wanted: str, tabs: list[str]) -> int:
    if not tabs:
        raise SheetError("bad_file")
    key = wanted.strip().lower()
    if not key:
        return 0
    for i, t in enumerate(tabs):
        if t.strip().lower() == key:
            return i
    raise SheetError("unknown_tab", tabs=[t[:MAX_CELL] for t in tabs[:50]])


# -- .ods ---------------------------------------------------------------------


def _repeat(el: ElementTree.Element, attr: str) -> int:
    try:
        return max(1, int(el.get(_TABLE + attr) or 1))
    except ValueError:
        return 1


def _ods_cell(cell: ElementTree.Element) -> str:
    if cell.get(_OFFICE + "value-type") == "date":
        text = (cell.get(_OFFICE + "date-value") or "").replace("T", " ")
    else:
        # Direct children only: a comment on the cell holds paragraphs of its own.
        text = " ".join("".join(p.itertext()) for p in cell.findall(_TEXT + "p"))
        text = text or cell.get(_OFFICE + "value") or ""
    return text[:MAX_CELL]


def _ods_row(row: ElementTree.Element) -> tuple[dict[str, str], bool]:
    cells: dict[str, str] = {}
    col = 0
    for cell in row:
        if cell.tag not in (_TABLE + "table-cell", _TABLE + "covered-table-cell"):
            continue
        times = _repeat(cell, "number-columns-repeated")
        text = _ods_cell(cell)
        if text:
            for c in range(col, min(col + times, MAX_COLS)):
                cells[column_letter(c)] = text
            if col + times > MAX_COLS:
                return cells, True
        col += times
    return cells, False


def _ods_events(content: bytes) -> Iterator[tuple[str, int, ElementTree.Element]]:
    """("row" | "table", index of the table, element) as each one ends. Only
    tables directly in the spreadsheet count: cells can hold tables too."""
    path: list[str] = []
    index = -1
    for event, el in ElementTree.iterparse(io.BytesIO(content), events=("start", "end")):
        if event == "start":
            if el.tag == _TABLE + "table" and path and path[-1] == _OFFICE + "spreadsheet":
                index += 1
            path.append(el.tag)
            continue
        path.pop()
        if _TABLE + "table-cell" in path or _TABLE + "covered-table-cell" in path:
            continue
        if el.tag == _TABLE + "table-row":
            yield "row", index, el
            el.clear()
        elif el.tag == _TABLE + "table" and path and path[-1] == _OFFICE + "spreadsheet":
            yield "table", index, el
            el.clear()


def _read_ods(data: bytes, tab: str) -> tuple[list[str], int, Iterator[Row]]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        manifest = z.read("META-INF/manifest.xml")
        if b"encryption-data" in manifest or "encrypted-package" in z.namelist():
            raise SheetError("encrypted")
        content = z.read("content.xml")
    found = []
    for kind, index, el in _ods_events(content):
        # A table with a source is LibreOffice's cached copy of another file's sheet.
        if kind == "table" and el.find(_TABLE + "table-source") is None and len(found) < MAX_TABS:
            found.append((index, el.get(_TABLE + "name") or ""))
    tabs = [name for _, name in found]
    chosen = _pick_tab(tab, tabs)
    target = found[chosen][0]

    def rows() -> Iterator[Row]:
        number = 1
        for kind, index, el in _ods_events(content):
            if index < target:
                continue
            if kind == "table":
                return
            times = _repeat(el, "number-rows-repeated")
            cells, wide = _ods_row(el)
            if cells or wide:
                # One past the limit is enough to say the tab goes on.
                for n in range(number, max(number + 1, min(number + times, MAX_ROWS + 2))):
                    yield n, cells, wide
            number += times

    return tabs, chosen, rows()


# -- .xlsx --------------------------------------------------------------------


def _xlsx_cell(cell: Any) -> str:
    value = cell.value
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, _dt.datetime):
        return value.date().isoformat() if value.time() == _dt.time() else value.isoformat(" ", "minutes")
    if isinstance(value, (int, float)):
        if "%" in (cell.number_format or ""):
            return f"{value * 100:.10g}%"
        return str(value) if isinstance(value, int) else f"{value:.15g}"
    return str(value)[:MAX_CELL]


def _read_xlsx(data: bytes, tab: str) -> tuple[list[str], int, Iterator[Row]]:
    import openpyxl

    book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
    sheets = book.worksheets[:MAX_TABS]
    tabs = [ws.title for ws in sheets]
    chosen = _pick_tab(tab, tabs)
    sheet = sheets[chosen]
    sheet.reset_dimensions()  # the size a file claims can be wrong

    def rows() -> Iterator[Row]:
        for n, row in enumerate(sheet.iter_rows(), 1):
            cells = {column_letter(c): text for c, cell in enumerate(row[:MAX_COLS]) if (text := _xlsx_cell(cell))}
            wide = any(cell.value is not None for cell in row[MAX_COLS:])
            if cells or wide:
                yield n, cells, wide

    return tabs, chosen, rows()


# -- entry point ----------------------------------------------------------------


def parse(data: bytes, ext: str, tab: str, start_row: int) -> dict[str, Any]:
    if data.startswith(_OLE_MAGIC):
        raise SheetError("encrypted")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        # zipfile never yields more than the declared size, so the sum is a real cap.
        if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED_BYTES:
            raise SheetError("too_large")
        if any(i.flag_bits & 0x1 for i in z.infolist()):
            raise SheetError("encrypted")
    tabs, chosen, source = (_read_ods if ext == ".ods" else _read_xlsx)(data, tab)
    rows: list[tuple[int, dict[str, str]]] = []
    more = capped = wide = False
    for number, cells, row_wide in source:
        if number > MAX_ROWS:
            capped = True
            break
        if number < start_row:
            continue
        if len(rows) >= PAGE_ROWS:
            more = True
            break
        rows.append((number, cells))
        wide = wide or row_wide
    return {
        "tabs": [t[:MAX_CELL] for t in tabs[:50]],
        "tab": tabs[chosen][:MAX_CELL],
        "rows": rows,
        "more": more,
        "capped": capped,
        "wide": wide,
    }


def main() -> None:
    # macOS refuses RLIMIT_AS; the live box is Linux.
    for what, limit in ((resource.RLIMIT_AS, MEMORY_LIMIT), (resource.RLIMIT_CPU, CPU_LIMIT_S)):
        with contextlib.suppress(ValueError, OSError):
            resource.setrlimit(what, (limit, limit))
    ext, start_row, tab = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    try:
        out = {"success": True, **parse(sys.stdin.buffer.read(), ext, tab, start_row)}
    except SheetError as exc:
        out = {"success": False, "error": exc.reason, **exc.extra}
    except MemoryError:
        out = {"success": False, "error": "too_large"}
    except Exception:  # noqa: BLE001 — any parser error = a file we can't read
        out = {"success": False, "error": "bad_file"}
    sys.stdout.write(json.dumps(out))


if __name__ == "__main__":
    main()
