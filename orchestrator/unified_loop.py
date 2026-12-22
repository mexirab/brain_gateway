"""
Unified agentic tool loop: native function calling with XML fallback.

Replaces the two-model Helios→Nemotron flow with a single model that handles
both conversation and tool execution via OpenAI-compatible tool_calls.
"""

import asyncio
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from orchestrator import context_usage, shared, tool_intent
from orchestrator.ha_intent import TRUSTED_RESULT_TOOLS, UNREQUESTED_RESULT, Assessment, assess, check_call
from orchestrator.llm_backend import thinking_off_kwargs
from orchestrator.log_config import content_shape, exc_brief, exc_where
from orchestrator.metrics import (
    CHAT_STREAM_OUTCOME,
    CONTEXT_OVERFLOWS,
    EMPTY_REPLY_TOTAL,
    LLM_CALL_COUNT,
    LLM_CALL_ERRORS,
    LLM_CALL_LATENCY,
    TOOL_CALL_SOURCE,
    TOOL_CALLS_CAPPED,
    TOOL_RESULT_MARKUP_NEUTRALIZED,
    TOOL_ROUNDS,
)
from orchestrator.shared import MAX_TOOL_ROUNDS
from orchestrator.vision_handler import PHOTO_BLOCK_RE

logger = logging.getLogger(__name__)

# Hard cap on a single tool result inserted into the conversation. Without
# this cap, a long tool result (e.g. a check_system dump) can dominate
# the model's 32K context budget after just a few invocations — every
# subsequent turn replays the entire bloated message list until llama-server
# rejects the request with HTTP 400. 8000 chars ≈ 2000 tokens, which is
# enough for a useful tool result but bounded enough that even several calls
# per session stay well under the context budget. Tools that need to return
# more than this should aggregate or summarize internally before returning.
MAX_TOOL_RESULT_CHARS = 8000


# Control markup that must never reach the model from a tool result. Tool
# results are untrusted (web pages, email bodies, calendar descriptions,
# document notes, OCR'd files, auto-learned memories). A literal
# ``<tool_call>{...}</tool_call>`` inside one is parsed by the XML fallback the
# moment the model quotes it — the 2026-10-02 security review fired a Home
# Assistant call 82 times in one round from a quoted web snippet. ``<think>``
# fools the StreamGate, and ``<|im_start|>`` / ``<|im_end|>`` are tokenised as
# chat-template specials by llama-server, i.e. a tool result could forge a
# user turn at token level. Each is rewritten with Unicode angle quotes so the
# text stays readable but is no longer markup. Since 2026-10-25 this also runs
# on the client's own chat history (cloud_brain._sanitize_client_history) and
# covers the live vocab's <tts_…> specials. Every quantifier is bounded and a
# tag body may not contain "<", so the scan is linear: the old `[^>]*` re-read
# the rest of the string for every unclosed "<think" (~1 s for 140 KB). An
# opener with no ">" before the next "<" or within 512 chars (`<think a="<b">`)
# still gets its "<" quoted: StreamGate and clean_response treat any
# `<think\b…>` as a sentinel and would hide the rest of a reply quoting it.
_CONTROL_MARKUP_RE = re.compile(
    r"</?\s{0,8}(tool_call|tool_response|think|function|parameter|tts_\w{1,24})\b(?:[^<>]{0,512}>)?"
    r"|<\|[^|<>]{1,32}\|>",
    re.IGNORECASE,
)


def _quote_markup(m: "re.Match[str]") -> str:
    tag = m.group(0)
    return "‹" + tag[1:-1] + "›" if tag.endswith(">") else "‹" + tag[1:]


def _neutralize_control_markup(s: str) -> str:
    """Rewrite chat-template / tool-call markup in untrusted text as plain text.

    One pass leaves no live tag or special token. It is not a fixpoint on
    crafted nesting: ``<tool_call <think>>`` changes again on a second pass
    (harmless — it only quotes more).
    """
    if "<" not in s:
        return s
    return _CONTROL_MARKUP_RE.sub(_quote_markup, s)


def _cap_tool_result(result: Any, tool_name: str) -> str:
    """Stringify, neutralize control markup, and hard-cap a tool result so it
    can't poison the context or be parsed back as a tool call."""
    s = str(result) if result is not None else ""
    cleaned = _neutralize_control_markup(s)
    if cleaned != s:
        logger.warning("[UNIFIED] Neutralized control markup in %s result", tool_name)
        TOOL_RESULT_MARKUP_NEUTRALIZED.labels(tool=tool_name).inc()
        s = cleaned
    if len(s) <= MAX_TOOL_RESULT_CHARS:
        return s
    truncated = s[:MAX_TOOL_RESULT_CHARS]
    overflow = len(s) - MAX_TOOL_RESULT_CHARS
    logger.warning(
        "[UNIFIED] Truncated %s result: %d chars → %d chars (+%d dropped)",
        tool_name,
        len(s),
        MAX_TOOL_RESULT_CHARS,
        overflow,
    )
    # Footer is model-facing, not user-facing. Explicit "do not call this
    # tool again" closes the ambiguity of earlier wording that a reasoning
    # model could interpret as "re-call me with narrower args" — the whole
    # point of this cap is to prevent that loop.
    return (
        f"{truncated}\n\n"
        f"[... {overflow} chars truncated to fit context budget. "
        f"Work with the information above; do not call this tool again to retrieve the rest.]"
    )


# Tools that mutate state — return result directly, don't loop
TERMINAL_TOOLS = {
    "start_focus",
    "stop_focus",
    "focus_sprint",
    "set_reminder",
    "cancel_reminder",
    "home_assistant",
    "update_data",
    "create_calendar_event",
    "brain_dump",
    "decompose_task",
    "task_step",
    "start_routine",
    "routine_action",
    "bookmark_context",
    "selfcare_log",
}


def clean_response(text: str) -> str:
    """Remove <think> and <tool_call> blocks (with any attributes) from responses.

    The open tag is matched with an attribute-tolerant pattern (`<think ...>`,
    `<tool_call id=1>`): a literal `<think>`-only match let an attributed tag
    like `<think reason=1>` leak its block through to the user. `\\b` keeps it
    from matching `<thinker>`; the closer allows trailing whitespace.

    Case-sensitive by design: the model/vLLM reasoning parser only ever emits
    lowercase sentinels, and matching uppercase would risk false-stripping
    legitimate prose like "<THINK ABOUT IT>". Prose that literally contains a
    lowercase `<think ...>…</think>` pair IS treated as a sentinel and removed —
    the safe default for a reasoning-hiding guard (can't structurally tell the
    model's reasoning tag from identical-looking prose).

    Note the lazy `.*?` is O(n²) on pathological input (a wall of unterminated
    `<think>`); acceptable here because input is model-generated and bounded by
    max_tokens — a coerced flood is a bounded, single-request self-inflicted cost.
    """
    text = re.sub(r"<think\b[^>]*>.*?</think\s*>", "", text, flags=re.DOTALL)
    text = re.sub(r"<tool_call\b[^>]*>.*?</tool_call\s*>", "", text, flags=re.DOTALL)
    return text.strip()


class StreamGate:
    """Stateful filter deciding which streamed content is safe to emit live.

    Mirrors clean_response for a token stream: suppresses <think>…</think>
    and <tool_call>…</tool_call> blocks, and holds back any trailing text
    that could be the start of one of those tags until enough characters
    arrive to disambiguate (vLLM's reasoning parser usually routes thinking
    to delta.reasoning_content, so the gate is a defensive second layer —
    XML-fallback tool calls DO arrive in delta.content).
    """

    _OPEN_NAMES = ("think", "tool_call")
    # Complete open tag WITH optional attributes: <think>, <think reason=1>,
    # <tool_call id="x">. `\b` stops <thinker>/<tool_calls> from matching.
    # Case-sensitive to match clean_response (model emits lowercase sentinels).
    # The attribute span is BOUNDED (`{0,256}`) to agree with _MAX_OPEN_TAG_LEN
    # below — so the streamed and whole-input paths make the identical
    # match/no-match decision (chunk-invariance): a tag long enough to trip the
    # stream's hold-back cap is also one the regex refuses to match.
    _MAX_ATTR_LEN = 256
    _OPEN_RE = re.compile(r"<(think|tool_call)\b[^>]{0,256}>")
    _CLOSERS = {"think": "</think>", "tool_call": "</tool_call>"}
    # Hold-back cap for an in-progress tag with no '>' yet. Chosen strictly above
    # the longest matchable open tag (len("<tool_call") + _MAX_ATTR_LEN + ">"
    # = 267) so a real bounded tag NEVER trips the cap mid-stream — only genuine
    # noise (an unterminated `<think aaaa…` flood) does. Keeps whole vs chunked
    # feeds in agreement while bounding the buffer.
    _MAX_OPEN_TAG_LEN = 320

    def __init__(self):
        self._pending = ""
        self._suppress_until: str | None = None

    @classmethod
    def _could_be_open_prefix(cls, rest: str) -> bool:
        """True if `rest` (starts with '<', no complete open tag yet) could still
        grow into an open sentinel tag — either a prefix of `<name`, or `<name`
        followed by an in-progress attribute list (no '>' yet). This is what
        holds back `<think re…` mid-stream; it must NOT hold `<thinker>`/`<div>`."""
        for name in cls._OPEN_NAMES:
            full = "<" + name
            if full.startswith(rest):
                return True  # still typing the tag name, e.g. "<thi"
            if rest.startswith(full):
                nxt = rest[len(full) : len(full) + 1]
                # name complete + next char is a boundary (space/newline/end) →
                # attributes may be arriving. A word char means a different tag
                # (<thinker>, <tool_calls>), so don't hold.
                if nxt == "" or not (nxt.isalnum() or nxt == "_"):
                    return True
        return False

    def feed(self, text: str) -> str:
        """Absorb a content delta, return the part that is safe to emit."""
        self._pending += text
        out: list = []
        while self._pending:
            if self._suppress_until:
                idx = self._pending.find(self._suppress_until)
                if idx == -1:
                    # Keep only a tail that could still be a partial closer.
                    keep = len(self._suppress_until) - 1
                    self._pending = self._pending[-keep:] if len(self._pending) > keep else self._pending
                    break
                self._pending = self._pending[idx + len(self._suppress_until) :]
                self._suppress_until = None
                continue

            lt = self._pending.find("<")
            if lt == -1:
                out.append(self._pending)
                self._pending = ""
                break
            out.append(self._pending[:lt])
            rest = self._pending[lt:]

            m = self._OPEN_RE.match(rest)
            if m:
                self._suppress_until = self._CLOSERS[m.group(1)]
                self._pending = rest[m.end() :]
                continue
            # Hold ONLY while the tag is genuinely still forming: no '>' yet
            # (a '>' present with no _OPEN_RE match above means it's a complete
            # non-sentinel like <div> or an over-long tag — emit it). This
            # `'>' not in rest` guard is what keeps whole and chunked feeds in
            # lockstep at the cap boundary.
            if ">" not in rest and self._could_be_open_prefix(rest):
                # Bound the hold: a real open tag is short, so a run this long
                # with still no '>' is noise, not a sentinel — emit the '<' and
                # re-scan rather than buffer attacker-controlled bytes forever.
                if len(rest) > self._MAX_OPEN_TAG_LEN:
                    out.append("<")
                    self._pending = rest[1:]
                    continue
                self._pending = rest
                break
            # A '<' that is provably not a sentinel: emit it and move on.
            out.append("<")
            self._pending = rest[1:]
        return "".join(out)

    def flush(self) -> str:
        """End of stream: release held-back text (unless mid-suppression)."""
        if self._suppress_until:
            self._pending = ""
            return ""
        out, self._pending = self._pending, ""
        return out


async def _stream_model_round(
    backend,
    messages: List[Dict],
    system_prompt: str,
    tools,
    tool_choice: str,
    timeout: int,
    extra_body,
    emit,
    label: str,
) -> Dict[str, Any]:
    """One streamed model round: relay gate-safe content via `emit` while
    assembling the full content + tool_calls.

    Never raises after the first emitted character — a mid-stream error is
    downgraded to "the stream ended here" so the caller can't double-send
    text by retrying. Returns:
        {"content", "tool_calls", "finish_reason", "emitted", "reasoning_len",
         "reasoning_has_tool_marker", "usage": dict | None, "error": Exception | None}
    """
    gate = StreamGate()
    parts: List[str] = []
    tool_parts: Dict[int, Dict[str, Any]] = {}
    finish_reason = None
    emitted = 0
    reasoning_len = 0
    # Reasoning text is accumulated only to answer one yes/no question at the
    # end: did a <tool_call> tag land in the reasoning channel? That is the
    # fingerprint of the vLLM<0.20.0 qwen3 parser bug (see TOOL_CALL_SOURCE in
    # metrics.py). We keep the joined string out of the return value on purpose
    # — reasoning is model-internal content and this module's logs deliberately
    # carry no content — so only the boolean escapes.
    #
    # It must be accumulated rather than tested per-delta: the tag routinely
    # splits across SSE chunks ("<tool" / "_call>"), so a per-chunk membership
    # test would miss most real occurrences — the exact silent-zero failure this
    # instrumentation exists to avoid.
    reasoning_parts: List[str] = []
    usage: Dict[str, Any] | None = None
    error: Exception | None = None

    try:
        async for sse in backend.stream_chat_completion(
            messages,
            system=system_prompt,
            timeout=timeout,
            tools=tools,
            tool_choice=tool_choice,
            extra_body=extra_body,
        ):
            line = sse.strip()
            if not line.startswith("data: "):
                continue
            data = line[6:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            usage = chunk.get("usage") or usage
            choice = (chunk.get("choices") or [{}])[0]
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or {}

            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if reasoning:
                reasoning_len += len(reasoning)
                reasoning_parts.append(reasoning)

            content = delta.get("content")
            if content:
                parts.append(content)
                safe = gate.feed(content)
                if safe:
                    emitted += len(safe)
                    await emit(safe)

            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index", 0)
                part = tool_parts.setdefault(
                    idx, {"id": None, "type": "function", "function": {"name": "", "arguments": ""}}
                )
                if tc.get("id"):
                    part["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    part["function"]["name"] = fn["name"]
                if fn.get("arguments"):
                    part["function"]["arguments"] += fn["arguments"]
    except Exception as e:  # noqa: BLE001 — downgraded by design, see docstring
        error = e
        if emitted or tool_parts:
            logger.warning(
                "[%s] Stream ended early after %d emitted chars: %s at %s",
                label,
                emitted,
                type(e).__name__,
                exc_where(e),
            )

    tail = gate.flush()
    if tail and error is None:
        emitted += len(tail)
        await emit(tail)

    tool_calls = []
    if error is None:
        # A truncated stream can leave a tool call with half-baked JSON args —
        # executing that would be worse than dropping it, so tool_calls are
        # only trusted from a cleanly-finished stream.
        for idx in sorted(tool_parts):
            part = tool_parts[idx]
            if not part["id"]:
                part["id"] = f"call_s{idx}"
            tool_calls.append(part)
    elif tool_parts:
        logger.warning("[%s] Dropping %d tool call(s) from a broken stream", label, len(tool_parts))

    return {
        "content": "".join(parts),
        "tool_calls": tool_calls,
        "finish_reason": finish_reason,
        "emitted": emitted,
        "reasoning_len": reasoning_len,
        "reasoning_has_tool_marker": bool(_TOOL_CALL_MARKER_RE.search("".join(reasoning_parts))),
        "usage": usage,
        "error": error,
    }


# Detects an opening <tool_call> tag for the TOOL_CALL_SOURCE classification.
# `\b` is load-bearing and matches the convention at _OPEN_RE above: it admits
# `<tool_call>` and `<tool_call id="x">` while EXCLUDING `<tool_calls>` (plural),
# which tests/test_real_streaming.py::test_clean_keeps_tool_calls_lookalike
# pins as legitimate user-visible prose. Without it, the owner asking this
# assistant about its own tool-call handling would log an ERROR and inflate the
# "dropped" counter — and this codebase is a routine topic of conversation.
_TOOL_CALL_MARKER_RE = re.compile(r"<tool_call\b")


# Max tool calls honoured from a single model round. A legitimate turn needs
# two or three (e.g. check_calendar + check_email + search_memory); dozens
# means the model is echoing something, not deciding.
MAX_TOOL_CALLS_PER_ROUND = 5

# How much non-tool-call text a reply may carry before the XML fallback refuses
# to treat its <tool_call> blocks as calls. Qwen's template allows "optional
# reasoning ... BEFORE the function call", so a short lead-in is fine; a
# paragraph of prose with a tool-call block inside it is quoted content.
_XML_FALLBACK_MAX_PROSE_CHARS = 200

_XML_TOOL_CALL_BLOCK_RE = re.compile(r"<tool_call>.*?</tool_call>", re.DOTALL)
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)


def _xml_fallback_allowed(content: str, finish_reason: Optional[str]) -> bool:
    """Decide whether <tool_call> markup in ``content`` is a real call.

    True only when the model stopped cleanly (not ``length`` — a truncated
    reply is an echo loop, not a decision) and the text outside the tool-call
    and think blocks is at most a short lead-in. Anything else is prose that
    happens to contain markup (a quoted snippet, a pasted log) and must not
    execute.
    """
    if finish_reason == "length":
        return False
    if "<tool_call>" not in content:
        return False
    prose = _XML_TOOL_CALL_BLOCK_RE.sub("", content)
    prose = _THINK_BLOCK_RE.sub("", prose).strip()
    return len(prose) <= _XML_FALLBACK_MAX_PROSE_CHARS


def _call_name(tool_call: Any) -> Optional[str]:
    """A model tool call's name, or None when the model shaped the call so it
    can't be read (not an object, a list or number as the name). Such a call
    is dropped, never raised on: a loop error after a write sends the whole
    turn, writes already run included, to the fallback model."""
    function = tool_call.get("function") if isinstance(tool_call, dict) else None
    name = function.get("name", "") if isinstance(function, dict) else None
    return name if isinstance(name, str) else None


def _filter_new_tool_calls(tool_calls: List[Dict[str, Any]], executed_calls: set, label: str) -> List[Dict[str, Any]]:
    """Drop calls already executed in earlier rounds, collapse identical
    (name, args) repeats within this round, and cap the batch at
    MAX_TOOL_CALLS_PER_ROUND. ``executed_calls`` is NOT mutated here — the
    caller records a call only once it is actually dispatched."""
    new_tool_calls: List[Dict[str, Any]] = []
    seen_this_round: set = set()
    for tool_call in tool_calls:
        tool_name = _call_name(tool_call)
        if tool_name is None:
            logger.warning("[%s] Dropping a tool call that can't be read (%s)", label, type(tool_call).__name__)
            continue
        args_str = tool_call["function"].get("arguments", "{}")
        try:
            arguments = json.loads(args_str)
        # ValueError covers JSONDecodeError and an integer over Python's
        # digit limit; RecursionError, nesting past the recursion limit.
        except (ValueError, TypeError, RecursionError) as e:
            logger.warning(
                "[%s] Malformed arguments for %s (%d chars, %s, %s)",
                label,
                tool_name,
                len(str(args_str)),
                content_shape(args_str),
                getattr(e, "msg", type(e).__name__),
            )
            arguments = {}
        try:
            call_key = (tool_name, json.dumps(arguments, sort_keys=True))
        except (TypeError, ValueError, RecursionError) as e:
            logger.warning("[%s] Dropping unreadable tool call (%s)", label, type(e).__name__)
            continue
        if call_key in executed_calls:
            logger.info("[%s] Skipping repeat tool call: %s", label, tool_name)
            continue
        if call_key in seen_this_round:
            logger.info("[%s] Collapsing duplicate %s call within round", label, tool_name)
            continue
        if len(new_tool_calls) >= MAX_TOOL_CALLS_PER_ROUND:
            logger.warning(
                "[%s] Tool-call batch capped at %d; dropping %s and any further calls this round",
                label,
                MAX_TOOL_CALLS_PER_ROUND,
                tool_name,
            )
            TOOL_CALLS_CAPPED.inc()
            break
        seen_this_round.add(call_key)
        new_tool_calls.append(tool_call)
    return new_tool_calls


def parse_xml_tool_calls(content: str) -> List[Dict[str, Any]]:
    """Parse <tool_call> XML tags from model content (fallback for older models).

    Returns tool_calls in OpenAI-compatible format. Callers must gate this with
    ``_xml_fallback_allowed`` — see the 2026-10-02 echo-injection note above
    ``_neutralize_control_markup``.
    """
    tool_calls = []
    # Greedy match between tags to handle nested JSON objects like {"arguments": {"key": "val"}}
    pattern = r"<tool_call>\s*(.*?)\s*</tool_call>"
    matches = re.findall(pattern, content, re.DOTALL)

    for i, match in enumerate(matches):
        try:
            parsed = json.loads(match)
            tool_name = parsed.get("name", "") if isinstance(parsed, dict) else None
            if not isinstance(tool_name, str):
                # Not a call object, or a name that isn't text: model-shaped
                # markup that would raise further down (and a loop error sends
                # the turn, writes already run included, to the fallback model).
                logger.warning("[UNIFIED] Skipping malformed XML tool call (%s)", type(parsed).__name__)
                continue
            arguments = parsed.get("arguments", {})
            if isinstance(arguments, dict):
                arguments = json.dumps(arguments)
            elif not isinstance(arguments, str):
                arguments = "{}"

            tool_calls.append(
                {
                    "id": f"call_{i}",
                    "type": "function",
                    "function": {"name": tool_name, "arguments": arguments},
                }
            )
        except (ValueError, RecursionError) as e:  # ValueError covers JSONDecodeError
            logger.warning("[UNIFIED] Failed to parse XML tool call: %s", type(e).__name__)
            continue

    return tool_calls


# ---------------------------------------------------------------------------
# Selfcare safety net — auto-log if model skips the tool call
# ---------------------------------------------------------------------------

_MEAL_PATTERNS = re.compile(
    r"\b(i\s+ate|i\s+had|i\s+just\s+ate|i\s+just\s+had|had\s+breakfast|had\s+lunch|had\s+dinner|"
    r"had\s+a\s+snack|grabbed\s+a\s+snack|had\s+some\s+food|ate\s+breakfast|ate\s+lunch|ate\s+dinner|"
    r"i\s+ate\s+\w+|just\s+had\s+a\s+sandwich|had\s+a\s+meal|i\s+already\s+ate|already\s+had\s+breakfast|"
    r"already\s+had\s+lunch|already\s+had\s+dinner)\b",
    re.IGNORECASE,
)
_MED_PATTERNS = re.compile(
    r"\b(i\s+took\s+my\s+meds|took\s+my\s+medication|i\s+took\s+it|yes\s+i\s+took\s+it|"
    r"already\s+took\s+it|took\s+my\s+vyvanse|took\s+my\s+adderall|took\s+my\s+wellbutrin|"
    r"i\s+took\s+the\s+meds|meds\s+taken|took\s+meds)\b",
    re.IGNORECASE,
)
_WATER_PATTERNS = re.compile(
    r"\b(drank\s+water|had\s+water|i\s+drank|staying\s+hydrated|just\s+had\s+water|"
    r"had\s+some\s+water|drinking\s+water)\b",
    re.IGNORECASE,
)
_MOVEMENT_PATTERNS = re.compile(
    r"\b(went\s+for\s+a\s+walk|took\s+a\s+walk|i\s+walked|just\s+walked|"
    r"did\s+some\s+exercise|went\s+for\s+a\s+run|i\s+stretched|did\s+yoga)\b",
    re.IGNORECASE,
)


# Vision output that cloud_brain._process_vision appends to a photo turn.
# It describes the photo (text read off a letter, a screen...) — never the
# user's own words, so it must not drive intent routing or selfcare logging.
_IMAGE_ANALYSIS_RE = PHOTO_BLOCK_RE


def _text_parts(content: list) -> str:
    return " ".join(
        p.get("text", "")
        for p in content
        if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
    ).strip()


def _last_user_index(messages: list) -> Optional[int]:
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, list):
            return i
        if isinstance(content, str):
            # Skip chat-UI auto-generated prompts (tags, follow-ups, titles —
            # the "### Task:" format Open WebUI used before it was retired)
            if content.startswith("### Task:"):
                continue
            return i
    return None


def _last_user_text(messages: list) -> str:
    """Extract the last user message's own text.

    A multi-part turn (photo + optional text) yields its text parts — possibly
    "" for a photo-only turn — and never falls back to an older turn: that
    re-ran the previous message's fast-path device command on a photo send.
    """
    i = _last_user_index(messages)
    if i is None:
        return ""
    content = messages[i]["content"]
    if isinstance(content, list):
        return _text_parts(content)
    return _IMAGE_ANALYSIS_RE.sub("", content).strip()


def _last_user_turn_has_photo(messages: list) -> bool:
    i = _last_user_index(messages)
    if i is None:
        return False
    content = messages[i]["content"]
    if isinstance(content, list):
        return any(isinstance(p, dict) and p.get("type") == "image_url" for p in content)
    return bool(_IMAGE_ANALYSIS_RE.search(content))


def _photo_texts(messages: list) -> List[str]:
    """The photo analyses in the user messages the model reads: someone
    else's words (a note, a screenshot) inside the user's turns."""
    texts: List[str] = []
    for msg in messages:
        content = msg.get("content") if msg.get("role") == "user" else None
        text = _text_parts(content) if isinstance(content, list) else content
        match = _IMAGE_ANALYSIS_RE.search(text) if isinstance(text, str) else None
        if match:
            texts.append(match.group(0))
    return texts


def _assistant_text_before_last_user(messages: list) -> str:
    """Text of the assistant message right before the last user message, or
    "" — what a bare "yes" is answering (the last item of
    ``_assistant_texts_before_last_user``)."""
    run = _assistant_texts_before_last_user(messages)
    return run[-1] if run else ""


def _assistant_texts_before_last_user(messages: list) -> List[str]:
    """Texts of the assistant messages between the previous user message and
    the last one, oldest first — what the user is replying to. The dashboard
    resends announcements as assistant turns, several in a row when the user
    didn't answer in between."""
    i = _last_user_index(messages)
    if not i:
        return []
    run: List[str] = []
    for msg in reversed(messages[:i]):
        if msg.get("role") != "assistant":
            break
        run.append(_assistant_text(msg))
    run.reverse()
    return run


def _assistant_text(msg: dict) -> str:
    content = msg.get("content")
    if isinstance(content, list):
        return _text_parts(content)
    return content if isinstance(content, str) else ""


def _assistant_texts_before_run(messages: list) -> List[str]:
    """Texts of the assistant messages before the run
    ``_assistant_texts_before_last_user`` returns, oldest first: the earlier
    history the model still reads."""
    i = _last_user_index(messages)
    if not i:
        return []
    j = i
    while j > 0 and messages[j - 1].get("role") == "assistant":
        j -= 1
    return [_assistant_text(m) for m in messages[:j] if m.get("role") == "assistant"]


def _detect_selfcare_action(text: str) -> dict | None:
    """Detect selfcare actions from user text. Returns tool args or None."""
    if not text:
        return None
    if _MEAL_PATTERNS.search(text):
        return {"action": "meal", "detail": "meal (auto-detected)"}
    if _MED_PATTERNS.search(text):
        return {"action": "medication", "detail": "medication (auto-detected)"}
    if _WATER_PATTERNS.search(text):
        return {"action": "water"}
    if _MOVEMENT_PATTERNS.search(text):
        return {"action": "movement"}
    return None


async def run_unified_tool_loop(
    messages: List[Dict],
    system_prompt: str,
    tools: List[Dict],
    model_url: str,
    model_name: str,
    http_client,
    max_rounds: int = MAX_TOOL_ROUNDS,
    label: str = "UNIFIED",
    is_voice: bool = False,
    on_delta=None,
) -> str:
    """
    Unified agentic tool loop with native function calling.

    Uses tool_choice="auto" for native OpenAI-compatible tool calling.
    Falls back to XML <tool_call> parsing if the model doesn't return
    structured tool_calls (backward compat for older models).

    Args:
        messages: Conversation messages.
        system_prompt: System prompt (unified: personality + tool instructions).
        tools: Tool definitions (all tools, not just ask_orchestrator).
        model_url: LLM endpoint URL.
        model_name: Model name/identifier.
        http_client: Not used directly (call_model resolves backend).
        max_rounds: Maximum tool execution rounds.
        label: Log label.
        on_delta: Optional async callback awaited with gate-safe text as the
            model generates it (real streaming). Rounds fall back to buffered
            call_model when the backend can't stream or a stream dies before
            anything was emitted. The return value stays the canonical final
            text either way.

    Returns:
        Final text response from the model.
    """
    # Import here to avoid circular import (tool_handlers imports shared)
    from orchestrator.orchestrator import call_model
    from orchestrator.tool_handlers import execute_tool

    stream_backend = None
    if on_delta is not None:
        try:
            from orchestrator.orchestrator import get_stream_capable_backend

            stream_backend = get_stream_capable_backend(model_url, model_name)
        except Exception as e:
            logger.warning("[%s] Stream backend resolution failed: %s at %s", label, exc_brief(e), exc_where(e))
        if stream_backend is None:
            logger.info("[%s] Backend not stream-capable — buffered rounds", label)
            CHAT_STREAM_OUTCOME.labels(outcome="not_stream_capable").inc()

    # Total gate-safe chars relayed to the client so far. Later rounds insert
    # a paragraph break before their first emission so multi-round answers
    # ("let me check… <tools run> …here's the answer") read as one message.
    emitted_total = 0
    # The same text as the client got it, for the reply fingerprints below
    # (StreamGate and clean_response differ at the edges).
    emitted_parts: List[str] = []
    # tool_intent's strict flag for content this turn and its refusal count
    # (set below, before any round runs; read by _remember_reply).
    write_untrusted = False
    tool_blocks = 0

    def _make_emitter():
        state = {"sep": emitted_total > 0}

        async def _emit(text: str):
            nonlocal emitted_total
            if state["sep"]:
                state["sep"] = False
                emitted_total += 2
                emitted_parts.append("\n\n")
                await on_delta("\n\n")
            emitted_total += len(text)
            emitted_parts.append(text)
            await on_delta(text)

        return _emit

    def _remember_reply(text: str, *, canned: bool = False) -> str:
        """Fingerprint the reply as returned and as streamed, for tool_intent:
        every reply (what the model wrote never counts as a reminder an ack
        answers), and as a strict reply when the turn read outside content (a
        tool result outside tool_intent's trusted list, or a photo): it may
        relay it, so the turn that answers it is strict too (prior_reply).
        Also when the gate refused a call this turn: the reply asks the user,
        and the yes that answers it must be judged (a yes to Jess's question
        about that change), not run unjudged because the text that steered
        the model is now two replies back. A canned string counts only with
        model text streamed before it."""
        shown = "".join(emitted_parts)
        texts = {shown, "" if canned else text}
        if canned and shown == text:
            texts = set()
        try:
            for t in texts:
                if t:
                    tool_intent.remember_reply(t, strict=write_untrusted or tool_blocks > 0)
        except Exception as e:  # noqa: BLE001 — a gate bug must not eat the answer
            logger.error("[%s] Reply fingerprint failed (%s)", label, type(e).__name__)
        return text

    async def _finalize(text: str, *, already_streamed: bool, canned: bool = False) -> str:
        """Return the final text, emitting it first if it never went through
        the stream (buffered-fallback rounds, error apologies, max-rounds).
        ``canned``: the loop's own fixed words, not the model's."""
        if on_delta is not None and not already_streamed and text:
            try:
                await _make_emitter()(text)
            except Exception as e:  # noqa: BLE001 — emission must not eat the answer
                logger.warning("[%s] Final emit failed: %s at %s", label, exc_brief(e), exc_where(e))
        return _remember_reply(text, canned=canned)

    async def _overflowed(error: Optional[BaseException] = None) -> str:
        """The chat no longer fits the context window: say so, since the model
        can't. ``error``: the server's refusal (None = it had no room left to
        answer in, already recorded)."""
        CONTEXT_OVERFLOWS.inc()
        logger.warning("[%s] Chat no longer fits the context window", label)
        if error is not None and on_primary:
            context_usage.record_overflow(error, is_voice=is_voice)
        text = context_usage.OVERFLOW_REPLY_AFTER_TOOLS if executed_calls else context_usage.OVERFLOW_REPLY
        return await _finalize(text, already_streamed=False, canned=True)

    async def _forced_final(instruction: str, fallback: str) -> str:
        """One tool-less model call for the closing words: the model only
        repeated calls, or kept trying device calls the user didn't ask for."""
        last = messages[-1] if messages else {}
        if last.get("role") == "user" and isinstance(last.get("content"), str):
            # XML fallback: the results already sit in a user turn — no second one in a row.
            last["content"] = f"{last['content']}\n\n{instruction}"
        else:
            messages.append({"role": "user", "content": instruction})
        _final_t0 = time.time()
        try:
            final_resp = await call_model(
                model_url,
                model_name,
                messages,
                system=system_prompt,
                timeout=120,  # same budget as a normal round (single llama slot)
                extra_body=voice_extra,  # voice turns stay short and fast
            )
            LLM_CALL_COUNT.labels(model=model_name, purpose="unified_final").inc()
            LLM_CALL_LATENCY.labels(model=model_name, purpose="unified_final").observe(time.time() - _final_t0)
            if on_primary:
                context_usage.record(final_resp.get("usage"), is_voice=is_voice)
            final_content = final_resp.get("choices", [{}])[0].get("message", {}).get("content", "")
            return await _finalize(clean_response(final_content), already_streamed=False)
        except Exception as e:
            LLM_CALL_ERRORS.labels(model=model_name, error_type=type(e).__name__).inc()
            if context_usage.overflow_from_error(e):
                return await _overflowed(e)
            logger.error("[%s] Final response failed: %s at %s", label, exc_brief(e), exc_where(e))
            return await _finalize(fallback, already_streamed=False, canned=True)

    # Voice mode: reduce max_tokens for shorter responses (faster TTS) and
    # disable thinking. Added for Qwen3.6 on vLLM (2026-04), whose default
    # thinking ate the whole 1024-token budget; on the Qwen3.8 brain it still
    # pays: first spoken word ~0.16 s vs ~0.77 s with reasoning_effort=low.
    # Caveat (2026-10-14): with thinking off the Qwen3.8 template pre-fills an
    # empty <think></think> and the model sometimes ends its turn at once —
    # 7/8 times when the history held an empty assistant turn. cloud_brain
    # drops those turns, and an empty round is retried once WITH thinking
    # (see EMPTY_REPLY_TOTAL below), so the fast path never leaves a blank reply.
    # VOICE_THINKING_ENABLED keeps thinking on for voice turns, for brains that
    # act unasked without it: Qwen3.8-Flash-Next turned devices off on a voice
    # "tell me a fun fact" 4/8 times with thinking off, 0/33 with it on
    # (first spoken token ~0.40 s vs ~0.13 s). Default off keeps the 27B as is.
    # Reasoning tokens count against max_tokens on llama.cpp, so thinking-on
    # voice turns get 2048: reply length is held by the voice prompt, and the
    # 1024 cap was sized for thinking off.
    voice_extra = None
    if is_voice:
        voice_thinking = shared.VOICE_THINKING_ENABLED
        voice_max_tokens = 2048 if voice_thinking else 1024
        voice_extra = {"max_tokens": voice_max_tokens}
        if not voice_thinking:
            voice_extra["chat_template_kwargs"] = thinking_off_kwargs()
        logger.info(
            "[%s] Voice mode: max_tokens=%d, thinking=%s", label, voice_max_tokens, "on" if voice_thinking else "off"
        )
    empty_retry_done = False
    retry_text_only = False  # the retry follows tool execution: words only, no new actions

    # Build allowlist of valid tool names from the tools passed in
    valid_tool_names = {t["function"]["name"] for t in tools if "function" in t}

    executed_calls = set()

    # The context meter follows the primary brain only: a fallback model has
    # its own window. Matched as "is the primary", not "isn't the fallback":
    # an install may point both at the same server and model (Jupiter does).
    on_primary = model_url == shared.MODEL_URL and model_name == shared.MODEL_NAME

    # The user's own words this turn, read before the loop appends its own
    # "respond naturally" user turns: every round's home_assistant calls are
    # judged against them (ha_intent — "did the user actually ask?").
    turn_user_text = _last_user_text(messages)
    turn_assistant_run = _assistant_texts_before_last_user(messages)
    turn_assistant_before = _assistant_text_before_last_user(messages)
    ha_assessment: Optional[Assessment] = None  # assessed on the turn's first home_assistant call
    # Someone else's text is already in play: a tool returning it ran this
    # turn, or the user's message carries a photo (its analysis is untrusted).
    # The HA gate judges this turn only (ha_intent docstring); the write gate
    # below also counts an earlier photo a client resent.
    untrusted_seen = _last_user_turn_has_photo(messages)
    photo_texts = _photo_texts(messages)
    ha_blocks = 0
    # Other write tools after untrusted content, and look_it_up URLs
    # (tool_intent): judged against the same user words, worked out lazily.
    # Its own strict flag for content this turn (a photo, or a tool outside
    # its slightly longer trusted list), the earlier text that makes the turn
    # strict (an announcement, a reply that relayed outside text — worked out
    # on the turn's first gated call: None = not yet, "" = none), and the
    # first of these causes, named in its refusal log.
    tool_turn = tool_intent.TurnIntent(
        turn_user_text, turn_assistant_before, turn_assistant_run, _assistant_texts_before_run(messages)
    )
    for photo in photo_texts:
        tool_turn.note_outside_text(photo)
    # A photo in an earlier user turn (an API client resending its image
    # history, Telegram's rolling window) is as much in play as this turn's:
    # the model reads both (pentest 2026-12-08: two turns on, a bare "go
    # ahead" was never judged). It grants no ack.
    write_untrusted = untrusted_seen or bool(photo_texts)
    earlier_trigger: Optional[str] = None
    write_trigger = "photo" if untrusted_seen else "earlier_photo" if write_untrusted else "-"
    tool_blocks = 0
    blocked_rounds = 0

    # Iteration budget, separate from max_rounds: the empty-reply retry adds a
    # round instead of consuming one (an empty LAST round must not fall into
    # the "Hit max tool rounds" apology). Rounds after a terminal tool are NOT
    # capped: the model is told not to call more tools, and a hard cap would
    # turn a legitimate follow-up action ("set a reminder, then turn off the
    # lights") into the apology. max_rounds still bounds the whole loop.
    round_limit = max_rounds
    round_num = -1
    while True:
        round_num += 1
        if round_num >= round_limit:
            break
        logger.info("[%s] Round %d/%d", label, round_num + 1, round_limit)

        # Sized before the call: the loop appends to `messages` afterwards.
        sent_chars = context_usage.prompt_chars(system_prompt, tools, messages) if on_primary else 0
        _llm_t0 = time.time()
        llm_resp = None
        if stream_backend is not None:
            sr = await _stream_model_round(
                stream_backend,
                messages,
                system_prompt,
                tools,
                "auto",
                120,
                voice_extra,
                _make_emitter(),
                label,
            )
            LLM_CALL_COUNT.labels(model=model_name, purpose="unified_loop").inc()
            LLM_CALL_LATENCY.labels(model=model_name, purpose="unified_loop").observe(time.time() - _llm_t0)
            if sr["error"] is not None and sr["emitted"] == 0 and context_usage.overflow_from_error(sr["error"]):
                # A buffered retry would be refused the same way.
                LLM_CALL_ERRORS.labels(model=model_name, error_type=type(sr["error"]).__name__).inc()
                return await _overflowed(sr["error"])
            elif sr["error"] is not None and sr["emitted"] == 0:
                # Clean failure before anything reached the client — a
                # buffered retry below is safe and can't double-send text.
                LLM_CALL_ERRORS.labels(model=model_name, error_type=type(sr["error"]).__name__).inc()
                CHAT_STREAM_OUTCOME.labels(outcome="pre_emission_retry").inc()
                logger.warning("[%s] Streamed round failed pre-emission (%s) — buffered retry", label, sr["error"])
            elif sr["error"] is not None:
                # Partial answer is already on the client's screen; retrying
                # would duplicate it. End the turn with what got through.
                LLM_CALL_ERRORS.labels(model=model_name, error_type=type(sr["error"]).__name__).inc()
                CHAT_STREAM_OUTCOME.labels(outcome="died_mid_emission").inc()
                TOOL_ROUNDS.observe(round_num + 1)
                logger.error("[%s] Stream died mid-answer — returning partial (%d chars)", label, sr["emitted"])
                return _remember_reply(clean_response(sr["content"]))
            else:
                # finish_reason is carried through so the TOOL_CALL_SOURCE
                # classification below can log it — a dropped call shows up as
                # finish_reason="stop" with an empty tool_calls array, and that
                # pairing is the fingerprint of the vLLM<0.20.0 parser bug.
                llm_resp = {
                    "choices": [
                        {
                            "message": {
                                "content": sr["content"],
                                "tool_calls": sr["tool_calls"] or None,
                                # The streaming path never carries reasoning TEXT
                                # (it is accumulated and discarded in
                                # _stream_model_round). Without this boolean the
                                # "dropped" classification below could never fire
                                # on the streaming path — i.e. on the default,
                                # primary interactive path — and the counter would
                                # read a reassuring zero exactly where the bug is
                                # most likely to be occurring.
                                "_reasoning_has_tool_marker": sr["reasoning_has_tool_marker"],
                            },
                            "finish_reason": sr["finish_reason"],
                        }
                    ],
                    "usage": sr["usage"],
                }
                logger.info(
                    "[%s] LLM probe (stream): prompt_toks=%s completion_toks=%s raw_len=%d reasoning_len=%d emitted=%d tool_calls=%d finish=%s elapsed=%.2fs",
                    label,
                    (sr["usage"] or {}).get("prompt_tokens"),
                    (sr["usage"] or {}).get("completion_tokens"),
                    len(sr["content"]),
                    sr["reasoning_len"],
                    sr["emitted"],
                    len(sr["tool_calls"]),
                    sr["finish_reason"],
                    time.time() - _llm_t0,
                )

        streamed_this_round = llm_resp is not None

        if llm_resp is None:
            try:
                llm_resp = await call_model(
                    model_url,
                    model_name,
                    messages,
                    system=system_prompt,
                    tools=tools,
                    tool_choice="auto",
                    timeout=120,
                    extra_body=voice_extra,
                )
                LLM_CALL_COUNT.labels(model=model_name, purpose="unified_loop").inc()
                LLM_CALL_LATENCY.labels(model=model_name, purpose="unified_loop").observe(time.time() - _llm_t0)
            except Exception as e:
                LLM_CALL_ERRORS.labels(model=model_name, error_type=type(e).__name__).inc()
                if context_usage.overflow_from_error(e):
                    return await _overflowed(e)
                logger.error("[%s] Call failed: %s at %s", label, exc_brief(e), exc_where(e))
                return await _finalize(
                    "Sorry, I couldn't complete that action. Please try again.", already_streamed=False, canned=True
                )

            choice = llm_resp.get("choices", [{}])[0]
            _message_probe = choice.get("message", {})
            _content_probe = _message_probe.get("content") or ""

            # Per-call LLM telemetry: prompt/completion tokens, think-tag
            # presence, wall-clock latency. Kept as an INFO log (not just
            # metrics) so you can correlate a specific turn's token load with
            # its latency in Loki.
            _usage = llm_resp.get("usage") or {}
            _has_think = "<think>" in _content_probe
            logger.info(
                "[%s] LLM probe: prompt_toks=%s completion_toks=%s raw_len=%d has_think=%s finish=%s elapsed=%.2fs",
                label,
                _usage.get("prompt_tokens"),
                _usage.get("completion_tokens"),
                len(_content_probe),
                _has_think,
                (llm_resp.get("choices") or [{}])[0].get("finish_reason"),
                time.time() - _llm_t0,
            )

        if on_primary:
            context_usage.record(llm_resp.get("usage"), sent_chars, is_voice=is_voice)

        choice = llm_resp.get("choices", [{}])[0]
        message = choice.get("message", {})
        tool_calls = message.get("tool_calls") or []
        content = message.get("content") or ""
        _had_native = bool(tool_calls)

        # Fallback: parse XML <tool_call> tags if no native tool_calls.
        # Gated: the fallback is a legacy path (llama.cpp --jinja and vLLM both
        # return native tool_calls), and parsing tags out of ordinary prose is
        # how quoted untrusted content became real tool calls. Only honour it
        # when the reply is essentially *just* tool-call blocks and the model
        # finished cleanly (a length-truncated echo of a snippet is not a call).
        if not tool_calls and content:
            if _xml_fallback_allowed(content, choice.get("finish_reason")):
                tool_calls = parse_xml_tool_calls(content)
            elif "<tool_call>" in content:
                TOOL_CALL_SOURCE.labels(source="xml_rejected").inc()
                logger.warning(
                    "[%s] Ignoring <tool_call> markup embedded in prose (finish_reason=%s, %d chars) — "
                    "treated as quoted content, not a call",
                    label,
                    choice.get("finish_reason"),
                    len(content),
                )

        # Classify how the call arrived — see TOOL_CALL_SOURCE in metrics.py for
        # the vLLM 0.19.1 / PR #35687 defect this measures. Wrapped defensively:
        # this is diagnostics, and it must never be able to break a chat turn.
        _dropped_call = False
        try:
            if _had_native:
                TOOL_CALL_SOURCE.labels(source="native").inc()
            elif tool_calls:
                # Recovered by the XML fallback. NOTE: this is NOT the signal for
                # the vLLM reasoning-parser bug — that failure empties `content`
                # (so the fallback never runs) and emits qwen3_coder's non-JSON
                # tag format (which parse_xml_tool_calls cannot decode). See the
                # TOOL_CALL_SOURCE comment in metrics.py. Watch `dropped` instead.
                # INFO rather than WARNING: jobs_self_audit.py scrapes 24h of
                # warn/error from Loki into a nightly Pushover digest, and a
                # recoverable, already-counted event does not belong in it.
                TOOL_CALL_SOURCE.labels(source="xml_fallback").inc()
                logger.info(
                    "[%s] Tool call recovered via XML fallback (native tool_calls was empty, "
                    "finish_reason=%s) — unexpected for qwen3_coder; worth investigating.",
                    label,
                    choice.get("finish_reason"),
                )
            else:
                # No calls at all. If a marker is still present the model tried
                # and nothing caught it — the turn ends early and the user just
                # sees the assistant give up mid-task.
                # Buffered path exposes reasoning text; the streaming path can
                # only hand us the precomputed boolean (see the synthetic dict).
                _marker = bool(
                    _TOOL_CALL_MARKER_RE.search(content)
                    or message.get("_reasoning_has_tool_marker")
                    or _TOOL_CALL_MARKER_RE.search(message.get("reasoning_content") or "")
                )
                if _marker:
                    _dropped_call = True
                    TOOL_CALL_SOURCE.labels(source="dropped").inc()
                    logger.error(
                        "[%s] Tool call SILENTLY DROPPED: <tool_call> marker present but "
                        "no call parsed (finish_reason=%s). The loop will end this turn "
                        "early. This is the vLLM<0.20.0 qwen3 reasoning-parser bug.",
                        label,
                        choice.get("finish_reason"),
                    )
                else:
                    TOOL_CALL_SOURCE.labels(source="none").inc()
        except Exception:  # pragma: no cover - diagnostics must never break chat
            # WARNING, not DEBUG: LOG_LEVEL defaults to INFO, so a DEBUG line here
            # would be invisible and a broken counter would read as a flat zero —
            # which is indistinguishable from "the bug never happens" and would be
            # used to justify skipping the vLLM upgrade.
            logger.warning("[%s] TOOL_CALL_SOURCE instrumentation failed", label, exc_info=True)

        # A retry that follows tool execution exists to get the WORDS out; it
        # must not start new actions (security review: a near-duplicate
        # reminder/HA call could otherwise run).
        if retry_text_only and tool_calls:
            logger.info("[%s] Ignoring %d tool call(s) in the post-tool empty-reply retry", label, len(tool_calls))
            tool_calls = []

        # Nothing visible because the prompt left no room to answer in: a retry
        # would end the same way.
        if (
            on_primary
            and not tool_calls
            and choice.get("finish_reason") == "length"
            and not clean_response(content).strip()
            and context_usage.is_full(llm_resp.get("usage"))
        ):
            return await _overflowed()

        # No tool calls and nothing visible: the model ended its turn
        # immediately (or only echoed the <think></think> prefill). Nothing
        # visible reached the client, so one retry is safe — with thinking
        # enabled, the robust path on Qwen3.8 (VOICE_THINKING_ENABLED: thinking
        # is already on, so the retry is a plain resample). A rejected/truncated
        # <tool_call> echo is not "empty" and isn't retried.
        if (
            not tool_calls
            and not clean_response(content).strip()
            and "<tool_call>" not in content
            and not _dropped_call  # a lost tool call is its own fault + alert, not an EOS-only reply
            and not empty_retry_done
        ):
            empty_retry_done = True
            retry_text_only = bool(executed_calls)
            round_limit += 1  # the retry gets its own round
            EMPTY_REPLY_TOTAL.labels(outcome="retried").inc()
            dropped_no_think = bool(voice_extra and "chat_template_kwargs" in voice_extra)
            if dropped_no_think:
                voice_extra = {k: v for k, v in voice_extra.items() if k != "chat_template_kwargs"}
            # INFO: counted, and normally recovered — the self-audit digest
            # (warnings+) should only see the case where the user got nothing.
            logger.info(
                "[%s] Empty reply (finish_reason=%s) — retrying once%s%s",
                label,
                choice.get("finish_reason"),
                " with thinking" if dropped_no_think else "",
                " (text only)" if retry_text_only else "",
            )
            continue

        # No tool calls — return the text response
        # Rounds the turn really used (the empty-reply retry doesn't count).
        effective_round = round_num - (1 if empty_retry_done else 0)
        if not tool_calls:
            TOOL_ROUNDS.observe(effective_round + 1)
            result = clean_response(content)
            # A dropped tool call is counted/alerted by TOOL_CALL_SOURCE{dropped}
            # (ToolCallsSilentlyDropped) — don't double-signal it as a blank reply.
            if not result.strip() and not _dropped_call:
                EMPTY_REPLY_TOTAL.labels(outcome="still_empty").inc()
                logger.warning(
                    "[%s] Empty reply after retry — user got no answer (finish_reason=%s)",
                    label,
                    choice.get("finish_reason"),
                )
            elif empty_retry_done:
                EMPTY_REPLY_TOTAL.labels(outcome="recovered").inc()
            # Length only, never the text. This used to log result[:100], which
            # shipped the first 100 characters of every assistant reply to Loki —
            # and medication names, dosages, medical detail and personal context
            # all flow through these turns. Loki retains 30 days and is scraped by
            # the self-audit job, so that was a standing copy of the user's
            # conversation in a second system. The length still gives the
            # empty-response signal that made this line useful for debugging.
            logger.info("[%s] Final response: %d chars", label, len(result))

            # Safety net: if user mentioned meals/meds/water/movement but model
            # skipped selfcare_log, call it automatically so nudges stop.
            if "selfcare_log" in valid_tool_names and effective_round == 0:
                user_text = _last_user_text(messages)
                auto_action = _detect_selfcare_action(user_text)
                if auto_action and getattr(shared, "TOOL_INTENT_GATE", "enforce") != "off":
                    # A write nobody called: on a judged turn (a photo, or
                    # earlier outside text) it goes through the gate like the
                    # model's own call, so a steered model can't log meds by
                    # calling nothing ("I took it easy" after an announcement).
                    # The detail is the net's own words, so it isn't judged.
                    # Counted as the net's (source), not a blocked turn, and
                    # the reply isn't made strict: the model asked nothing.
                    if earlier_trigger is None and not write_untrusted:
                        earlier_trigger = tool_turn.strict_trigger() or ""
                        if earlier_trigger:
                            write_trigger = earlier_trigger
                    if (write_untrusted or earlier_trigger) and tool_intent.check_call(
                        tool_turn,
                        "selfcare_log",
                        {"action": auto_action["action"]},
                        label,
                        after_untrusted=True,
                        first_block=False,
                        trigger=write_trigger,
                        ack_grant=bool(earlier_trigger) and not write_untrusted,
                        source="safety_net",
                    ):
                        auto_action = None
                if auto_action:
                    logger.info("[%s] Auto-calling selfcare_log (model skipped it): %s", label, auto_action)
                    try:
                        await execute_tool("selfcare_log", auto_action)
                    except Exception as e:
                        # Class + location only: exception text can quote the user's words or a secret.
                        logger.warning("[%s] Auto selfcare_log failed: %s at %s", label, exc_brief(e), exc_where(e))

            return await _finalize(result, already_streamed=streamed_this_round)

        # Filter out duplicate calls (already executed in a previous round OR
        # repeated within this round) and cap the batch size.
        new_tool_calls = _filter_new_tool_calls(tool_calls, executed_calls, label)

        # All calls are repeats (or unreadable) — force a final response
        if not new_tool_calls:
            messages.append({"role": "assistant", "content": content})
            if all(_call_name(tc) is None for tc in tool_calls):
                # Nothing ran: the closing words must not confirm an action.
                logger.info("[%s] No readable tool call, forcing final response", label)
                return await _forced_final(
                    "That tool call could not be read and nothing was done. Do NOT call any tools again. "
                    "Tell the user briefly that it didn't go through and ask them to try again.",
                    "Sorry, that didn't go through. Please try again.",
                )
            logger.info("[%s] All tool calls are repeats, forcing final response", label)
            return await _forced_final(
                "You already have the results above. Do NOT call any tools again. Summarize the information in a brief, natural response.",
                "I found some results but couldn't summarize them. Please try again.",
            )

        # Execute new tool calls
        logger.info("[%s] Processing %d tool call(s)", label, len(new_tool_calls))

        # Build assistant message with tool_calls for the conversation
        assistant_msg = {"role": "assistant", "content": content or None}
        # Only include tool_calls that will actually be executed (not skipped
        # duplicates or unreadable calls) to avoid dangling tool_calls with no
        # matching tool result messages. Native calls: the filtered list holds
        # the message's own call objects, in order (an id match would let a
        # dropped call that reuses a kept call's id back in).
        if message.get("tool_calls"):
            assistant_msg["tool_calls"] = list(new_tool_calls)
        messages.append(assistant_msg)

        # Parse and validate all calls first, then execute. A batch made up
        # entirely of read-only tools (e.g. check_calendar + check_email)
        # runs concurrently; any batch containing a state-mutating terminal
        # tool keeps the original strict sequential order.
        has_terminal = False
        # (call_id, tool_name, arguments, preset_result) — a preset result
        # (unknown tool, unrequested device call or write) is returned
        # without executing.
        parsed_calls: List[Tuple[str, str, Any, Optional[str]]] = []
        blocked_this_round = 0
        for tool_call in new_tool_calls:
            function = tool_call.get("function", {})
            tool_name = function.get("name", "")
            args_str = function.get("arguments", "{}")
            try:
                arguments = json.loads(args_str)
            except (ValueError, TypeError, RecursionError):  # as in _filter_new_tool_calls
                arguments = {}

            call_id = tool_call.get("id", f"call_{round_num}")

            # Validate tool name against allowlist (prevents hallucinated/injected tools)
            if tool_name not in valid_tool_names:
                # log-safe: model-emitted tool name (not user text)
                logger.warning("[%s] Rejected unknown tool call: %s", label, tool_name[:50])
                parsed_calls.append((call_id, tool_name, None, f"Unknown tool: {tool_name}"))
                continue

            call_key = (tool_name, json.dumps(arguments, sort_keys=True))
            executed_calls.add(call_key)

            # A device change the user didn't ask for is refused here, in code,
            # whatever the model (or content it read) decided. Not terminal: the
            # model gets the refusal and asks instead of "confirming" an action.
            if tool_name == "home_assistant":
                if ha_assessment is None:
                    ha_assessment = assess(turn_user_text, turn_assistant_before)
                if check_call(
                    ha_assessment, arguments, label, after_untrusted=untrusted_seen, first_block=ha_blocks == 0
                ):
                    ha_blocks += 1
                    blocked_this_round += 1
                    parsed_calls.append((call_id, tool_name, arguments, UNREQUESTED_RESULT))
                    continue
            else:
                # A write after someone else's text was read this turn runs only
                # if the user asked for that kind of change (tool_intent).
                # Earlier outside text the model still reads makes the whole
                # turn strict too, like a photo: an announcement that read out
                # someone else's text (a calendar title in the briefing) —
                # answered or not — or Jess's reply that relayed what a tool
                # read; worked out on the turn's first gated call. Then a
                # short ack right after a reminder, selfcare or plain routine
                # announcement may still make the one write it names
                # (ack_grant, TurnIntent.acknowledges).
                if (
                    not write_untrusted
                    and earlier_trigger is None
                    and tool_name in tool_intent.GATED_TOOLS
                    and getattr(shared, "TOOL_INTENT_GATE", "enforce") != "off"
                ):
                    earlier_trigger = tool_turn.strict_trigger() or ""
                    if earlier_trigger:
                        write_trigger = earlier_trigger
                refusal = tool_intent.check_call(
                    tool_turn,
                    tool_name,
                    arguments,
                    label,
                    after_untrusted=write_untrusted or bool(earlier_trigger),
                    first_block=tool_blocks == 0,
                    trigger=write_trigger,
                    ack_grant=bool(earlier_trigger) and not write_untrusted,
                )
                if refusal is not None:
                    tool_blocks += 1
                    blocked_this_round += 1
                    parsed_calls.append((call_id, tool_name, arguments, refusal))
                    continue

            parsed_calls.append((call_id, tool_name, arguments, None))

            if tool_name in TERMINAL_TOOLS:
                has_terminal = True

        async def _run_one(call_id: str, tool_name: str, arguments, preset: Optional[str]) -> tuple:
            if preset is not None:
                return (call_id, tool_name, preset)
            # Metrics are recorded inside execute_tool() — no double-counting here
            voice_token = shared.voice_turn_var.set(is_voice)
            try:
                result = await execute_tool(tool_name, arguments)
            except Exception as e:
                # Class + location, no exc_info: exception text (and a traceback's
                # last line, which repeats it) can quote the user's words or a secret.
                logger.error("[%s] Tool %s failed: %s at %s", label, tool_name, exc_brief(e), exc_where(e))
                result = f"The {tool_name} tool encountered an error. Please try again."
            finally:
                shared.voice_turn_var.reset(voice_token)
            return (call_id, tool_name, _cap_tool_result(result, tool_name))

        if len(parsed_calls) > 1 and not has_terminal:
            tool_results = list(await asyncio.gather(*[_run_one(*pc) for pc in parsed_calls]))
        else:
            tool_results = [await _run_one(*pc) for pc in parsed_calls]
        if any(pc[3] is None and pc[1] not in TRUSTED_RESULT_TOOLS for pc in parsed_calls):
            untrusted_seen = True
        # An outside result makes the rest of the turn's writes strict, and
        # a dose phrase in it (or in a photo's analysis, noted above) makes
        # the user's own dose statement cost a "yes" in later rounds: the
        # user may have typed back a subject they saw elsewhere.
        for pc, (_cid, _name, result) in zip(parsed_calls, tool_results, strict=True):
            if pc[3] is None and pc[1] not in tool_intent.TRUSTED_RESULT_TOOLS:
                tool_turn.note_outside_text(result)
                if not write_untrusted:
                    write_untrusted = True
                    if not earlier_trigger:
                        write_trigger = pc[1]

        # Add tool results to conversation
        # Use proper tool role messages if the model sent native tool_calls
        if message.get("tool_calls"):
            for call_id, _tool_name, result in tool_results:
                # result is already a str (capped by _cap_tool_result above)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": result,
                    }
                )
        else:
            # XML fallback: add results as user message (like nemotron_loop)
            results_text = "\n".join(f"[{name}] {result}" for _, name, result in tool_results)
            done = (
                "Calls marked executed: false did NOT happen. Summarize what happened in a brief, natural response."
                if blocked_this_round
                else "The action is complete. Summarize the result in a brief, natural response."
            )
            messages.append(
                {
                    "role": "user",
                    "content": f"<tool_response>\n{results_text}\n</tool_response>\n\n{done} Do NOT call any more tools.",
                }
            )

        # Every call this round was refused (a device call or a write nobody
        # asked for), and not for the first time: the model keeps trying
        # instead of asking. End the turn with words (without tools) rather
        # than burning rounds into the "ran into some complexity" apology.
        if blocked_this_round and blocked_this_round == len(parsed_calls):
            blocked_rounds += 1
            if blocked_rounds >= 2:
                logger.info("[%s] Calls refused in %d rounds, forcing final response", label, blocked_rounds)
                if tool_blocks == 0:
                    instruction = (
                        "Nothing was changed on any device: the user didn't ask for that. Do NOT call any tools. "
                        "Reply to the user's message; if a device change would help, ask first and name the device."
                    )
                else:
                    instruction = (
                        "Nothing was saved or changed: the user didn't ask for that. Do NOT call any tools. "
                        "Reply to the user's message; if a change would help, ask first and name it."
                    )
                return await _forced_final(instruction, "Sorry, I couldn't finish that. Please try again.")

        # For terminal tools, allow one final round for natural language response
        # but prevent further tool calls
        if has_terminal:
            logger.info("[%s] Terminal tool executed, allowing final response round", label)
            # Add instruction to respond naturally without more tool calls
            if message.get("tool_calls"):
                done = (
                    "The tool calls above have run, except any marked executed: false, which did NOT happen."
                    if blocked_this_round
                    else "The action(s) above are complete."
                )
                messages.append(
                    {
                        "role": "user",
                        "content": f"{done} Now respond naturally to the user's full request. Do NOT call any more tools.",
                    }
                )

    # Hit max rounds
    TOOL_ROUNDS.observe(round_limit)
    logger.warning("[%s] Hit max tool rounds (%d)", label, round_limit)
    return await _finalize(
        "I tried to complete that but ran into some complexity. Please try a simpler request.",
        already_streamed=False,
        canned=True,
    )
