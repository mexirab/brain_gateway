"""How full the brain's context window is: the meter behind the dashboard card,
Jess's own reading, and her "this chat is getting long" warning.

The model keeps nothing between turns: every request resends the system prompt,
the tool schemas and the whole chat. A long chat therefore grows until the
server refuses it (llama-server: HTTP 400 ``exceed_context_size_error``).

* **Measured** (:func:`record`): ``usage`` from the primary model after each
  round of a chat turn, tool results included. :func:`snapshot` is the last
  one, for ``GET /api/context``. In memory only: empty after a restart. It is
  the last turn on ANY channel, so a short voice command replaces the reading of
  a long dashboard chat.
* **Estimated** (:func:`prompt_note`): the turn about to be sent, from its
  characters and the last measured tokens-per-character. It is about THIS chat,
  so it is what Jess reads and what decides whether she warns.

The window size comes from ``BRAIN_CONTEXT_WINDOW``, else from the primary
server's own ``/v1/models`` reply (:func:`note_models_response`, on every health
probe). Unknown window = no percentage and no warning, never a guess.

Only sizes live here, never text. Background brain calls and the fallback model
are not counted.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any, Dict, List, Optional

from orchestrator import shared
from orchestrator.config import settings
from orchestrator.metrics import CONTEXT_USED_TOKENS, CONTEXT_WINDOW_TOKENS

logger = logging.getLogger(__name__)

# From here on replies may start to fail; CONTEXT_WARN_PCT (config) comes first.
CRITICAL_PCT = 90

# Tokens per prompt character until the first measured turn (live: ~0.25).
# Smoothed: it is shared by all chats, so one unusually dense turn (numbers,
# emoji) must not set off a warning in the next chat.
_DEFAULT_RATIO = 0.25
_MIN_RATIO, _MAX_RATIO = 0.15, 0.6
_RATIO_WEIGHT = 0.3  # of the newest measurement

# From here on there is no room left to answer in.
_FULL_PCT = 98

_detected_window: Optional[int] = None
_ratio: float = _DEFAULT_RATIO
_last: Optional[Dict[str, Any]] = None


def _positive_int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def note_models_response(payload: Any) -> None:
    """Learn the window from a ``/v1/models`` reply: llama.cpp says
    ``meta.n_ctx``, vLLM ``max_model_len``. (``n_ctx_train`` is what the model
    could do, not what the server runs.) Anything else is ignored."""
    global _detected_window
    try:
        models = payload["data"]
        # Several models listed: only ours says anything about our window.
        model = models[0] if len(models) == 1 else next(m for m in models if m.get("id") == shared.MODEL_NAME)
        found = _positive_int((model.get("meta") or {}).get("n_ctx")) or _positive_int(model.get("max_model_len"))
    except (KeyError, StopIteration, TypeError, AttributeError):
        return
    if found and found != _detected_window:
        logger.info("[CONTEXT] Brain context window: %d tokens", found)
        _detected_window = found
    CONTEXT_WINDOW_TOKENS.set(window() or 0)


def window() -> Optional[int]:
    return settings.brain_context_window or _detected_window


def warn_pct() -> int:
    return min(settings.context_warn_pct, CRITICAL_PCT)


def _level(pct: Optional[float]) -> str:
    if pct is None:
        return "unknown"
    if pct >= CRITICAL_PCT:
        return "critical"
    return "warning" if pct >= warn_pct() else "ok"


def prompt_chars(system: str, tools: Optional[List[Dict]], messages: List[Dict]) -> int:
    return (
        len(system or "")
        + (len(json.dumps(tools, ensure_ascii=False)) if tools else 0)
        + sum(len(json.dumps(m, ensure_ascii=False, default=str)) for m in messages)
    )


def record(usage: Any, chars: int = 0, *, is_voice: bool = False) -> None:
    """Store one measured round of the primary model. Never raises: a meter
    must not break a chat turn."""
    global _last, _ratio
    prompt = _positive_int(usage.get("prompt_tokens")) if isinstance(usage, dict) else None
    if prompt is None:
        return
    used = prompt + (_positive_int(usage.get("completion_tokens")) or 0)
    if chars > 0:
        measured = min(_MAX_RATIO, max(_MIN_RATIO, prompt / chars))
        _ratio += _RATIO_WEIGHT * (measured - _ratio)
    _last = {"used": used, "is_voice": is_voice, "at": datetime.now(UTC).isoformat()}
    CONTEXT_USED_TOKENS.set(used)
    CONTEXT_WINDOW_TOKENS.set(window() or 0)


def is_full(usage: Any) -> bool:
    """True when this round's prompt + reply used up the whole window."""
    size = window()
    if not size or not isinstance(usage, dict):
        return False
    used = (_positive_int(usage.get("prompt_tokens")) or 0) + (_positive_int(usage.get("completion_tokens")) or 0)
    return 100 * used / size >= _FULL_PCT


def snapshot() -> Dict[str, Any]:
    """The last measured turn, for the dashboard card."""
    size = window()
    used = _last["used"] if _last else None
    pct = round(100 * used / size, 1) if used is not None and size else None
    return {
        "used_tokens": used,
        "window_tokens": size,
        "percent": pct,
        "level": _level(pct),
        "warn_percent": warn_pct(),
        "critical_percent": CRITICAL_PCT,
        "is_voice": _last["is_voice"] if _last else None,
        "measured_at": _last["at"] if _last else None,
    }


def prompt_note(system: str, tools: Optional[List[Dict]], messages: List[Dict]) -> str:
    """The line telling Jess how full THIS chat is, plus the order to warn the
    user once it is nearly full. Goes at the end of the per-turn context.

    The warning OPENS the reply: ha_intent / tool_intent take a bare "yes" only
    when the reply it answers ends with Jess's own question, so a warning at the
    end would make every "want me to turn it off?" unanswerable.

    It says outright that this IS her counter and beats what she said earlier:
    in a chat that already held "I have no counter I can read", the live brain
    believed the chat over a plainer line and denied having one (2026-12-22)."""
    size = window()
    if not size:
        return ""
    pct = 100 * prompt_chars(system, tools, messages) * _ratio / size
    level = _level(pct)
    shown = min(100, max(5, 5 * round(pct / 5)))  # an estimate: no false precision
    step = 1000 if size >= 32_000 else 100 if size >= 2_000 else 10
    tokens = min(size, step * round(size * shown / 100 / step))
    note = (
        f"\n\n[CONTEXT SPACE] Your live context counter, updated every turn: this chat fills about {shown}% of your "
        f"context window, about {tokens:,} of {size:,} tokens."
    )
    if_asked = (
        " If the user asks how full the chat is, give these numbers, even if you said earlier in this chat that you "
        "have no counter or gave another figure."
    )
    # A window so small that Jess's own instructions nearly fill it: a new chat
    # would be just as full, so suggesting one helps nobody.
    if level == "ok" or _level(100 * prompt_chars(system, tools, []) * _ratio / size) != "ok":
        return note + if_asked + " Otherwise don't mention it."
    # The order goes before if_asked, and names what counts as already said:
    # the other way round the live brain mostly skipped the warning.
    if level == "warning":
        note += (
            " Start your reply with one short sentence: this chat is getting long, so it's a good idea to start a new "
            "one soon. Then answer as usual. Skip that sentence only if one of your earlier replies already suggested "
            "starting a new chat."
        )
    else:
        note += (
            " It is almost full and replies will soon fail. Start your reply with one short sentence "
            "telling the user to start a new chat now. Then answer as usual."
        )
    return note + if_asked


OVERFLOW_REPLY = (
    "This chat has grown past what I can hold at once, so I couldn't answer that. Start a new chat and ask me again."
)
# A tool already ran this turn: asking again could, say, set a second reminder.
OVERFLOW_REPLY_AFTER_TOOLS = (
    "This chat has grown past what I can hold at once, so I couldn't finish. I may have already done part of what "
    "you asked, so check before you ask again in a new chat."
)


def overflow_from_error(error: BaseException) -> bool:
    """True when the model server refused the request because the prompt is
    larger than its window (llama.cpp's error type, vLLM's / OpenAI's wording)."""
    response = getattr(error, "response", None)
    if getattr(response, "status_code", None) != 400:
        return False
    try:
        text = response.text
    except Exception:  # noqa: BLE001 — a streamed body that was never read
        return False
    return any(
        mark in text for mark in ("exceed_context_size_error", "maximum context length", "context_length_exceeded")
    )


def record_overflow(error: BaseException, *, is_voice: bool = False) -> None:
    """Show the refused size on the card when the server said it (llama.cpp's
    ``n_prompt_tokens``)."""
    try:
        size = error.response.json()["error"]["n_prompt_tokens"]  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 — other servers don't say
        return
    record({"prompt_tokens": size}, is_voice=is_voice)
