"""Small helpers shared across the test suite.

Plain functions only. Shared fixtures live in conftest.py (or a
``fixtures_<area>.py`` module that conftest imports), so a test file never has
to import another test file.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import logging
import sys
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any, Iterator

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def load_script(path: str | Path, name: str) -> ModuleType:
    """Import a stand-alone script (``scripts/…``, ``monitoring/…``) by file path.

    Works for files without a ``.py`` suffix (``scripts/jess-coder``). The
    module is registered in ``sys.modules`` under ``name`` BEFORE it runs:
    ``@dataclass`` with ``from __future__ import annotations`` looks its module
    up by name. Each call executes the file afresh, so pick a ``name`` unique
    to the test file.
    """
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


def metric_value(metric, sample: str = "", **labels: str) -> float:
    """Current value of a prometheus_client metric, summed over matching series.

    ``sample`` picks the sample by suffix: ``""`` is the metric's own value
    (a gauge, or a counter's ``_total``), ``"_count"`` / ``"_sum"`` read a
    histogram or summary (which have no own value: ``sample`` is required).
    ``labels`` filter series by subset match and the matching series are
    summed: ``metric_value(COUNTER)`` is the total over every label set, and a
    label you leave out is not checked, so name every label when the test is
    about which series moved. Reads through ``metric.collect()``, never the
    global registry. A series that was never created reads as 0.0.
    """
    total = 0.0
    for family in metric.collect():
        if not sample and family.type in ("histogram", "summary"):
            raise ValueError(f"{family.name} is a {family.type}: pass sample='_count', '_sum' or '_bucket'")
        wanted = {family.name + sample} if sample else {family.name, family.name + "_total"}
        for s in family.samples:
            if s.name in wanted and all(s.labels.get(k) == str(v) for k, v in labels.items()):
                total += s.value
    return total


class JsonLoadsSpy:
    """What ``json.loads`` was handed while ``spy_json_loads`` was installed."""

    def __init__(self) -> None:
        self.inputs: list[str | bytes | bytearray] = []

    def saw(self, needle: str | bytes) -> bool:
        """True when an input contains ``needle``. A str needle also matches
        bytes inputs as UTF-8, so a test notices code that parses the raw
        body (``json.loads(bytes)``) instead of the checked text."""
        raw = needle.encode() if isinstance(needle, str) else needle
        for s in self.inputs:
            if isinstance(s, str):
                if isinstance(needle, str) and needle in s:
                    return True
            elif raw in bytes(s):
                return True
        return False


def spy_json_loads(monkeypatch: pytest.MonkeyPatch) -> JsonLoadsSpy:
    """Record every ``json.loads`` input for one test; the real parser still runs.

    Proves a too-deep document is refused BEFORE the parser sees it
    (orchestrator/json_depth.py). A test that only checks the refusal would
    still pass if the code caught RecursionError after a deep parse, and on
    Python 3.11 that outcome hangs on garbage-collector timing.
    """
    spy = JsonLoadsSpy()
    real = json.loads

    def loads(s: str | bytes | bytearray, *args: Any, **kwargs: Any) -> Any:
        spy.inputs.append(s)
        return real(s, *args, **kwargs)

    monkeypatch.setattr(json, "loads", loads)
    return spy


class LogCapture(logging.Handler):
    """Records from one module logger; see ``capture_logs``."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []
        self.setFormatter(logging.Formatter("%(levelname)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    @property
    def text(self) -> str:
        """Every line as a handler would write it, tracebacks included."""
        return "\n".join(self.format(r) for r in self.records)

    def assert_no_traceback(self) -> None:
        assert all(r.exc_info is None and r.exc_text is None for r in self.records)


@contextmanager
def capture_logs(logger_name: str) -> Iterator[LogCapture]:
    """Capture one module logger at DEBUG with a handler on that logger itself.

    Use it instead of caplog for "X is never logged" checks: importing
    ``orchestrator.orchestrator`` (``fixtures_loop.run_loop`` patches it)
    reconfigures root logging and drops caplog's handler mid-test, so a
    negative check through caplog can pass vacuously. Pair every negative
    assertion with a positive one (the line you expect was captured).
    """
    log = logging.getLogger(logger_name)
    handler, old_level = LogCapture(), log.level
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        log.removeHandler(handler)
        log.setLevel(old_level)
