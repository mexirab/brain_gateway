# Homepage launcher (lives on Jupiter, not in this repo)

The Homepage launcher ([gethomepage.dev](https://gethomepage.dev)) is the
homelab front door: one page of tiles linking to Jess, Home Assistant, Grafana
and the other apps.

**The real copy is `/opt/homepage` on Jupiter.** It is its own compose project,
it is not in git, and CI never deploys it. Edit it there, by hand.

This folder used to hold a copy of the compose file and config. It was last
updated 2026-10-18; live edits after that never came back, so it fell behind. It
was also runnable: a `docker compose up -d` from here would have replaced the
live launcher with old tiles and published it on the LAN. It was removed on
2026-12-16. Don't put a copy back (`.gitignore` ignores everything here except
this README).

## What's where

| Thing | Value |
|-------|-------|
| Folder | `/opt/homepage` on Jupiter (owner `labadmin`) |
| Container | `homepage` (compose project `homepage`, network `homepage_default`) |
| Publish | `127.0.0.1:7575 -> 3000` (loopback only) |
| URL | https://jupiter-amds.tail74fc4a.ts.net:7575 (Tailscale Serve, tailnet only) |
| Tiles | `config/services.yaml` (a dated note goes in its header comment) |
| Layout | `config/settings.yaml` (`layout:` columns per group) |
| Top bar | `config/widgets.yaml` (CPU, memory, disks, clock, search) |
| Bookmarks | `config/bookmarks.yaml` |
| Status dots | `config/docker.yaml` (`jupiter:` = the local Docker socket); a tile with `server: jupiter` + `container: <name>` shows that container's state |
| Theme | `config/custom.css`, generated: `theme/dist/homepage.css` in this repo |
| Leave alone | `config/kubernetes.yaml`, `proxmox.yaml`, `custom.js`, `logs/` (Homepage makes these) and the `*.bak-*` copies |
| Secrets | `.env` (mode 600): `HOMEPAGE_VAR_*` values only, never in the YAML |

**Who can open it:** Homepage has no login. Being on the tailnet is the only
control. `HOMEPAGE_ALLOWED_HOSTS` checks the Host header (against DNS
rebinding); it is not a login. Use Tailscale Serve, never Funnel.

## Change a tile (or any config file)

Homepage re-reads its config files: no restart needed.

1. Open a shell on Jupiter:
   ```bash
   ssh labadmin@jupiter-amds
   ```
2. Back up the file first:
   ```bash
   cd /opt/homepage/config && cp services.yaml services.yaml.bak-$(date +%Y%m%d-%H%M%S)
   ```
3. Edit it in place (`nano services.yaml`). Add a dated line to the header
   comment saying what changed and why.
4. Check the YAML parses (prints `ok`):
   ```bash
   python3 -c 'import sys, yaml; yaml.safe_load(open(sys.argv[1])); print("ok")' services.yaml
   ```
5. Check Homepage serves it: the groups and tile counts should match your edit.
   ```bash
   curl -s http://localhost:7575/api/services | python3 -c 'import json, sys; print([(g["name"], len(g["services"])) for g in json.load(sys.stdin)])'
   ```
6. Reload the launcher in a browser and look at the tile. A `settings.yaml`
   layout change can take a second reload.

To undo: `ls services.yaml.bak-*`, copy the newest one back over
`services.yaml`, then repeat steps 4 and 5.

## Update the theme

`custom.css` comes from `theme/tokens.json` (see `theme/README.md`). After a
theme change is merged and deployed, copy the generated file from Jupiter's live
checkout:

```bash
cd /opt/homepage/config && cp custom.css custom.css.bak-$(date +%Y%m%d-%H%M%S) && cp /home/labadmin/gateway_nerves/theme/dist/homepage.css custom.css
```

## Change the compose file or the image

1. Back up the compose file:
   ```bash
   cd /opt/homepage && cp docker-compose.yml docker-compose.yml.bak-$(date +%Y%m%d-%H%M%S)
   ```
2. Edit `docker-compose.yml`.
3. Recreate the container:
   ```bash
   docker compose up -d
   ```
4. Check it: `docker port homepage` must print only `3000/tcp -> 127.0.0.1:7575`,
   then run the checks in "If it's broken" below.

Rules for the compose file:

- **Keep the publish on `127.0.0.1`.** The container mounts the Docker socket,
  and a `:ro` mount doesn't stop API calls, so it is root-equivalent on Jupiter
  (`docs/internal/CONTAINER_HOST_REACHABILITY.md`). It must never listen on the
  LAN or the tailnet directly; Tailscale Serve is the only way in.
- **No `network_mode: host`** (Docker then ignores `ports:` and Homepage listens
  on every interface), no `privileged`, no `cap_add`, no other host mounts.
- `HOMEPAGE_ALLOWED_HOSTS` is exactly
  `jupiter-amds.tail74fc4a.ts.net:7575,localhost:7575`. The port is part of
  the match.
- **Image upgrades:** never `docker compose pull` on `latest`. Whatever it points
  at would run with the Docker socket. Pin a version (see Known gaps): read the
  release notes, change the tag, then `docker compose pull && docker compose up -d`
  and run the checks.

The compose file as of 2026-12-16, for a rebuild (the live file wins; `.env` is
not shown):

```yaml
services:
  homepage:
    image: ghcr.io/gethomepage/homepage:latest
    container_name: homepage
    restart: unless-stopped
    ports:
      - "127.0.0.1:7575:3000"  # tailnet HTTPS via Tailscale Serve :7575
    volumes:
      - /opt/homepage/config:/app/config
      - /var/run/docker.sock:/var/run/docker.sock:ro
    env_file: .env
    environment:
      - TZ=America/Chicago
      - HOMEPAGE_ALLOWED_HOSTS=jupiter-amds.tail74fc4a.ts.net:7575,localhost:7575
```

## Never add

- **A tile for ComfyUI** (Helios): it has no login and answers Jupiter only. It
  must never get a tile, proxy or Tailscale Serve route
  (`docs/PICTURES_AND_VIDEOS.md`).
- **A tile for anything bound to loopback with no Serve route** (SearXNG,
  Prometheus, Loki, Alertmanager): it would be a dead link. Grafana is the
  monitoring tile.
- **A widget that carries a credential** for an app that holds personal data
  (Jess, Home Assistant, Actual, Paperless, Immich, Grist). Homepage fetches
  widget data on the server and shows it to anyone who opens the page, with no
  login. Never put `API_TOKEN`, `DASHBOARD_TOKEN` or `HA_TOKEN` in a
  `HOMEPAGE_VAR_*`. Link tiles and status dots are fine.

## If it's broken

On Jupiter, in this order:

1. `docker ps --filter name=^homepage$` should say `(healthy)`.
2. `curl -s -o /dev/null -w '%{http_code}\n' http://localhost:7575/api/healthcheck`
   should print `200`.
3. `tailscale serve status | grep -A1 ':7575'` should show
   `proxy http://127.0.0.1:7575`.
4. Logs: `docker logs homepage --tail 50`. They are not in Loki.

If the page is blank or shows an error right after an edit, run step 4 of
"Change a tile" on the file you edited, or put its newest `.bak-*` back.

## Known gaps

- **No backup.** None of the nightly jobs (`docs/BACKUP.md`) copies
  `/opt/homepage`, and the `.bak-*` files sit on the same disk. To rebuild: the
  compose file is above, `theme/dist/homepage.css` is `custom.css`, and the
  tiles have to be typed in again.
- **Not monitored, on purpose.** No probe, alert or Grafana panel, and promtail
  drops its logs. Blackbox can't reach host loopback through the container
  firewall, and joining it to `homepage_default` would tie the monitoring stack
  to a network that isn't in this repo. A dead launcher is noticed the first
  time someone opens it.
- **Floating image tag.** It runs `latest` (v1.12.3, built 2026-04-01). A plain
  `docker compose up -d` reuses the local image, so nothing updates it. Pin it to
  that version the next time the compose file is touched.
- **Old token in `.env` (as of 2026-12-16).** `HOMEPAGE_VAR_BRAIN_TOKEN` is
  left over from the removed Jess widgets. It is a copy of the orchestrator's
  `API_TOKEN`, nothing reads it, and it shows in `docker inspect homepage`. To
  remove it, on Jupiter:
  1. `cd /opt/homepage && cp .env .env.bak-$(date +%Y%m%d-%H%M%S)`
  2. Delete that line from `.env` (the file can end up empty; keep it).
  3. `docker compose up -d`
  4. `docker inspect homepage --format '{{range .Config.Env}}{{println .}}{{end}}' | cut -d= -f1`
     no longer lists it.
  5. Delete the `.env.bak-*` from step 1: it holds the token.
