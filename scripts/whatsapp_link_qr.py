"""Print the QR code (a PNG, on stdout) that links WhatsApp on the iPhone to whatsapp-api.

Runs INSIDE brain-orchestrator, fed on stdin, so the API password comes from the
orchestrator's own settings (WHATSAPP_API_PASSWORD) and is never on a command line.
The orchestrator is the only other container on whatsapp-net, so it is also the one
that can reach the API. From your Mac (docs/MESSAGES.md → WhatsApp: set up Jupiter):

    mkdir -m 700 -p ~/wa-link && ssh labadmin@jupiter-amds \\
      "docker exec -i brain-orchestrator python3 - < /home/labadmin/gateway_nerves/scripts/whatsapp_link_qr.py" \\
      > ~/wa-link/qr.png && open ~/wa-link/qr.png

The QR code is a secret: whoever scans it first links whatsapp-api to THEIR account
(and reading your messages is then theirs). Scan it at once (it expires in about a
minute: run it again for a new one), then ``rm -r ~/wa-link``.

Creates the device slot (WHATSAPP_DEVICE_ID) first if GOWA has none. Refuses when the
slot is already linked. Exit status: 0 = a PNG was written; 1 = nothing to do or a
refusal (said on stderr); 2 = whatsapp-api answered an error. Writes nothing but the
PNG to stdout; never prints the password, a number or the QR's contents.
"""

from __future__ import annotations

import sys
from urllib.parse import urlsplit

import httpx

QR_PREFIX = "/statics/qrcode/"


def _say(text: str) -> None:
    print(text, file=sys.stderr)


def link_qr(base: str, device: str, password: str, out=None) -> int:
    """Write the slot's linking QR (PNG bytes) to ``out`` (stdout's buffer)."""
    out = out if out is not None else sys.stdout.buffer
    base = base.rstrip("/")
    with httpx.Client(
        auth=("jess", password),
        trust_env=False,
        follow_redirects=False,
        timeout=15,
        headers={"X-Device-Id": device},
    ) as client:
        status = client.get(f"{base}/devices/{device}/status")
        if status.status_code == 404:
            made = client.post(f"{base}/devices", json={"device_id": device})
            if made.status_code >= 300:
                _say(f"whatsapp-api refused to create the device slot (HTTP {made.status_code})")
                return 2
            _say(f"Created the device slot '{device}'.")
        elif status.status_code == 401:
            _say("whatsapp-api refused the password: WHATSAPP_API_PASSWORD differs between the two containers")
            return 2
        elif status.status_code >= 300:
            _say(f"whatsapp-api answered HTTP {status.status_code} to the status check")
            return 2
        elif ((status.json() or {}).get("results") or {}).get("is_logged_in") is True:
            _say("Already linked: nothing to do. To link again, unlink 'Jess' on the iPhone first.")
            return 1
        login = client.get(f"{base}/devices/{device}/login")
        if login.status_code >= 300:
            _say(f"whatsapp-api answered HTTP {login.status_code} to the login request")
            return 2
        results = (login.json() or {}).get("results") or {}
        path = urlsplit(str(results.get("qr_link") or "")).path
        if not path.startswith(QR_PREFIX) or ".." in path:
            _say("whatsapp-api's answer had no QR code link")
            return 2
        png = client.get(f"{base}{path}")
        if png.status_code >= 300 or not png.content.startswith(b"\x89PNG"):
            _say(f"Couldn't fetch the QR code (HTTP {png.status_code})")
            return 2
        out.write(png.content)
        out.flush()
        seconds = results.get("qr_duration")
        _say(
            f"QR code written (valid about {seconds if isinstance(seconds, int) else 60} s). On the iPhone: WhatsApp →"
            " Settings → Linked devices → Link a device, and scan it. Then delete it."
        )
    return 0


def main() -> int:
    from orchestrator.config import settings

    if not settings.whatsapp_api_password:
        _say("WHATSAPP_API_PASSWORD isn't set in .env (recreate the orchestrator after setting it)")
        return 1
    if sys.stdout.isatty():
        _say("Refusing to print a PNG to a terminal: redirect stdout to a file (see the docstring)")
        return 1
    try:
        return link_qr(settings.whatsapp_api_url, settings.whatsapp_device_id, settings.whatsapp_api_password)
    except httpx.HTTPError as e:
        _say(f"Couldn't reach whatsapp-api ({type(e).__name__}): is it running (`docker compose ps whatsapp-api`)?")
        return 2


if __name__ == "__main__":
    sys.exit(main())
