"""Guard: personal content must never reach the logs (Loki keeps 30 days and the
nightly self-audit sends warnings to an LLM and a Pushover digest). Log
lengths, ids or categories instead.

Static check over the orchestrator package. A logging call fails when any of
its arguments (positional or keyword) contains, outside len()/type()/bool():

* a name or attribute that usually carries user content (SENSITIVE), or whose
  name ends in one of SENSITIVE_SUFFIXES;
* a dict lookup with such a key, e.g. ``quest["name"]``;
* a slice such as ``x[:80]`` — truncating before logging is the classic sign
  of logging content.

Audited exceptions (e.g. an upstream server's own error body) carry a
``# log-safe: <reason>`` comment on the call or the line above it, so every
exception is a conscious, reviewable decision.
"""

import ast
import pathlib

import pytest

PKG = pathlib.Path(__file__).resolve().parent.parent

LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical"}
LOGGER_NAMES = {"logger", "log", "_logger", "_log", "logging"}

SENSITIVE = {
    # messages / speech
    "user_text",
    "user_message",
    "user_msg",
    "question",
    "transcript",
    "utterance",
    "reply",
    "answer",
    "text",
    "content",
    "message",
    "msg",
    "prompt",
    # searches
    "query",
    "full_query",
    "original_query",
    # personal records
    "title",
    "subject",
    "summary",
    "description",
    "desc",
    "notes",
    "note",
    "detail",
    "name",
    "med_name",
    "nudge",
    "raw_text",
    "task",
    "task_text",
    "reminder_text",
    "tags",
    "destination",
    "ev",
    "preview",
    "arguments",
    "target_text",
    "quest",
    "fact",
    "facts",
    "snippet",
    "caption",
    "filename",
    "data",
    # calculate: the program carries the user's figures and model-chosen names
    # (which can be medication names); med_tokens are words of med names
    "program",
    "expression",
    "med_tokens",
    # messages (Light Phone Phase 2): other people's words, names and addresses.
    # (Not "body" / "address": elsewhere those are HTTP bodies and network
    # addresses; the message modules name them outgoing / words / sender.)
    "outgoing",
    "words",
    "sender",
    "addresses",
    "handle",
    "participants",
    "display_name",
    "contact",
}
SENSITIVE_SUFFIXES = ("_text", "_query", "_title", "_message", "_content", "_desc")

# `<result>.message` is a Pi-hole status string, not user content; `self.<attr>`
# is the object's own config (instance names). An HA ExecutionResult's .message
# can carry HA's error body: HA failures log `.reason`, never `.message` (this
# guard can't tell the two result types apart).
ATTR_EXEMPT = {"message"}

# Attribute reads that are identifiers/numbers no matter which object they are on.
SAFE_ATTRS = {"id", "status_code", "colno", "lineno", "pos"}

SAFE_WRAPPERS = {"len", "type", "bool", "id", "sorted", "isinstance", "content_shape"}
PRAGMA = "log-safe:"


def _is_sensitive_name(name: str) -> bool:
    return name in SENSITIVE or name.endswith(SENSITIVE_SUFFIXES)


def _violations(node: ast.AST) -> list[str]:
    """What in `node` would put content in a log line (ignoring len() etc.)."""
    found: list[str] = []

    def visit(n: ast.AST) -> None:
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in SAFE_WRAPPERS:
            return
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "keys":
            return  # dict keys (e.g. sorted(data.keys())) are field names, not content
        if (
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "get"
            and n.args
            and isinstance(n.args[0], ast.Constant)
            and isinstance(n.args[0].value, str)
            and _is_sensitive_name(n.args[0].value)
        ):
            found.append(f".get({n.args[0].value!r})")
        if isinstance(n, ast.Attribute) and n.attr in SAFE_ATTRS:
            return  # msg.id, resp.status_code: identifiers, whatever the object
        if isinstance(n, ast.Name) and _is_sensitive_name(n.id):
            found.append(n.id)
        elif (
            isinstance(n, ast.Attribute)
            and _is_sensitive_name(n.attr)
            and n.attr not in ATTR_EXEMPT
            and not (isinstance(n.value, ast.Name) and n.value.id == "self")
        ):
            found.append(n.attr)
        elif isinstance(n, ast.Subscript):
            sl = n.slice
            if isinstance(sl, ast.Slice):
                found.append("slice[:]")
            elif isinstance(sl, ast.Constant) and isinstance(sl.value, str) and _is_sensitive_name(sl.value):
                found.append(f"[{sl.value!r}]")
        for child in ast.iter_child_nodes(n):
            visit(child)

    visit(node)
    return found


def _is_log_call(node: ast.AST) -> bool:
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        return False
    if node.func.attr not in LOG_METHODS:
        return False
    recv = node.func.value
    if isinstance(recv, ast.Name):
        return recv.id in LOGGER_NAMES
    if isinstance(recv, ast.Call) and isinstance(recv.func, ast.Attribute) and recv.func.attr == "getLogger":
        return True  # logging.getLogger(__name__).info(...)
    return isinstance(recv, ast.Attribute) and recv.attr in LOGGER_NAMES  # self.logger


def _offending_log_calls() -> list[str]:
    hits = []
    for path in sorted(PKG.rglob("*.py")):
        if "tests" in path.parts:
            continue
        source = path.read_text()
        lines = source.splitlines()
        for node in ast.walk(ast.parse(source, filename=str(path))):
            if not _is_log_call(node):
                continue
            start, end = node.lineno, getattr(node, "end_lineno", node.lineno)
            window = lines[max(start - 2, 0) : end]
            if any(PRAGMA in line for line in window):
                continue
            args = list(node.args) + [kw.value for kw in node.keywords if kw.arg not in ("exc_info", "stack_info")]
            refs = [r for a in args for r in _violations(a)]
            if refs:
                hits.append(f"{path.relative_to(PKG.parent)}:{start} logs {sorted(set(refs))}")
    return hits


def test_no_user_content_in_log_calls():
    hits = _offending_log_calls()
    assert not hits, (
        "Log lengths/ids/categories instead of user content (or mark an audited, "
        "non-personal exception with '# log-safe: <reason>'):\n" + "\n".join(hits)
    )


def _first_call_violations(src: str) -> list[str]:
    call = ast.parse(src).body[0].value
    return [r for a in list(call.args) + [k.value for k in call.keywords] for r in _violations(a)]


def test_guard_flags_content():
    assert _first_call_violations('logger.info("q: %s", query)') == ["query"]
    assert _first_call_violations('logger.info("q: %s", body[:50])') == ["slice[:]"]
    assert _first_call_violations('logger.info("q: %s", rec["name"])') == ["['name']"]
    assert _first_call_violations('logger.info(f"set {reminder_text}")') == ["reminder_text"]
    assert _first_call_violations('logger.info("x", extra={"t": user_text})') == ["user_text"]
    assert _first_call_violations('logger.info("m %s", med.get("name"))') == [".get('name')"]


def test_guard_allows_lengths_and_keys():
    assert _first_call_violations('logger.info("q: %d", len(query))') == []
    assert _first_call_violations('logger.info("keys %s", sorted(data.keys()))') == []
    assert _first_call_violations('logger.info("id %s", reminder_id)') == []
    assert _first_call_violations('logger.info("msg %s", msg.id)') == []


_LEAK_TOOL = "zz_test_log_leak_tool"
_SECRET = "secret words"


@pytest.fixture
def leak_tool():
    """A scratch tool name, out of the registry and all three tool metrics
    before and after the test (the real handlers stay registered for every
    other test file)."""
    import contextlib

    from orchestrator import tool_registry
    from orchestrator.metrics import TOOL_CALL_COUNT, TOOL_CALL_ERRORS, TOOL_CALL_LATENCY

    def clean():
        tool_registry._registry.pop(_LEAK_TOOL, None)
        for metric in (TOOL_CALL_COUNT, TOOL_CALL_ERRORS, TOOL_CALL_LATENCY):
            with contextlib.suppress(KeyError):
                metric.remove(_LEAK_TOOL)

    clean()
    yield _LEAK_TOOL
    clean()


def _value_error():
    return ["one", "two"].index(_SECRET)  # "'secret words' is not in list"


def _transient():
    from orchestrator.exceptions import TransientError

    raise TransientError(f"backend said: {_SECRET}")


def _external():
    from orchestrator.exceptions import ExternalServiceError

    raise ExternalServiceError("calendar", f"no event called {_SECRET}")


@pytest.mark.parametrize(
    "raise_it, error_type, level",
    [
        pytest.param(_value_error, "ValueError", "ERROR", id="handler-crash"),
        pytest.param(_transient, "TransientError", "WARNING", id="transient"),
        pytest.param(_external, "ExternalServiceError", "WARNING", id="external-service"),
    ],
)
async def test_execute_tool_logs_error_type_not_error_text(leak_tool, caplog, raise_it, error_type, level):
    """A handler's exception text can quote the user's words (a
    list.index(<user word>) ValueError, say): execute_tool logs the tool,
    the service and the exception type, never str(e). The model still gets
    the text, as a tool result."""
    import logging

    from orchestrator.tool_registry import execute_tool, register_tool

    @register_tool(leak_tool)
    async def handle(arguments):
        raise_it()

    with caplog.at_level(logging.DEBUG, logger="orchestrator.tool_registry"):
        out = await execute_tool(leak_tool, {"query": _SECRET})

    assert _SECRET in out  # the model still sees what went wrong
    records = [r for r in caplog.records if r.name == "orchestrator.tool_registry"]
    failure = [r for r in records if r.levelname == level and leak_tool in r.getMessage()]
    assert len(failure) == 1 and error_type in failure[0].getMessage()
    for r in records:
        assert _SECRET not in r.getMessage()
        assert _SECRET not in repr(vars(r))  # extras and raw args too


def test_access_log_query_string_stripped():
    import logging

    from orchestrator.log_config import StripQueryStringFilter

    rec = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.1:5000", "GET", "/api/documents?search=private+words", "1.1", 200),
        None,
    )
    assert StripQueryStringFilter().filter(rec) is True
    assert "private" not in rec.getMessage()
    assert "/api/documents?…" in rec.getMessage()


@pytest.mark.parametrize(
    "full_path",
    [
        # uvicorn 0.54 logs quote(scope["path"]): a "?" the client sent as
        # %3F arrives decoded and is re-quoted, with the text still after it
        # (0.55 logs the path as sent, the same string here)
        "/api/documents%3Fsearch%3Dprivate%20words",
        "/api/documents%3fsearch=private",
        "/api/documents%253Fsearch%253Dprivate",
        "/api/documents%25253fsearch=private",
        "/api/documents%3Fa?search=private",
        "/api/documents?a%3Fsearch=private",
    ],
)
def test_access_log_encoded_query_mark_stripped(full_path):
    import logging

    from orchestrator.log_config import StripQueryStringFilter

    rec = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.1:5000", "GET", full_path, "1.1", 404),
        None,
    )
    assert StripQueryStringFilter().filter(rec) is True
    assert "private" not in rec.getMessage()
    assert "/api/documents?…" in rec.getMessage()


@pytest.mark.parametrize(
    "target",
    [
        "/api/documents?search=private",
        "/api/documents%3Fsearch=private",
        "/api/documents%3fsearch%3dprivate",
        "/api/documents%253Fsearch=private",
        "/api/documents%253fsearch=private",
        "/api/documents%25253Fsearch=private",
        "/api/documents%25%33fsearch=private",  # 0.54 logs "%253f"; 0.55 logs it as sent
    ],
)
def test_access_log_strips_query_from_uvicorns_own_rendering(target):
    """The strings above, but produced by the installed uvicorn. Its HTTP
    protocols split the request target at the first "?" into
    scope["raw_path"] (bytes as sent) and scope["query_string"], set
    scope["path"] = unquote(raw_path), and log
    get_path_with_query_string(scope): quote(path) up to 0.54, raw_path as
    sent from 0.55, then "?" + query."""
    import logging
    from urllib.parse import unquote

    uvicorn_utils = pytest.importorskip("uvicorn.protocols.utils")
    from orchestrator.log_config import StripQueryStringFilter

    raw_path, _, query = target.partition("?")
    scope = {
        "type": "http",
        "path": unquote(raw_path),
        "raw_path": raw_path.encode("ascii"),
        "query_string": query.encode("ascii"),
        "root_path": "",
    }
    args = ("10.0.0.1:5000", "GET", uvicorn_utils.get_path_with_query_string(scope), "1.1", 404)
    rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d', args, None)
    assert StripQueryStringFilter().filter(rec) is True
    assert "private" not in rec.getMessage()
    assert "/api/documents?…" in rec.getMessage()


def _deep_hidden_mark(levels: int) -> str:
    """A "?" percent-encoded `levels` times with its "3" encoded as "%33" at
    the base, so _QUERY_START_RE never sees "%(25)*3f" in the raw text."""
    mark = "%25%33f"  # 2 levels: -> "%3f" -> "?"
    for _ in range(levels - 2):
        mark = mark.replace("%", "%25")
    return mark


@pytest.mark.parametrize(
    "full_path",
    [
        # uvicorn 0.55+ logs the raw path as sent: encodings that only show a
        # "?" after decoding, once or several times
        pytest.param("/api/documents%25%33fsearch=private", id="pct-encoded-3"),
        pytest.param("/api/documents%25%33Fsearch=private", id="pct-encoded-3-upper"),
        pytest.param("/api/documents%2%35%33fsearch=private", id="pct-encoded-5-and-3"),
        pytest.param("/api/documents%2525%2533fsearch=private", id="three-levels"),
        pytest.param("/api/documents" + _deep_hidden_mark(10) + "search=private", id="ten-levels"),
        pytest.param("/api/documents" + _deep_hidden_mark(30) + "search=private", id="past-round-cap"),
        pytest.param("/api/documents%25%33fsearch=private?x=1", id="hidden-then-real-query"),
        pytest.param("/api/documents%25%33fsearch=private%3f", id="hidden-then-visible-mark"),
        # 0.54 (quote of the decoded path) logs this as "%2525%2533f…%3D…?…"
        pytest.param("/api/documents%2525%2533fsearch%3Dprivate?page=2", id="prod-054-rendering"),
    ],
)
def test_access_log_query_mark_hidden_by_raw_encoding_stripped(full_path):
    import logging

    from orchestrator.log_config import StripQueryStringFilter

    args = ("10.0.0.1:5000", "GET", full_path, "1.1", 404)
    rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d', args, None)
    assert StripQueryStringFilter().filter(rec) is True
    assert "private" not in rec.getMessage()
    assert "/api/documents?…" in rec.getMessage()


@pytest.mark.parametrize(
    "full_path",
    [
        pytest.param("/api/docs%25%32F3", id="double-encoded-slash"),
        pytest.param("/api/caf%C3%A9/menu", id="utf8"),
        pytest.param("/api/docs%zz/3", id="invalid-escape"),
        pytest.param("/api/100%25/done", id="literal-percent"),
        pytest.param("/api/x%", id="trailing-percent"),
        pytest.param("/api/x%F", id="short-escape"),
        pytest.param("/api/x%FF", id="invalid-utf8"),
        pytest.param("/api/x%C0%BF", id="overlong"),
    ],
)
def test_access_log_raw_encoded_path_without_query_untouched(full_path):
    import logging

    from orchestrator.log_config import StripQueryStringFilter

    args = ("10.0.0.1:5000", "GET", full_path, "1.1", 200)
    rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d', args, None)
    assert StripQueryStringFilter().filter(rec) is True
    assert rec.args == args


def test_access_log_overlong_raw_path_cut_without_decoding(monkeypatch):
    import logging

    from orchestrator import log_config

    monkeypatch.setattr(log_config, "unquote", lambda text: pytest.fail("decoded an overlong path"))
    full_path = "/api/x/" + "%41" * 3000 + "/private"
    args = ("10.0.0.1:5000", "GET", full_path, "1.1", 404)
    rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d', args, None)
    assert log_config.StripQueryStringFilter().filter(rec) is True
    assert rec.args[2] == "/api/x/?…"


def test_access_log_raw_path_decoding_stops_at_round_cap(monkeypatch):
    """A path still decoding after the round cap: the work stops at the cap,
    and the path counts as hiding a query (cut at its first "%")."""
    import logging

    from orchestrator import log_config

    calls = []
    real_unquote = log_config.unquote

    def counting_unquote(text):
        calls.append(len(text))
        return real_unquote(text)

    monkeypatch.setattr(log_config, "unquote", counting_unquote)
    full_path = "/api/x/" + "%" + "25" * 500 + "41" + "/private"
    args = ("10.0.0.1:5000", "GET", full_path, "1.1", 404)
    rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d', args, None)
    assert log_config.StripQueryStringFilter().filter(rec) is True
    assert len(calls) == log_config._MAX_DECODE_ROUNDS
    assert rec.args[2] == "/api/x/?…"


@pytest.mark.parametrize("full_path", ["/api/documents", "/api/docs%2F3", "/api/audio", "/api/audiox/3f9a1c2e.wav"])
def test_access_log_path_without_query_untouched(full_path):
    import logging

    from orchestrator.log_config import StripQueryStringFilter

    args = ("10.0.0.1:5000", "GET", full_path, "1.1", 200)
    rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d', args, None)
    assert StripQueryStringFilter().filter(rec) is True
    assert rec.args == args


_AUDIO_TOKEN = "Ab3_-x9Kq2LmN0pQr7StUv8w"  # secrets.token_urlsafe(18) shape


@pytest.mark.parametrize(
    "full_path, logged",
    [
        pytest.param(f"/api/audio/s-{_AUDIO_TOKEN}.wav", "/api/audio/…", id="stream"),
        pytest.param(f"/api/audio/{_AUDIO_TOKEN}.wav", "/api/audio/…", id="clip"),
        pytest.param("/api/audio/3f9a1c2e.mp3", "/api/audio/…", id="old-clip"),
        pytest.param(f"/api/audio/{_AUDIO_TOKEN}.wav?x=private", "/api/audio/…?…", id="with-query"),
        pytest.param(f"/api/audio/{_AUDIO_TOKEN}.wav%3Fx=private", "/api/audio/…?…", id="encoded-query"),
        # a "%" anywhere in an audio path cuts there (decoding could reveal
        # another name): the visible name before it is still masked
        pytest.param(f"/api/audio/{_AUDIO_TOKEN}%2Fx", "/api/audio/…?…", id="encoded-slash"),
        # uvicorn 0.55+ logs the raw path, so the route can be spelled encoded
        pytest.param(f"/api/au%64io/s-{_AUDIO_TOKEN}.wav", "/api/au?…", id="encoded-route"),
        pytest.param(f"/api/audio%2Fs-{_AUDIO_TOKEN}.wav", "/api/audio?…", id="encoded-route-slash"),
        pytest.param(f"/api/audio%2F{_AUDIO_TOKEN}.wav?x=private", "/api/audio?…", id="encoded-route-query"),
        pytest.param(f"/api/audio/x/../au%64io/{_AUDIO_TOKEN}.wav", "/api/audio/…/../au?…", id="second-name-hidden"),
        pytest.param(f"/api/audio%2F%20{_AUDIO_TOKEN}.wav", "/api/audio?…", id="encoded-route-space"),
        pytest.param(f"/api/audio%2F%23{_AUDIO_TOKEN}.wav", "/api/audio?…", id="encoded-route-hash"),
    ],
)
def test_access_log_audio_name_redacted(full_path, logged):
    """/api/audio/ is tokenless: the clip/stream name is the only secret, so
    it never reaches an access line (Loki)."""
    import logging

    from orchestrator.log_config import StripQueryStringFilter

    args = ("10.0.0.1:5000", "GET", full_path, "1.1", 200)
    rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d', args, None)
    assert StripQueryStringFilter().filter(rec) is True
    msg = rec.getMessage()
    assert _AUDIO_TOKEN not in msg and "3f9a1c2e" not in msg and "private" not in msg
    assert f'"GET {logged} HTTP/1.1" 200' in msg
    assert rec.args[0] == args[0] and rec.args[3:] == args[3:]


_THREAD_ID = "3f9a1c2e4b5d6f708192"  # messages_store.thread_id shape: 20 hex


@pytest.mark.parametrize(
    "full_path, logged",
    [
        pytest.param(f"/light/v1/messages/threads/{_THREAD_ID}", "/light/v1/messages/threads/…", id="thread"),
        pytest.param(
            f"/light/v1/messages/threads/{_THREAD_ID}/reply", "/light/v1/messages/threads/…/reply", id="reply"
        ),
        pytest.param(f"/light/v1/messages/threads/{_THREAD_ID}/read", "/light/v1/messages/threads/…/read", id="read"),
        pytest.param(
            f"/light/v1/messages/threads/{_THREAD_ID}/remove", "/light/v1/messages/threads/…/remove", id="remove"
        ),
        pytest.param(
            f"/light/v1/messages/threads/{_THREAD_ID}?limit=30&before=1.5:{_THREAD_ID}",
            "/light/v1/messages/threads/…?…",
            id="with-cursor",
        ),
        # uvicorn 0.55+ logs the raw path: an encoded spelling of the route is cut at its "%"
        pytest.param(f"/light/v1/messages/thr%65ads/{_THREAD_ID}/mute", "/light/v1/messages/thr?…", id="encoded-route"),
        pytest.param(f"/light/v1/messages%2Fthreads%2F{_THREAD_ID}", "/light/v1/messages?…", id="encoded-slash"),
        pytest.param(
            f"/light/v1/messages/threads/{_THREAD_ID}%2Freply", "/light/v1/messages/threads/…?…", id="visible"
        ),
    ],
)
def test_access_log_comms_thread_id_masked(full_path, logged):
    """A Comms thread id is a stable id per correspondent: it never reaches an access
    line (Loki keeps 30 days, the self-audit reads it)."""
    import logging

    from orchestrator.log_config import StripQueryStringFilter

    args = ("10.213.251.4:40000", "POST", full_path, "1.1", 202)
    rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d', args, None)
    assert StripQueryStringFilter().filter(rec) is True
    msg = rec.getMessage()
    assert _THREAD_ID not in msg and f'"POST {logged} HTTP/1.1" 202' in msg


@pytest.mark.parametrize("full_path", ["/light/v1/messages/threads", "/light/v1/sync", "/light/v1/device"])
def test_access_log_other_light_paths_untouched(full_path):
    import logging

    from orchestrator.log_config import StripQueryStringFilter

    args = ("10.213.251.4:40000", "GET", full_path, "1.1", 200)
    rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d', args, None)
    assert StripQueryStringFilter().filter(rec) is True
    assert rec.args == args


def test_configure_logging_attaches_access_filter_once():
    import logging

    from orchestrator.log_config import StripQueryStringFilter, configure_logging

    configure_logging("INFO")
    configure_logging("INFO")
    filters = [f for f in logging.getLogger("uvicorn.access").filters if isinstance(f, StripQueryStringFilter)]
    assert len(filters) == 1


def test_content_shape_never_returns_content():
    from orchestrator.log_config import content_shape

    secret = "take two of the blue pills"
    for sample in (secret, "```json\n" + secret, "<think>" + secret, "{" + secret, "  ", None, 5):
        assert secret not in content_shape(sample)
    assert content_shape("```x") == "code-fence"
    assert content_shape("[1,2") == "json-like"
