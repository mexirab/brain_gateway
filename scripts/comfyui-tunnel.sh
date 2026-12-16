#!/bin/bash
# Use the image box's ComfyUI yourself, without Jess: an SSH tunnel from this
# computer to ComfyUI on Helios's own loopback, through Jupiter.
#
#   bash scripts/comfyui-tunnel.sh   # opens http://127.0.0.1:8188 once the tunnel answers (Mac)
#   Ctrl+C closes the tunnel.
#
# Why a tunnel: ComfyUI has no login, so on Helios it answers only Jupiter and
# 127.0.0.1 (comfyui.service IP filter), and it must never get a Tailscale Serve
# route, a proxy or a launcher tile (docs/PICTURES_AND_VIDEOS.md). Your SSH key
# is the login: the tunnel ends on Helios's 127.0.0.1, so nothing on the
# servers changes and no port opens on them. While it is open, any program on
# THIS computer can use ComfyUI on that port (queue, history, Jess's prompts
# and photos), so close it when you are done. Never run it in the background
# or at login.
#
# Before you start: Helios must be awake (ask Jess to wake Helios, or turn on
# its smart plug in Home Assistant) and comfyui.service running there.
# Outputs live in RAM on Helios: gone at every ComfyUI restart and Helios
# sleep, and the daily cleanup deletes anything older than 2 h. PNGs carry no
# workflow (--disable-metadata). Download results right away. The editor's
# Save keeps a workflow on Helios's disk (/var/lib/comfyui/user); Export
# downloads it instead. Jess's pictures share the same queue.
#
# Settings (environment, all optional):
#   COMFYUI_TUNNEL_JUMP  SSH hop that can reach Helios   (default labadmin@jupiter-amds)
#   COMFYUI_TUNNEL_HOST  Helios over SSH from that hop   (default labadmin@10.0.0.195)
#   COMFYUI_TUNNEL_PORT  local port on this computer     (default 8188)
set -euo pipefail

JUMP="${COMFYUI_TUNNEL_JUMP:-labadmin@jupiter-amds}"
TARGET="${COMFYUI_TUNNEL_HOST:-labadmin@10.0.0.195}"
PORT="${COMFYUI_TUNNEL_PORT:-8188}"

# Digits only, no leading zero (bash would read it as octal), 1024-65535.
if ! [[ "$PORT" =~ ^[1-9][0-9]{3,4}$ ]] || (( 10#$PORT < 1024 || 10#$PORT > 65535 )); then
  echo "COMFYUI_TUNNEL_PORT must be a number from 1024 to 65535." >&2
  exit 2
fi
URL="http://127.0.0.1:${PORT}/"

# Cheapest check first. lsof can't see another user's listener without sudo;
# ExitOnForwardFailure below still stops ssh in that case.
if command -v lsof >/dev/null 2>&1 && lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Port ${PORT} is already in use here (an old tunnel?). Try ${URL}, or pick" >&2
  echo "another port: COMFYUI_TUNNEL_PORT=8189 bash scripts/comfyui-tunnel.sh" >&2
  exit 1
fi

# Options given here apply to this ssh's own destination only, never to a -J
# hop, so the hop gets its own check with the same options.
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10)

echo "Checking Jupiter (${JUMP})..."
if ! ssh "${SSH_OPTS[@]}" "$JUMP" true; then
  echo "Can't reach Jupiter over SSH (the reason is above). Is Tailscale on and your" >&2
  echo "SSH key loaded? Helios can only be reached through it." >&2
  exit 1
fi

echo "Checking ComfyUI on Helios (${TARGET})..."
set +e
ssh "${SSH_OPTS[@]}" -J "$JUMP" "$TARGET" \
  'curl -fs --max-time 5 -o /dev/null http://127.0.0.1:8188/system_stats'
rc=$?
set -e
if (( rc == 255 )); then
  echo "Jupiter is fine, but Helios didn't answer SSH (the reason is above). 'No route to" >&2
  echo "host' or a timeout means it is asleep: ask Jess to wake Helios (or turn on its" >&2
  echo "smart plug in Home Assistant), wait ~2 min, and run this again." >&2
  exit 1
elif (( rc != 0 )); then
  echo "Helios is up, but ComfyUI isn't answering yet. It starts after the brain on a wake;" >&2
  echo "if it stays down: ssh -J ${JUMP} ${TARGET} 'systemctl status comfyui'" >&2
  exit 1
fi

echo "ComfyUI is up. Opening the tunnel... (Ctrl+C closes it)"
# Announce (and on a Mac open the browser) only once the tunnel really answers.
# A background job in a script ignores Ctrl+C, but then the tunnel is gone and
# the check below never passes, so nothing opens.
(
  for _ in $(seq 1 30); do
    sleep 0.5
    if curl -fs --max-time 2 -o /dev/null "${URL}system_stats"; then
      echo "Tunnel open: ${URL}"
      echo "Download your results right away: Helios keeps them in RAM only."
      [[ "$(uname -s)" == Darwin ]] && open "$URL"
      exit 0
    fi
  done
) &

exec ssh "${SSH_OPTS[@]}" -N -J "$JUMP" \
  -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
  -L "127.0.0.1:${PORT}:127.0.0.1:8188" "$TARGET"
