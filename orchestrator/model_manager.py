"""
Model server lifecycle management: health checks, SSH start/stop.

Manages the primary model server (any GPU node running llama.cpp, vLLM, etc.).
"""

import asyncio
import contextlib
import logging
import time

from orchestrator import context_usage, shared
from orchestrator.metrics import (
    HELIOS_START_COUNT as MODEL_START_COUNT,
)
from orchestrator.metrics import (
    HELIOS_START_LATENCY as MODEL_START_LATENCY,
)
from orchestrator.metrics import (
    HELIOS_STOP_COUNT as MODEL_STOP_COUNT,
)

logger = logging.getLogger(__name__)

# Allowed SSH command prefixes for security — prevents arbitrary command execution
_ALLOWED_CMD_PREFIXES = (
    "sudo systemctl start",
    "sudo systemctl stop",
    "sudo systemctl restart",
    "systemctl start",
    "systemctl stop",
    "systemctl restart",
)


# Shell metacharacters that indicate command chaining/injection
_SHELL_METACHARACTERS = set(";|&$`\n><()")


def _validate_ssh_cmd(cmd: str, label: str) -> bool:
    """Validate SSH command against allowed prefixes and reject shell injection."""
    if not any(cmd.startswith(prefix) for prefix in _ALLOWED_CMD_PREFIXES):
        # log-safe: operator-configured start/stop command
        logger.error(
            "[MODEL] Rejected %s command '%s' — must start with one of: %s",
            label,
            cmd[:80],
            ", ".join(_ALLOWED_CMD_PREFIXES),
        )
        return False

    # Reject commands containing shell metacharacters (prevents chaining attacks)
    if any(c in _SHELL_METACHARACTERS for c in cmd):
        # log-safe: operator-configured start/stop command
        logger.error(
            "[MODEL] Rejected %s command '%s' — contains shell metacharacters",
            label,
            cmd[:80],
        )
        return False

    return True


def _models_probe_url(url: str) -> str:
    """OpenAI-compatible liveness endpoint for `url` (normally ends in `/v1`).

    `GET /v1/models` is served by vLLM, Ollama, LM Studio and llama.cpp alike,
    so it's the portable liveness signal across every BYO backend. The old
    `/health` path only existed on vLLM.
    """
    base = url.rstrip("/")
    if base.endswith("/models"):
        return base
    if base.endswith("/v1"):
        return f"{base}/models"
    return f"{base}/v1/models"


async def check_model_health() -> bool:
    """Liveness probe for the primary model server.

    Used to decide whether to SSH-wake a sleeping local GPU box before a chat.
    - Cloud backends (Anthropic / OpenAI) can't be SSH-woken, and a bare
      unauthenticated GET would 401/404, so they're assumed reachable; a genuine
      outage surfaces from the chat call and routes to the brain-asleep reply.
    - OpenAI-compatible servers are probed at `/v1/models` (see
      `_models_probe_url`). The previous `/health` probe only existed on vLLM,
      so every Ollama / LM-Studio BYO install looked permanently offline and
      every chat fell through to the brain-asleep reply.
    """
    backend = (shared.MODEL_BACKEND or "openai_compatible").lower()
    if backend in ("anthropic", "openai"):
        return True
    probe = _models_probe_url(shared.MODEL_URL)
    try:
        r = await shared._http.get(probe, timeout=5)
        if r.status_code != 200:
            return False
        # The same reply says how big the server's context window is.
        with contextlib.suppress(Exception):
            context_usage.note_models_response(r.json())
        return True
    except Exception as e:
        logger.debug("[MODEL] Health check failed for %s: %s", probe, e)
        return False


async def start_model_server() -> bool:
    """Start the model server via SSH (paramiko) and wait for it to be ready."""
    import paramiko

    MODEL_START_COUNT.inc()
    _t0 = time.time()
    logger.info("[MODEL] Model server is offline, attempting to start...", extra={"component": "model"})

    from orchestrator.config import settings

    server_ip = settings.model_server_ip
    ssh_user = settings.model_ssh_user
    ssh_key = settings.model_ssh_key
    start_cmd = settings.model_start_cmd

    if not server_ip or not ssh_user:
        logger.warning("[MODEL] model_server_ip or model_ssh_user not configured — cannot start model via SSH")
        return False

    if not _validate_ssh_cmd(start_cmd, "start"):
        return False

    ssh = None
    try:
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.WarningPolicy())
        ssh.connect(
            hostname=server_ip,
            username=ssh_user,
            key_filename=ssh_key,
            timeout=30,
        )
        stdin, stdout, stderr = ssh.exec_command(start_cmd, timeout=30)
        exit_code = stdout.channel.recv_exit_status()

        if exit_code != 0:
            error_msg = stderr.read().decode()
            logger.error("[MODEL] Failed to start model server: %s", error_msg)
            return False
        logger.info("[MODEL] SSH command succeeded, waiting for model to load...")
    except Exception as e:
        logger.error("[MODEL] SSH to model server failed: %s", e)
        return False
    finally:
        if ssh:
            ssh.close()

    logger.info("[MODEL] Waiting for model server to load model...")
    for i in range(36):  # 36 * 5 seconds = 3 minutes
        await asyncio.sleep(5)
        if await check_model_health():
            MODEL_START_LATENCY.observe(time.time() - _t0)
            logger.info(
                "[MODEL] Model server ready after ~%d seconds",
                (i + 1) * 5,
                extra={"component": "model", "latency_ms": int((time.time() - _t0) * 1000)},
            )
            return True
        logger.debug("[MODEL] Still waiting... (%ds)", (i + 1) * 5)

    logger.error("[MODEL] Model server failed to start within 3 minutes")
    return False


async def stop_model_server() -> bool:
    """Stop the model server via SSH to save power."""
    import paramiko

    MODEL_STOP_COUNT.inc()
    logger.info("[MODEL] Stopping model server to save power...", extra={"component": "model"})

    from orchestrator.config import settings

    server_ip = settings.model_server_ip
    ssh_user = settings.model_ssh_user
    ssh_key = settings.model_ssh_key
    stop_cmd = settings.model_stop_cmd

    if not server_ip or not ssh_user:
        logger.warning("[MODEL] model_server_ip or model_ssh_user not configured — cannot stop model via SSH")
        return False

    if not _validate_ssh_cmd(stop_cmd, "stop"):
        return False

    ssh = None
    try:
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.WarningPolicy())
        ssh.connect(
            hostname=server_ip,
            username=ssh_user,
            key_filename=ssh_key,
            timeout=30,
        )
        stdin, stdout, stderr = ssh.exec_command(stop_cmd, timeout=30)
        exit_code = stdout.channel.recv_exit_status()

        if exit_code != 0:
            error_msg = stderr.read().decode()
            logger.error("[MODEL] Failed to stop model server: %s", error_msg)
            return False

        logger.info("[MODEL] Model server stopped successfully")
        return True
    except Exception as e:
        logger.error("[MODEL] SSH to model server failed: %s", e)
        return False
    finally:
        if ssh:
            ssh.close()
