# Spreadsheets in LibreOffice

LibreOffice running on Jupiter, used from a browser: ordinary spreadsheets with ordinary formulas (`=SUM(A3:A9)`). Jess can read the saved files. She can't change them.

Grist (`docs/SPREADSHEETS.md`) stays for the sheets Jess writes rows into. It has no A1-style cell formulas, which is why this exists.

`libreoffice/docker-compose.yml`'s header is authoritative on exposure and hardening; this file is the runbook.

## Using it

- Open https://jupiter-amds.tail74fc4a.ts.net:8486 on a device on the tailnet. A blank spreadsheet opens.
- Save into **Spreadsheets** (the folder Save opens in). Files saved anywhere else are not backed up and Jess can't see them. She reads the top level only, not subfolders.
- Once a file has been saved, it saves itself every 2 minutes. A new spreadsheet needs its first save by hand.
- To bring in an Excel file, or take a copy out, use the upload / download panel in the side toolbar.
- One window at a time: opening it on a second device takes the session over, with your work still there.
- It is a desktop app, so it is awkward on a phone.
- Ask Jess "what spreadsheets do I have?" or "what's the total in my trip spreadsheet?". She sees the last saved version, with formula results.

## What it is

| | |
|---|---|
| Compose project | `libreoffice/` (own project). CI recreates it when its files change, but only once `/opt/apps/libreoffice/libreoffice.env` exists. A recreate closes the open session |
| Containers | `libreoffice` (linuxserver image, digest-pinned, about 100 MB RAM idle) and `sheets-gate` (Caddy, the only way in) |
| Publish | `127.0.0.1:8486` (the gate) → Tailscale Serve `:8486`, tailnet only |
| Networks | `sheets-internal` (`internal`: no internet, LAN or tailnet) and `sheets-edge` (the gate only) |
| Settings | `/opt/apps/libreoffice/libreoffice.env` (template `libreoffice/libreoffice.env.example`) |
| Data | `/opt/apps/libreoffice/sheets` (the files) and `config` (app settings, reseeded by `libreoffice/autostart` when missing) |
| Backup | nightly `libreoffice/backup_sheets.sh` → Saturn (`docs/BACKUP.md` → LibreOffice spreadsheets) |
| Jess side | `orchestrator/sheet_files.py` + the `sheet_files` tool, gated by `SHEET_FILES_ENABLED` (`docs/ENV_VARS.md` → Spreadsheet files) |

## Security model

- **The image has no login**, and whoever reaches it controls a Linux session. The gate admits one Tailscale login (`SHEETS_OWNER_LOGIN`) and refuses requests from other sites' pages (`SHEETS_ORIGIN`).
- **The gate strips cookies both ways.** Browsers share cookies across ports, so the container would otherwise receive the dashboard's login cookie. Keep those `header_up` / `header_down` lines.
- **Accepted:** a process on Jupiter itself can forge the login header on `127.0.0.1:8486`, as with Grist.
- **A hostile document is contained:** no network beyond the gate, no sudo or terminals, a short capability list, macros at the highest security level.
- **Files are untrusted input to Jess.** Each one is parsed in a child process with no environment, a memory and CPU limit and a timeout, so a booby-trapped file ends that process, not Jess. The rules are in the `sheet_files.py` and `sheet_parser.py` docstrings.
- What Jess reads goes into chat history like email does. Keep medical and financial sheets out of this folder, or accept that.

## Set up (in order)

1. **Folders and settings** (Jupiter). The `sheets` folder must exist before step 2, or Docker creates it as root and LibreOffice can't save.
   ```bash
   sudo install -d -o 1000 -g 1000 -m 700 /opt/apps/libreoffice /opt/apps/libreoffice/sheets /opt/apps/libreoffice/config
   ```
   Copy `libreoffice/libreoffice.env.example` to `/opt/apps/libreoffice/libreoffice.env`, `chmod 600` it, and fill in the login and the address.
2. **Jess's side**, in Jupiter's `.env`:
   ```
   SHEET_FILES_ENABLED=true
   SHEET_FILES_HOST_PATH=/opt/apps/libreoffice/sheets
   ```
3. **Merge.** CI recreates the orchestrator with the new mount and starts LibreOffice. By hand:
   ```bash
   cd ~/gateway_nerves && docker compose -f libreoffice/docker-compose.yml --env-file /opt/apps/libreoffice/libreoffice.env up -d --wait
   ```
4. **Address:** `sudo tailscale serve --bg --https=8486 http://127.0.0.1:8486`
5. **Check the login header can't be forged**, from a tailnet device signed in as someone else:
   ```bash
   curl -s -o /dev/null -w '%{http_code}\n' -H 'Tailscale-User-Login: <owner login>' https://jupiter-amds.tail74fc4a.ts.net:8486/
   ```
   Must print `403`.
6. **Backup.** The log folder must exist or cron never starts the script, and the stale alert can't fire before a first run:
   ```bash
   mkdir -p -m 700 /home/labadmin/libreoffice
   ssh labadmin@saturn 'mkdir -p -m 700 /home/labadmin/sheets-backups'
   /home/labadmin/gateway_nerves/libreoffice/backup_sheets.sh
   crontab -e
   # 10 4 * * * /home/labadmin/gateway_nerves/libreoffice/backup_sheets.sh >> /home/labadmin/libreoffice/backup.log 2>&1
   ```
7. **Smoke test:** save a small sheet, then ask Jess what's in it.

## If an update fails

The deploy only warns, and doesn't try again until these files change. On Jupiter, read `docker logs libreoffice` and `docker logs sheets-gate`, then:

```bash
cd ~/gateway_nerves && docker compose -f libreoffice/docker-compose.yml --env-file /opt/apps/libreoffice/libreoffice.env up -d --force-recreate --wait
```

After a suspected break-in, stop the container and delete `/opt/apps/libreoffice/config` first: it is writable from inside, so a change there would survive. Your spreadsheets are not in it.

## Rollback

- Jess only: `SHEET_FILES_ENABLED=false`, then `docker compose up -d --force-recreate orchestrator`.
- All of it: `docker compose -p libreoffice down`, `sudo tailscale serve --https=8486 off`, remove the cron line and `/home/labadmin/node_exporter/textfile_collector/jess_sheets_backup.prom` (or the stale alert fires). The files stay in `/opt/apps/libreoffice/sheets`.

## Known limits

- Jess can't edit these files: she could overwrite a sheet that is open.
- A recreate or reboot can lose up to 2 minutes of edits, and all of a spreadsheet that was never saved.
- Jess reads the first 5000 rows and 60 columns of a tab, and says so when there is more. No charts, comments or formulas. She can't open password-protected files.
- "The spreadsheets folder is empty" when it isn't: `SHEET_FILES_HOST_PATH` is unset or wrong.
- An `.xlsx` made by a program that doesn't store results shows empty formula cells until it is saved once in LibreOffice.
- No `Down` alert or dashboard panel: only the owner uses it, and would notice.
