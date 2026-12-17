"""
Shared test fixtures for Brain Gateway test suite.
"""

import os
import sys
import tempfile
from collections.abc import Iterable

# ---------------------------------------------------------------------------
# Environment setup — MUST run before any orchestrator module import
# ---------------------------------------------------------------------------
# shared.py creates a chromadb.PersistentClient at module load time using
# settings.chroma_persist (default /app/data/chroma). That path doesn't exist
# on CI runners or in typical dev environments, so we redirect it to a fresh
# temp dir. setdefault respects any value already in the environment (e.g. if
# you're running tests against a real Chroma instance intentionally).
_test_data_dir = tempfile.mkdtemp(prefix="bgw_test_")
os.environ.setdefault("CHROMA_PERSIST", os.path.join(_test_data_dir, "chroma"))
# SQLite DBs that would otherwise default to /app/data/* paths that don't
# exist on CI runners / fresh dev boxes. state_store, selfcare_manager,
# progress_tracker, and finance_manager all read these env vars directly.
os.environ.setdefault("STATE_DB_PATH", os.path.join(_test_data_dir, "brain_state.db"))
os.environ.setdefault("PROGRESS_DB_PATH", os.path.join(_test_data_dir, "progress.db"))
os.environ.setdefault("FINANCE_DB_PATH", os.path.join(_test_data_dir, "finance.db"))
# Required secrets that would otherwise cause Settings() to fail validation
# on import of config.py. Tests never hit real external services.
os.environ.setdefault("HA_TOKEN", "test-ha-token")
os.environ.setdefault("API_TOKEN", "test-api-token")
os.environ.setdefault("PIHOLE_PASSWORD", "test-pihole-password")

# Make the repo root importable so `import orchestrator.xxx` resolves when
# pytest is invoked from inside orchestrator/ (as it is in CI).
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import pytest  # noqa: E402

# ---------------------------------------------------------------------------
# Shared fixtures by area
# ---------------------------------------------------------------------------
# Each fixtures_<area>.py lists its fixtures in __all__; the end of this file
# imports them into this module so they are available to every test file
# (pytest_plugins can't be used: this is not the rootdir conftest). A name
# exported twice, or one that clashes with a fixture defined here, would
# silently replace the other, so that is refused at import time.
_FIXTURE_MODULES = ("loop", "ha_voice", "delivery", "selfcare", "pantry", "memory", "ops", "coder", "event_scout")

# Plain asserts in the shared modules get pytest's rich failure messages too
# (only test_*.py and conftest.py are rewritten by default). Must run before
# the modules are first imported.
pytest.register_assert_rewrite(
    "orchestrator.tests._helpers", *(f"orchestrator.tests.fixtures_{area}" for area in _FIXTURE_MODULES)
)


def _load_shared_fixtures() -> dict:
    import importlib

    exported: dict = {}
    for area in _FIXTURE_MODULES:
        mod = importlib.import_module(f"orchestrator.tests.fixtures_{area}")
        for name in mod.__all__:
            if name in exported:
                raise pytest.UsageError(
                    f"fixture {name!r} is exported by fixtures_{exported[name][0]} and fixtures_{area}"
                )
            exported[name] = (area, getattr(mod, name))
    return {name: obj for name, (_, obj) in exported.items()}


def pytest_configure(config: pytest.Config) -> None:
    # No test carries @pytest.mark.asyncio: every async test relies on auto
    # mode (pyproject.toml; the container command passes -o asyncio_mode=auto).
    try:
        mode = config.getini("asyncio_mode")
    except ValueError:  # the option only exists with pytest-asyncio installed
        raise pytest.UsageError("pytest-asyncio is required (pip install pytest-asyncio)") from None
    if mode != "auto":
        raise pytest.UsageError("run with asyncio_mode=auto (pyproject.toml sets it; else pass -o asyncio_mode=auto)")


# ---------------------------------------------------------------------------
# Test-id length guard
# ---------------------------------------------------------------------------
# CI runs ``pytest -v``, which prints every node id. Before pytest 9.2 a test
# parametrized with a big value and no ``ids=`` got the whole value as its id,
# and two tests parametrized with ~1 MB strings stalled the GitHub test job for
# 25+ minutes. 9.2 shortens auto-generated str ids over 100 chars by default,
# but explicit ids, ``ids=`` callables and multi-argument ids are unbounded.
# Fail collection instead, before anything runs or prints. 300 chars is ~2
# terminal lines: an id built from a payload is unreadable (and useless with
# ``-k``) long before that, so the cap catches the habit while the payload is
# still small.
MAX_NODEID_CHARS = 300


def long_nodeid_report(nodeids: Iterable[str], limit: int = MAX_NODEID_CHARS) -> str | None:
    """Describe every test whose node id is over ``limit`` chars, or return None.

    Lists each offending test function once with its count and longest id,
    never the id itself (printing the oversized id is the problem).
    """
    longest = {}
    for nodeid in nodeids:
        if len(nodeid) > limit:
            base = nodeid.split("[", 1)[0][:200]
            count, worst = longest.get(base, (0, 0))
            longest[base] = (count + 1, max(worst, len(nodeid)))
    if not longest:
        return None
    lines = [
        f"{sum(c for c, _ in longest.values())} test id(s) are longer than {limit} chars. "
        "A parametrize value is being used as the test id: give the long case a short id with "
        'pytest.param(value, id="short-name"), or pass ids=[...] to @pytest.mark.parametrize.'
    ]
    for base, (count, worst) in sorted(longest.items()):
        lines.append(f"  {base}: {count} id(s), longest {worst} chars")
    return "\n".join(lines)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    report = long_nodeid_report(item.nodeid for item in items)
    if report:
        # `items` is session.items, which --collect-only still prints (from a
        # finally) after this raises.
        items.clear()
        raise pytest.UsageError(report)


@pytest.fixture(autouse=True)
def _ensure_event_loop():
    """Guarantee a usable "current" event loop for every test.

    pytest-asyncio 1.x manages a fresh loop per async test and leaves the main
    thread with no current loop afterward. Sync tests that reach for
    ``asyncio.get_event_loop()`` (legacy ``run_until_complete`` /
    fire-and-forget-drain patterns) then fail with
    ``RuntimeError: There is no current event loop`` — and which sync test runs
    right after an async one is ordering-dependent, so the failures are flaky
    across environments. Re-establish an open loop at the start of each test;
    pytest-asyncio still installs its own loop for async tests, so this only
    affects the sync callers.
    """
    import asyncio

    try:
        loop = asyncio.get_event_loop_policy().get_event_loop()
        needs_new = loop.is_closed()
    except RuntimeError:
        needs_new = True
    if needs_new:
        asyncio.set_event_loop(asyncio.new_event_loop())
    yield


@pytest.fixture(autouse=True)
def _reset_announcement_routes_cache():
    """Clear the announcement_routes module-level route cache around each test.

    ``announcement_routes._cache`` is a process-global memoization of the
    effective route map. The first announcement in any test (via
    ``_announce_voice`` → ``route_for``) populates it from whatever
    ``REMINDER_SPEAKER`` / on-disk YAML is current at that moment, and it then
    survives into later tests — so a test that monkeypatches ``REMINDER_SPEAKER``
    afterwards silently gets the stale cached speaker. Reset before and after
    each test so ``route_for`` always rebuilds from the current state.
    """
    try:
        from orchestrator import announcement_routes
    except Exception:
        yield
        return
    announcement_routes._cache = None
    yield
    announcement_routes._cache = None


@pytest.fixture(autouse=True)
def _reset_strict_replies():
    """tool_intent fingerprints every loop reply (``_MODEL_REPLIES``) and the
    reply of every turn that ended strict (``_STRICT_REPLIES``), module
    globals: a later turn answering a strict one is strict, and a model reply
    never counts as a reminder an ack answers. A mock reply like "Done." from
    one test must never change another test's turn. Cleared only once the
    module is loaded (importing it loads the embedding model)."""
    import sys

    module = sys.modules.get("orchestrator.tool_intent")
    if module is not None:
        module._STRICT_REPLIES.clear()
        module._MODEL_REPLIES.clear()
    yield
    module = sys.modules.get("orchestrator.tool_intent")
    if module is not None:
        module._STRICT_REPLIES.clear()
        module._MODEL_REPLIES.clear()


@pytest.fixture(autouse=True)
def _reset_vacation_mode():
    """vacation_mode keeps its state in a module global that silences every
    announcement: a test that switches it on must never leak that into the
    next one (it would quietly change what later announcement tests see)."""
    from orchestrator import vacation_mode

    vacation_mode._since = None
    yield
    vacation_mode._since = None


@pytest.fixture(autouse=True)
def _reset_media_sleep_timers():
    """media_sleep_timer keeps pending timers in a module global that every
    successful media_player call through the HA client reads: a timer one
    test sets must never end (or survive into) another test."""
    from orchestrator import media_sleep_timer

    media_sleep_timer._timers.clear()
    yield
    media_sleep_timer._timers.clear()


@pytest.fixture(autouse=True)
def _no_ha_registry_network(monkeypatch):
    """The HA guard warms ``ha_registry`` (a WebSocket read of HA's
    registries) before every chat/NLP call. No test reaches a real HA: start
    each test with an empty registry cache and a ``websockets.connect`` that
    fails fast. Tests that exercise the registry patch ``connect`` themselves.
    """
    try:
        import websockets

        from orchestrator import ha_registry
    except Exception:
        yield
        return

    def _refuse(*a, **k):
        raise OSError("no Home Assistant in tests")

    monkeypatch.setattr(websockets, "connect", _refuse)
    ha_registry._reset_cache_for_tests()
    yield
    ha_registry._reset_cache_for_tests()


@pytest.fixture(scope="session", autouse=True)
def _init_state_store_schema():
    """
    Initialize the state_store SQLite schema once per test session.

    test_selfcare_manager (and anything else that writes to state_store's DB)
    expects the `selfcare_log` table to exist. In production this happens via
    orchestrator.py's startup path; in unit tests we call init_db() directly.
    Runs after the env-var setup at the top of this file, so STATE_DB_PATH
    is already pointed at a temp file.
    """
    from orchestrator import state_store

    state_store.init_db()
    yield


@pytest.fixture(scope="session")
def _state_db_template(tmp_path_factory):
    """A state_store DB built once per session by the real ``init_db()``."""
    from orchestrator import state_store

    path = str(tmp_path_factory.mktemp("state_db_template") / "template.db")
    original = state_store.DB_PATH
    state_store.DB_PATH = path
    try:
        state_store.init_db()
    finally:
        state_store.DB_PATH = original
    return path


@pytest.fixture
def tmp_db(tmp_path, _state_db_template):
    """Provide a fresh, fully initialized state_store DB for one test.

    A file copy of the session template instead of a new ``init_db()`` per
    test: init_db runs ~100 commits (schema, migrations, exercise seed), each
    an fsync, which cost seconds per test on a busy disk across 400+ users of
    this fixture. The copy is byte-for-byte what init_db produced.
    """
    import shutil

    from orchestrator import state_store

    db_path = str(tmp_path / "test_state.db")
    # init_db's connections are all closed, so WAL was checkpointed into the
    # main file; a leftover -wal would mean the copy could miss pages.
    assert not os.path.exists(_state_db_template + "-wal"), "template DB still has a WAL file"
    shutil.copyfile(_state_db_template, db_path)
    original = state_store.DB_PATH
    state_store.DB_PATH = db_path
    yield db_path
    state_store.DB_PATH = original


@pytest.fixture
def mode_router():
    """Provide a fresh ModeRouter instance."""
    from orchestrator.mode_router import ModeRouter

    return ModeRouter()


# ---------------------------------------------------------------------------
# Shared fixtures (last, so a clash with a fixture defined above is caught)
# ---------------------------------------------------------------------------
_shared_fixtures = _load_shared_fixtures()
_clashes = sorted(set(_shared_fixtures) & set(globals()))
if _clashes:
    raise pytest.UsageError(f"fixtures_*.py export names conftest.py already defines: {_clashes}")
globals().update(_shared_fixtures)
