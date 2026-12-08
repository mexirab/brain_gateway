"""
Tool registry for Brain Gateway.

Provides a decorator-based registration system and a unified execute_tool()
function that replaces the if-elif chain in tool_handlers.py.

Usage:
    from orchestrator.tool_registry import register_tool, execute_tool

    @register_tool("my_tool")
    async def handle_my_tool(arguments: dict) -> str:
        return "result"

    result = await execute_tool("my_tool", {"key": "value"})
"""

import logging
import time
from typing import Any, Callable, Dict, List

from orchestrator.metrics import TOOL_CALL_COUNT, TOOL_CALL_ERRORS, TOOL_CALL_LATENCY
from orchestrator.redaction import redact_secrets

logger = logging.getLogger(__name__)

# Module-level registry: tool_name -> handler function
_registry: Dict[str, Callable] = {}


def register_tool(name: str):
    """
    Decorator to register a tool handler.

    The handler must accept a single `arguments: dict` parameter and return a string.
    It can be sync or async — execute_tool handles both.

    Example:
        @register_tool("search_memory")
        async def handle_search_memory(arguments: dict) -> str:
            query = arguments.get("query", "")
            return do_search(query)
    """

    def decorator(func: Callable) -> Callable:
        if name in _registry:
            # log-safe: tool name
            logger.warning("[TOOL_REGISTRY] Overwriting existing handler for '%s'", name)
        _registry[name] = func
        # Create the per-tool series at 0: increase()/rate() can't see a
        # series' first sample, so HighToolErrorRate would miss the first
        # failure of each tool after every restart.
        TOOL_CALL_COUNT.labels(tool=name)
        TOOL_CALL_ERRORS.labels(tool=name)
        return func

    return decorator


async def execute_tool(tool_name: str, arguments: Dict[str, Any]) -> str:
    """
    Execute a registered tool by name.

    Wraps every call with:
    - TOOL_CALL_COUNT increment
    - TOOL_CALL_LATENCY observation
    - TOOL_CALL_ERRORS increment on failure
    - Structured logging
    """
    TOOL_CALL_COUNT.labels(tool=tool_name).inc()
    _t0 = time.time()
    logger.info("[TOOL] Executing: %s", tool_name, extra={"component": "tool", "tool_name": tool_name})
    logger.debug(
        "[TOOL] %s arg keys: %s",
        tool_name,
        sorted(arguments) if isinstance(arguments, dict) else type(arguments).__name__,
    )

    from orchestrator.exceptions import ExternalServiceError, TransientError

    handler = _registry.get(tool_name)
    if not handler:
        TOOL_CALL_ERRORS.labels(tool=tool_name).inc()
        logger.warning("[TOOL] Unknown tool: %s", tool_name)
        return f"Unknown tool: {tool_name}"

    try:
        import asyncio

        if asyncio.iscoroutinefunction(handler):
            result = await handler(arguments)
        else:
            result = handler(arguments)
        return result
    # The log lines carry the exception's type only, never str(e): a handler's
    # error text can quote the model's arguments or the user's words (e.g.
    # list.index("<user word>") -> "'<user word>' is not in list"). The full
    # text still goes back to the model, which needs it to correct its call;
    # that is a tool result, not a log line.
    except TransientError as e:
        TOOL_CALL_ERRORS.labels(tool=tool_name).inc()
        svc = e.service if isinstance(e, ExternalServiceError) else "unknown"
        logger.warning(
            "[TOOL] Transient error in %s (%s): %s",
            tool_name,
            svc,
            type(e).__name__,
            extra={"component": "tool", "tool_name": tool_name, "error_type": "transient"},
        )
        return f"Service temporarily unavailable: {redact_secrets(str(e))}"
    except Exception as e:
        TOOL_CALL_ERRORS.labels(tool=tool_name).inc()
        logger.error(
            "[TOOL] Error executing %s: %s",
            tool_name,
            type(e).__name__,
            extra={"component": "tool", "tool_name": tool_name, "error_type": type(e).__name__},
        )
        return f"Error executing {tool_name}: {redact_secrets(str(e))}"
    finally:
        TOOL_CALL_LATENCY.labels(tool=tool_name).observe(time.time() - _t0)


def get_registered_tools() -> List[str]:
    """Return a sorted list of all registered tool names."""
    return sorted(_registry.keys())


def is_registered(tool_name: str) -> bool:
    """Check if a tool is registered."""
    return tool_name in _registry
