"""
Tests for the read-only `sheet_files` tool (LibreOffice spreadsheet files).

  - sheet_files.py: listing, name matching, .ods / .xlsx reading, caps, and the
    rule that a planted symlink never reaches a file outside the folder
  - tool_handlers._reg_sheet_files: framing, paging, failure text
  - schema / prompt / intent gating, and the compose + backup files
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from orchestrator import (
    shared,
    sheet_files,
    sheet_parser,
    tool_definitions,
    tool_handlers,  # noqa: F401 — registers the handler
    tool_intent,
)
from orchestrator.metrics import SHEET_FILES_TOTAL
from orchestrator.tool_registry import execute_tool

REPO = Path(__file__).resolve().parents[2]
LO = REPO / "libreoffice"

NS = (
    'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
    'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
    'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"'
)


def num(v, extra=""):
    return f'<table:table-cell {extra} office:value-type="float" office:value="{v}"><text:p>{v}</text:p></table:table-cell>'


def txt(v, extra=""):
    return f'<table:table-cell {extra} office:value-type="string"><text:p>{v}</text:p></table:table-cell>'


def row(*cells, extra=""):
    return f"<table:table-row {extra}>{''.join(cells)}</table:table-row>"


def tab(name, *rows):
    return f'<table:table table:name="{name}">{"".join(rows)}</table:table>'


def write_ods(path: Path, *tabs: str, manifest: str = "<m/>") -> Path:
    body = f"<office:document-content {NS}><office:body><office:spreadsheet>{''.join(tabs)}</office:spreadsheet></office:body></office:document-content>"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("content.xml", body)
        z.writestr("META-INF/manifest.xml", manifest)
    return path


# What LibreOffice 25.8 writes for 1..7 in A3:A9 and =SUM(A3:A9) in A10.
SUMS = tab(
    "Sheet1",
    row("<table:table-cell/>", extra='table:number-rows-repeated="2"'),
    *[row(num(n)) for n in range(1, 8)],
    row(num(28, 'table:formula="of:=SUM([.A3:.A9])"')),
    row('<table:table-cell table:number-columns-repeated="16384"/>', extra='table:number-rows-repeated="1048566"'),
)


@pytest.fixture
def folder(tmp_path, monkeypatch):
    d = tmp_path / "sheets"
    d.mkdir()
    monkeypatch.setattr(sheet_files._settings, "sheet_files_enabled", True)
    monkeypatch.setattr(sheet_files._settings, "sheet_files_dir", str(d))
    return d


def count(action, result):
    return SHEET_FILES_TOTAL.labels(action=action, result=result)._value.get()


async def error(*args):
    result = await sheet_files.read_tab(*args)
    assert result["success"] is False
    return result["error"]


# -- reading -----------------------------------------------------------------


async def test_ods_gives_formula_result_at_the_right_cell(folder):
    write_ods(folder / "Sums.ods", SUMS)
    before = count("read", "ok")
    r = await sheet_files.read_tab("Sums.ods")
    assert r["rows"][0] == [3, {"A": "1"}]
    assert r["rows"][-1] == [10, {"A": "28"}]
    assert not r["more"] and not r["capped"]
    assert count("read", "ok") == before + 1


async def test_ods_columns_dates_comments_and_repeats(folder):
    date = '<table:table-cell office:value-type="date" office:date-value="2026-12-22"><text:p>12/22/26</text:p></table:table-cell>'
    noted = '<table:table-cell office:value-type="string"><office:annotation><text:p>note</text:p></office:annotation><text:p>rent</text:p></table:table-cell>'
    write_ods(
        folder / "a.ods",
        tab(
            "T",
            row(
                date,
                '<table:table-cell table:number-columns-repeated="25"/>',
                noted,
                txt("x", 'table:number-columns-repeated="2"'),
            ),
        ),
    )
    r = await sheet_files.read_tab("a")
    assert r["rows"] == [[1, {"A": "2026-12-22", "AA": "rent", "AB": "x", "AC": "x"}]]


async def test_tab_choice(folder):
    write_ods(folder / "a.ods", tab("One", row(num(1))), tab("Two", row(num(2))))
    assert (await sheet_files.read_tab("a"))["tab"] == "One"
    second = await sheet_files.read_tab("a", "two")
    assert second["rows"] == [[1, {"A": "2"}]] and second["tabs"] == ["One", "Two"]
    missing = await sheet_files.read_tab("a", "three")
    assert missing["error"] == "unknown_tab" and missing["tabs"] == ["One", "Two"]


async def test_xlsx(folder):
    import datetime as dt

    import openpyxl

    book = openpyxl.Workbook()
    book.active.append(["Item", "Cost", "When", True])
    book.active.append([None, 0.1 + 0.2, dt.datetime(2026, 12, 22), None])
    book.create_sheet("Other")["B4"] = "hi"
    book.save(folder / "Costs.xlsx")
    r = await sheet_files.read_tab("costs")
    assert r["rows"] == [
        [1, {"A": "Item", "B": "Cost", "C": "When", "D": "TRUE"}],
        [2, {"B": "0.3", "C": "2026-12-22"}],
    ]
    assert (await sheet_files.read_tab("costs", "Other"))["rows"] == [[4, {"B": "hi"}]]


async def test_paging_and_row_cap(folder):
    write_ods(folder / "a.ods", tab("T", row(num(5), extra='table:number-rows-repeated="1000000"')))
    first = await sheet_files.read_tab("a")
    assert len(first["rows"]) == sheet_parser.PAGE_ROWS and first["more"]
    last = await sheet_files.read_tab("a", "", sheet_parser.MAX_ROWS)
    assert last["rows"] == [[sheet_parser.MAX_ROWS, {"A": "5"}]] and last["capped"] and not last["more"]


async def test_wide_repeat_is_capped(folder):
    write_ods(folder / "a.ods", tab("T", row(txt("x", 'table:number-columns-repeated="999999999"'))))
    assert len((await sheet_files.read_tab("a"))["rows"][0][1]) == sheet_parser.MAX_COLS


@pytest.mark.parametrize("index,letter", [(0, "A"), (25, "Z"), (26, "AA"), (59, "BH"), (701, "ZZ"), (702, "AAA")])
def test_column_letter(index, letter):
    assert sheet_parser.column_letter(index) == letter


# -- names -------------------------------------------------------------------


async def test_listing_newest_first_spreadsheets_only(folder):
    for i, name in enumerate(["old.ods", "new.xlsx", ".~lock.old.ods#", ".hidden.ods", "notes.txt"]):
        (folder / name).write_bytes(b"x")
        os.utime(folder / name, (i, i))
    (folder / "dir.ods").mkdir()
    r = await sheet_files.list_files()
    assert [f["name"] for f in r["files"]] == ["new.xlsx", "old.ods"]


async def test_name_matching(folder):
    for n in ("Trip.ods", "Trip costs.ods", "Garden.ods"):
        write_ods(folder / n, SUMS)
    assert (await sheet_files.read_tab("trip"))["file"] == "Trip.ods"
    assert (await sheet_files.read_tab("GARD"))["file"] == "Garden.ods"
    assert sorted((await sheet_files.read_tab("tri"))["files"]) == ["Trip costs.ods", "Trip.ods"]
    assert await error("nope") == "unknown_file"
    assert await error("  ") == "no_file"


# -- hostile files -----------------------------------------------------------


@pytest.mark.parametrize("name", ["../secret.ods", "/etc/passwd", "..", "sub/x.ods"])
async def test_paths_are_only_ever_names(folder, name):
    write_ods(folder.parent / "secret.ods", SUMS)
    assert await error(name) == "unknown_file"


async def test_symlink_is_neither_listed_nor_opened(folder):
    secret = write_ods(folder.parent / "secret.ods", SUMS)
    (folder / "link.ods").symlink_to(secret)
    assert (await sheet_files.list_files())["files"] == []
    assert await error("link.ods") == "unknown_file"
    # Swapped in after the listing: O_NOFOLLOW still refuses.
    with pytest.raises(sheet_files._SheetError) as e:
        sheet_files._open("link.ods")
    assert e.value.reason == "unreadable"


def test_fifo_does_not_hang(folder):
    os.mkfifo(folder / "p.ods")
    with pytest.raises(sheet_files._SheetError):
        sheet_files._open("p.ods")


async def test_bad_files_are_reported_not_raised(folder, monkeypatch):
    (folder / "junk.ods").write_bytes(b"not a zip")
    (folder / "junk2.xlsx").write_bytes(b"not a zip")
    write_ods(folder / "empty.ods")
    assert await error("junk.ods") == "bad_file"
    assert await error("junk2.xlsx") == "bad_file"
    assert await error("empty") == "bad_file"
    monkeypatch.setattr(sheet_files, "MAX_FILE_BYTES", 5)
    assert await error("empty") == "too_large"


async def test_password_protected_files(folder):
    write_ods(folder / "old.ods", SUMS, manifest="<encryption-data/>")
    with zipfile.ZipFile(folder / "new.ods", "w") as z:  # LibreOffice's whole-file encryption
        z.writestr("encrypted-package", "x")
        z.writestr("META-INF/manifest.xml", "<m/>")
    (folder / "excel.xlsx").write_bytes(bytes.fromhex("d0cf11e0a1b11ae1") + b"x" * 100)
    for name in ("old", "new", "excel"):
        assert await error(name) == "encrypted"


async def test_data_past_the_limits_is_flagged_not_hidden(folder):
    gap = '<table:table-cell table:number-columns-repeated="70"/>'
    write_ods(folder / "wide.ods", tab("T", row(gap, num(9))))
    wide = await sheet_files.read_tab("wide")
    assert wide["rows"] == [[1, {}]] and wide["wide"]
    assert "columns A to BH" in await execute_tool("sheet_files", {"action": "read", "file": "wide"})
    blank = row("<table:table-cell/>", extra='table:number-rows-repeated="6000"')
    write_ods(folder / "long.ods", tab("T", row(num(1)), blank, row(num(2))))
    long = await sheet_files.read_tab("long")
    assert long["rows"] == [[1, {"A": "1"}]] and long["capped"]
    write_ods(folder / "fine.ods", tab("T", row(num(1)), blank))
    fine = await sheet_files.read_tab("fine")
    assert not fine["capped"] and not fine["wide"]


async def test_xlsx_percent_and_bad_date(folder, capfd):
    import openpyxl

    book = openpyxl.Workbook()
    book.active["A1"], book.active["A2"] = 0.153, 99999999
    book.active["A1"].number_format, book.active["A2"].number_format = "0.0%", "yyyy-mm-dd"
    book.save(folder / "p.xlsx")
    r = await sheet_files.read_tab("p")
    assert r["rows"][0] == [1, {"A": "15.3%"}]
    assert "99999999" not in "".join(capfd.readouterr())  # openpyxl's warning quotes the cell


async def test_xlsx_long_integer_keeps_its_digits(folder):
    import openpyxl

    book = openpyxl.Workbook()
    book.active["A1"] = 1234567890123456
    book.save(folder / "p.xlsx")
    assert (await sheet_files.read_tab("p"))["rows"] == [[1, {"A": "1234567890123456"}]]


@pytest.mark.parametrize("cell", ["table-cell", "covered-table-cell"])
async def test_table_inside_a_cell_adds_no_rows(folder, cell):
    inner = f'<table:{cell}><table:table table:name="in">{row(num(7))}</table:table></table:{cell}>'
    write_ods(folder / "a.ods", tab("T", row(num(1), inner), row(num(2))))
    r = await sheet_files.read_tab("a")
    assert r["tabs"] == ["T"]
    assert [(n, c["A"]) for n, c in r["rows"]] == [(1, "1"), (2, "2")]


async def test_cached_external_sheets_are_not_tabs(folder):
    ext = '<table:table table:name="other"><table:table-source/>' + row(num(1)) + "</table:table>"
    write_ods(folder / "a.ods", ext, tab("Mine", row(num(2))))
    r = await sheet_files.read_tab("a")
    assert r["tabs"] == ["Mine"] and r["rows"] == [[1, {"A": "2"}]]


async def test_name_with_non_breaking_space_is_found(folder):
    write_ods(folder / "trip\u00a0costs.ods", SUMS)
    assert (await sheet_files.read_tab("trip\u00a0costs"))["success"]


async def test_names_that_cannot_be_sent_are_skipped(folder, monkeypatch):
    class Entry:
        name = "bad\udcff.ods"

    class Scan(list):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(sheet_files.os, "scandir", lambda _: Scan([Entry()]))
    assert (await sheet_files.list_files())["files"] == []


def bomb_ods(path, prolog="", body=""):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("content.xml", prolog + body)
        z.writestr("META-INF/manifest.xml", "<m/>")


async def test_huge_cell_is_cut(folder):
    write_ods(folder / "a.ods", tab("T", row(txt("a " * 5_000_000, 'table:number-columns-repeated="60"'))))
    r = await sheet_files.read_tab("a")
    assert len(r["rows"][0][1]["BH"]) == sheet_parser.MAX_CELL


async def test_unpacked_size_is_capped(folder):
    bomb_ods(folder / "a.ods", body="<a>" + " " * (sheet_parser.MAX_UNPACKED_BYTES + 1) + "</a>")
    assert await error("a") == "too_large"


@pytest.mark.skipif(sys.platform != "linux", reason="macOS has no RLIMIT_AS")
@pytest.mark.parametrize("kind", ["entities", "nesting", "styles"])
async def test_memory_bombs_only_kill_the_child(folder, kind):
    """Each of these took 1.3-3.3 GB when parsed in-process."""
    if kind == "entities":
        ents = '<!ENTITY a "xxxxxxxxxx">' + "".join(
            f'<!ENTITY {chr(98 + i)} "{("&" + chr(97 + i) + ";") * 10}">' for i in range(7)
        )
        bomb_ods(folder / "b.ods", f"<!DOCTYPE d [{ents}]><!--{'x' * 20_000_000}-->", "<d>" + "&h;" * 15 + "</d>")
    elif kind == "nesting":
        bomb_ods(folder / "b.ods", body="<a>" * 7_000_000 + "</a>" * 7_000_000)
    else:
        import openpyxl

        openpyxl.Workbook().save(folder / "ok.xlsx")
        with (
            zipfile.ZipFile(folder / "ok.xlsx") as src,
            zipfile.ZipFile(folder / "b.xlsx", "w", zipfile.ZIP_DEFLATED) as z,
        ):
            for i in src.namelist():
                data = src.read(i)
                if i == "xl/styles.xml":
                    data = data.replace(b"</cellXfs>", b"<xf/>" * 5_000_000 + b"</cellXfs>")
                z.writestr(i, data)
        (folder / "ok.xlsx").unlink()
    assert await error("b") in {"too_large", "bad_file", "timeout"}
    # Measured from a slim process: a child forked from pytest counts pytest's memory.
    measure = (
        "import resource,subprocess,sys; "
        "subprocess.run([sys.executable,'-I',*sys.argv[1:]],stdin=sys.stdin,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
        "print(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)"
    )
    (bomb,) = folder.glob("b.*")
    with bomb.open("rb") as f:
        out = subprocess.run(
            [sys.executable, "-c", measure, sheet_files._PARSER, bomb.suffix, "1", ""],
            stdin=f,
            capture_output=True,
            text=True,
            env=sheet_files._PARSER_ENV,
        )
    peak_mb = int(out.stdout) / 1024
    assert peak_mb <= sheet_parser.MEMORY_LIMIT / 1024**2
    write_ods(folder / "a.ods", SUMS)
    assert (await sheet_files.read_tab("a.ods"))["success"]


async def test_stuck_parse_is_killed_and_one_runs_at_a_time(folder, monkeypatch, tmp_path):
    import asyncio

    write_ods(folder / "a.ods", SUMS)
    pid = tmp_path / "pid"
    slow = tmp_path / "slow.py"
    slow.write_text(f"import os,time; open({str(pid)!r},'w').write(str(os.getpid())); time.sleep(60)")
    with monkeypatch.context() as m:
        m.setattr(sheet_files, "_PARSER", str(slow))
        m.setattr(sheet_files, "_TIMEOUT_S", 2)
        first = asyncio.create_task(sheet_files.read_tab("a"))
        await asyncio.sleep(0.3)
        assert await error("a") == "busy"
        assert (await first)["error"] == "timeout"
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid.read_text()), 0)
    assert (await sheet_files.read_tab("a"))["success"]


async def test_parser_gets_no_environment(folder, monkeypatch, tmp_path):
    monkeypatch.setenv("API_TOKEN", "sekrit")
    spy = tmp_path / "spy.py"
    spy.write_text("import json,os; print(json.dumps({'success': True, 'env': sorted(os.environ)}))")
    monkeypatch.setattr(sheet_files, "_PARSER", str(spy))
    write_ods(folder / "a.ods", SUMS)
    assert "API_TOKEN" not in (await sheet_files.read_tab("a"))["env"]


async def test_missing_folder_and_disabled(folder, monkeypatch):
    monkeypatch.setattr(sheet_files._settings, "sheet_files_dir", str(folder / "gone"))
    assert (await sheet_files.list_files())["error"] == "folder_unavailable"
    monkeypatch.setattr(sheet_files._settings, "sheet_files_enabled", False)
    assert await error("a") == "disabled"


# -- the tool ----------------------------------------------------------------


async def test_tool_read_is_framed(folder):
    write_ods(folder / "Sums.ods", SUMS)
    out = await execute_tool("sheet_files", {"action": "read", "file": "sums"})
    tag = re.search(r"BEGIN SPREADSHEET FILE DATA (\w{8})", out).group(1)
    assert "10 | A: 28" in out and out.splitlines()[-1] == f"END SPREADSHEET FILE DATA {tag}"


async def test_tool_pages_without_skipping_rows(folder):
    write_ods(folder / "a.ods", tab("T", *[row(txt(f"r{n} " + "y" * 150)) for n in range(1, 101)]))
    seen, start = [], 1
    for _ in range(10):
        out = await execute_tool("sheet_files", {"action": "read", "file": "a", "start_row": start})
        assert len(out) < 8000
        seen += [int(n) for n in re.findall(r"^(\d+) \| A: r", out, re.M)]
        more = re.search(r"start_row=(\d+)", out)
        if not more:
            break
        start = int(more.group(1))
    assert seen == list(range(1, 101))


async def test_tool_list_and_failures(folder):
    assert await execute_tool("sheet_files", {"action": "list"}) == "The spreadsheets folder is empty."
    write_ods(folder / "Sums.ods", SUMS)
    assert "- Sums.ods (saved 2" in await execute_tool("sheet_files", {"action": "list"})
    out = await execute_tool("sheet_files", {"action": "read", "file": "nope"})
    assert "no spreadsheet file called that" in out and out.startswith("BEGIN SPREADSHEET FILE DATA")
    assert "can't be changed" in await execute_tool("sheet_files", {"action": "write"})


def test_every_failure_reason_has_text():
    src = Path(sheet_files.__file__).read_text() + Path(sheet_parser.__file__).read_text()
    reasons = set(re.findall(r'SheetError\("(\w+)"', src))
    assert reasons == set(tool_handlers._SHEET_FILES_FAILURES)


async def test_no_names_or_cells_in_logs(folder, caplog):
    caplog.set_level("DEBUG")
    write_ods(folder / "Zebra.ods", tab("Quokka", row(txt("wombat"))))
    await sheet_files.read_tab("zebra")
    await sheet_files.read_tab("zebra", "platypus")
    await sheet_files.read_tab("numbat")
    assert not re.search("zebra|quokka|wombat|platypus|numbat", caplog.text, re.I)


# -- wiring ------------------------------------------------------------------


@pytest.mark.parametrize("on", [True, False])
def test_schema_and_prompt_follow_the_flag(monkeypatch, on):
    from orchestrator import prompt_builder

    monkeypatch.setattr(shared, "SHEET_FILES_ENABLED", on)
    names = {t["function"]["name"] for t in tool_definitions.get_all_tools()}
    assert ("sheet_files" in names) is on
    assert ("→ sheet_files" in prompt_builder.get_unified_system_prompt()) is on


def test_classified_as_a_read():
    assert "sheet_files" in tool_intent.UNGATED_TOOLS


def test_off_by_default():
    from orchestrator.config import Settings

    assert Settings.model_fields["sheet_files_enabled"].default is False


@pytest.mark.skipif(not LO.is_dir(), reason="libreoffice/ not mounted")
class TestDeployment:
    def test_only_the_gate_is_reachable(self):
        import yaml

        doc = yaml.safe_load((LO / "docker-compose.yml").read_text())
        app, gate = doc["services"]["libreoffice"], doc["services"]["sheets-gate"]
        assert "ports" not in app and app["networks"] == ["sheets-internal"]
        assert doc["networks"]["sheets-internal"]["internal"] is True
        assert gate["ports"] == ["127.0.0.1:8486:8080"]
        for svc in (app, gate):
            assert svc["cap_drop"] == ["ALL"] and "no-new-privileges:true" in svc["security_opt"]
            assert "@sha256:" in svc["image"]
        env = app["environment"]
        assert env["HARDEN_DESKTOP"] == "true" and env["SELKIES_ENABLE_SHARING"] == "false"
        assert env["SELKIES_COMMAND_ENABLED"] == "false"

    def test_orchestrator_mount_is_read_only(self):
        assert re.search(
            r"SHEET_FILES_HOST_PATH.*:/app/sheet_files:ro$", (REPO / "docker-compose.yml").read_text(), re.M
        )

    def test_gate_keeps_other_apps_cookies_out(self):
        caddy = (LO / "Caddyfile").read_text()
        for line in (
            "header_up -Cookie",
            "header_down -Set-Cookie",
            "header_up -Authorization",
            "frame-ancestors 'none'",
        ):
            assert line in caddy

    def test_seeded_version_matches_the_image(self):
        image = re.search(r"# LibreOffice (\d+\.\d+)\.", (LO / "docker-compose.yml").read_text()).group(1)
        assert f'ooSetupLastVersion" oor:op="fuse"><value>{image}<' in (LO / "autostart").read_text()

    def _backup(self, tmp_path, data):
        env = {
            **os.environ,
            "JESS_SHEETS_DATA": str(data),
            "JESS_SHEETS_BACKUP_DIR": str(tmp_path / "out"),
            "JESS_SHEETS_BACKUP_REMOTE": "",
            "JESS_SHEETS_BACKUP_METRICS_PATH": str(tmp_path / "m" / "x.prom"),
        }
        return subprocess.run(["bash", str(LO / "backup_sheets.sh")], env=env, capture_output=True, text=True)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
    def test_backup_fails_when_it_cannot_read_everything(self, tmp_path):
        data = tmp_path / "data"
        (data / "Secretname").mkdir(parents=True)
        (data / "Secretname").chmod(0)
        run = self._backup(tmp_path, data)
        (data / "Secretname").chmod(0o700)
        assert run.returncode == 2 and not (tmp_path / "m").exists()
        assert "Secretname" not in run.stdout + run.stderr

    def test_backup_error_names_no_file(self, tmp_path):
        data = tmp_path / "data"
        data.mkdir()
        fd = os.open(data, os.O_RDONLY)
        for _ in range(30):  # longer than a path may be once copied
            os.mkdir("Secretname" * 20, dir_fd=fd)
            fd, old = os.open("Secretname" * 20, os.O_RDONLY, dir_fd=fd), fd
            os.close(old)
        os.close(fd)
        run = self._backup(tmp_path, data)
        subprocess.run(["rm", "-rf", str(data)], check=True)
        assert run.returncode == 2
        assert "Secretname" not in run.stdout + run.stderr

    def test_emptied_folder_does_not_count_as_a_backup(self, tmp_path):
        data = tmp_path / "data"
        data.mkdir()
        assert self._backup(tmp_path, data).returncode == 0  # first run, nothing saved yet
        assert self._backup(tmp_path, data).returncode == 2

    def test_backup_copies_files_and_skips_symlinks(self, tmp_path):
        data = tmp_path / "data"
        (data / "sub").mkdir(parents=True)
        (data / "a b.ods").write_text("A")
        (data / "sub" / "c.ods").write_text("C")
        (data / ".~lock.a b.ods#").write_text("lock")
        (tmp_path / "secret").write_text("S")
        (data / "evil.ods").symlink_to(tmp_path / "secret")
        (data / "evildir").symlink_to(tmp_path)
        run = self._backup(tmp_path, data)
        assert run.returncode == 0, run.stdout + run.stderr
        (archive,) = (tmp_path / "out").glob("sheets-*.tar.gz")
        listed = subprocess.run(["tar", "tzf", str(archive)], capture_output=True, text=True).stdout.split("\n")
        assert sorted(f for f in listed if f and not f.endswith("/")) == ["sheets/a b.ods", "sheets/sub/c.ods"]
        assert "jess_sheets_backup_files 2" in (tmp_path / "m" / "x.prom").read_text()
        assert "a b" not in run.stdout
