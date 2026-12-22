# Backup & Restore

Jess's `data/` directory is ~1.9 GB, but almost all of that is `hf_cache/` (the
HuggingFace model cache for the embedding model — the orchestrator reads it
offline, so after a restore onto an empty disk memory is off until
`docker exec brain-orchestrator python -m orchestrator.embedding_pin fetch` +
a restart; see `docs/MEMPALACE.md` → Embedding model). The genuinely
**irreplaceable** state is only ~15 MB:

| Path | What | Reconstructable? |
|------|------|------------------|
| `data/app/brain_state.db` | reminders, focus, routines, selfcare, workouts, meals, pantry inventory, chat history, budget history (CSV imports + up to `ACTUAL_HISTORY_MONTHS`, default 24, of Actual transactions incl. payees/notes — `JESS_ADVANCED` only) | ❌ no |
| `data/app/progress.db` | streaks, XP, event history | ❌ no |
| `data/app/finance.db` | budget/finance state | ❌ no |
| `data/app/auto_learn.key` | **Fernet key that decrypts learned personal facts** | ❌ **no — losing it bricks every encrypted memory, even though the ciphertext survives** |
| `data/app/webpush_vapid.pem` | VAPID private key for dashboard Web Push (`WEBPUSH_KEY_PATH`, 0600). Critical file — an unreadable copy fails the run | ⚠️ a new key is auto-created, but every subscribed device stops receiving pushes until re-enabled in Settings → Notifications. The archive (and its plaintext Saturn copy) holds it unencrypted — anyone with the archive can sign pushes to subscribed devices |
| live Chroma store (`CHROMA_HOST_PATH`, archived as `chroma/`) | RAG / mempalace vector store, incl. auto-learned facts | ⚠️ RAG docs re-ingestable; auto-learned facts are ❌ not |
| `data/app/` subdirs | self-audits, budget summaries, imports, meal photos, paperless inbox, training corpus | ❌ no |
| `data/documents/` | document vault uploads (`DOCUMENTS_PATH`, default `./data/documents`) — the original files; `brain_state.db` and Chroma only hold their extracted text. Archived (and copied to Saturn) unencrypted, like the rest. Only covered while `DOCUMENTS_PATH` stays under `data/` — the script does not follow a custom path | ❌ no |
| `credentials/` | Google OAuth token + client secret | ⚠️ re-auth possible but painful |

Until `scripts/backup_state.py` landed, none of this was backed up — a single
disk failure would have been total and permanent. `hf_cache/`,
`embedding_finetune/`, and prior `app-backup-*/` dirs (one-off snapshots such as
`scripts/pantry_move_places.py`'s; delete them once checked) are deliberately excluded,
as are `exercise_library/` (+ its `.new`/`.old` fetch siblings) — ~100 MB of
public-domain photos; re-fetch with
`docker exec brain-orchestrator python -m orchestrator.exercise_library fetch`.
`pantry_photos/` is also excluded: transient stock-take photos of the inside of
the home, deleted on commit/discard and by the daily `pantry_sweep` — never
worth keeping in 30 rotated archives on two machines (see `docs/PANTRY.md`).
Receipt photos follow the same rule, and committed/discarded receipt scans keep
only store/date/total in `brain_state.db` — no line-level purchase history
reaches the backups.
`generated_media/` (`make_media` pictures and videos, `docs/PICTURES_AND_VIDEOS.md`)
is excluded: Jess keeps them only `COMFYUI_KEEP_DAYS` (default 7) and the user
saves the ones worth keeping from the chat card; possibly adult content has no
place in rotated archives on two machines.
`generated_music/` (`make_music` songs, `docs/MUSIC.md`) is excluded the same
way: kept `MUSIC_KEEP_DAYS` (default 7), saved from the chat card.
`voice_match/` (any directory of that name) is excluded too: the voice-satellite
voiceprints are biometric and stay on this box, never in rotated archives on two
machines, and the enrollment clips beside them are raw voice recordings. The
speaker model in it re-downloads. After a restore, run
`docker exec brain-orchestrator python -m orchestrator.voice_match fetch` and
enroll again (`docs/VOICE_AND_TTS.md` → Voice match); until then the
voice-match rooms answer every voice and `VoiceMatchFailing` fires.
`messages/` (the Light Phone's message store and its key, `docs/MESSAGES.md`) is
excluded: other people's messages, kept 14 days as a cache of conversations
whose history stays on the iPhone and the Mac. After a restore the store is
simply empty; the first poll backfills it (iMessage; Signal and WhatsApp bring
only what arrives from then on).
Signal's account (the `signal-api` container's named volume `signal-cli-data`:
identity keys that can send as you, and the contact list) is outside `data/`
and never copied, on purpose: an old copy of Signal's session state breaks
sessions. After losing Jupiter, link it to the iPhone again
(`docs/MESSAGES.md` → Signal: set up Jupiter, step 2).
WhatsApp's linked session (the `whatsapp-api` container's named volume
`whatsapp-data`: identity keys that can send as you) is the same: outside
`data/`, never copied, link again after losing it (`docs/MESSAGES.md` →
WhatsApp: set up Jupiter). GOWA's own chat history lives only in the
container's RAM.

## Nightly jobs on Jupiter

Six independent host cron jobs back up the irreplaceable state off-box to
Saturn. Each takes a consistent SQLite snapshot (online-backup API), rsyncs to
its own directory on Saturn and writes textfile metrics for a paging staleness
alert (>36h). Crontab entries are a host step (CI never installs them).

| Backup | Script | Cron | Saturn target | Stale alert | Detail |
|--------|--------|------|---------------|-------------|--------|
| Orchestrator state + live Chroma + credentials | `scripts/backup_state.py` | 03:30 | `/home/labadmin/jess-backups/` | `JessBackupStale` | below |
| Home Assistant config | `homeassistant/backup_ha.sh` | 03:45 | `/home/labadmin/ha-backups/` | `JessHABackupStale` | `docs/HA.md` → Backup |
| Radicale calendars | `radicale/backup_radicale.sh` | 03:50 | `/home/labadmin/calendar-backups/` | `JessCalendarBackupStale` | `docs/CALENDAR.md` → Backup / restore |
| Actual Budget | `actual/backup_actual.sh` | 03:55 | `/home/labadmin/actual-backups/` | `JessActualBackupStale` | Actual Budget below |
| Grist spreadsheets | `grist/backup_grist.sh` | 04:05 | `/home/labadmin/grist-backups/` | `JessGristBackupStale` | Grist below |
| LibreOffice spreadsheets | `libreoffice/backup_sheets.sh` | 04:10 | `/home/labadmin/sheets-backups/` | `JessSheetsBackupStale` | LibreOffice below |

Every backup also writes an off-box success gauge, which feeds the quiet
`JessBackupOffboxFailing` (one alert per `backup` label: `state`, `ha`,
`calendar`, `actual`, `grist`, `sheets`) when a copy has had no off-box success in 3 days.
All of them firing together means Saturn is down or off the tailnet
(`monitoring/README.md` → Off-box backup alert).

Not a backup, same pattern: `scripts/refresh_google_token.py` runs weekly from
host cron (Mondays 04:00) and keeps the Google OAuth token (Calendar/Gmail) alive
whether or not the orchestrator is up. Its textfile metric feeds the paging
`GoogleTokenRefreshStale` (>8 days). Cron line + paths: the script's docstring.

One more nightly job stays on Jupiter: the media mirror copies the
irreplaceable folders of the `/mnt/media` HDD onto a second disk in the same
box (systemd timer 02:30 UTC, quiet `JessMediaMirrorStale`). See
[Local mirror of /mnt/media](#local-mirror-of-mntmedia).

## What the backup does

`scripts/backup_state.py` is standalone and **stdlib-only** — no venv, no pip
install, and it runs whether or not the orchestrator container is up:

1. Snapshots each live SQLite DB with the online-backup API
   (`sqlite3.Connection.backup()`), so a WAL database being written to
   *right now* is captured without tearing. (A plain `cp`/`tar` of a live DB can
   grab a corrupt half-write — this avoids that.)
2. Copies the rest of the critical set (key, subdirs, credentials, and the
   LIVE Chroma store), preserving `auto_learn.key`'s `0600` mode. The Chroma
   dir resolves from `JESS_CHROMA_DIR`, else `CHROMA_HOST_PATH` read from the
   repo `.env` (what compose mounts at `/chroma` — cron doesn't load `.env`),
   else `data/chroma`; staged once (not duplicated) when it lives under `data/`.
   Its `chroma.sqlite3` is snapshotted like the other DBs; the HNSW `.bin`
   index files are copied raw. Before 2026-10-02 the archive only held a stale
   April `data/chroma` copy and none of the auto-learned facts.
   Missing Chroma dir logs a WARN; an unreadable critical file fails the run.
3. Writes `backups/jess-state-YYYYmmdd-HHMMSS.tar.gz` (mode `0600` — it contains
   the token and the key).
4. Optionally rsyncs the archive off-box (`JESS_BACKUP_REMOTE`).
5. Rotates: keeps the newest `JESS_BACKUP_KEEP` archives (default 30 — at ~15 MB
   each that's under half a gigabyte for a month of nightlies).
6. Writes a Prometheus textfile metric so **`JessBackupStale` alerts if a
   nightly is missed** (same mechanism as the Google-token refresh), and
   `jess_backup_offbox_success`, which feeds the quiet `JessBackupOffboxFailing`
   (`backup="state"`; no off-box copy in 3 days — every backup has its own
   `backup` label; `monitoring/README.md` → Off-box backup alert).

## Install (on the always-on host — Jupiter)

The script is in the repo; scheduling is a one-time host step. Crontab installs
are blocked by Claude Code's persistence guard, so run this yourself:

```bash
# Nightly at 03:30, with off-box copy + freshness metric.
# Drop the JESS_BACKUP_REMOTE line to keep it local-only.
( crontab -l 2>/dev/null; cat <<'CRON'
30 3 * * * cd /home/labadmin/gateway_nerves && JESS_BACKUP_METRICS_PATH=/home/labadmin/node_exporter/textfile_collector/jess_backup.prom JESS_BACKUP_REMOTE=labadmin@saturn:/home/labadmin/jess-backups /usr/bin/python3 scripts/backup_state.py >> /home/labadmin/gateway_nerves/logs/backup.log 2>&1
CRON
) | crontab -
mkdir -p /home/labadmin/gateway_nerves/logs
```

For the off-box copy, set up key-based SSH to the target first
(`ssh-copy-id labadmin@saturn`) and create the destination dir. Saturn is a good
target — it's a separate always-on-ish box on the tailnet. Leave
`JESS_BACKUP_REMOTE` unset for local-only backups (still far better than none,
but a single-disk loss takes them with the original).

Run it once by hand to verify:

```bash
cd /home/labadmin/gateway_nerves && python3 scripts/backup_state.py
ls -lh backups/
```

## Configuration

| Env var | Default | Meaning |
|---------|---------|---------|
| `JESS_DATA_DIR` | `<repo>/data` | state to back up |
| `JESS_CREDENTIALS_DIR` | `<repo>/credentials` | OAuth token/secret |
| `JESS_CHROMA_DIR` | `CHROMA_HOST_PATH` from `<repo>/.env`, else `<repo>/data/chroma` | live Chroma (memory palace) store |
| `JESS_BACKUP_DIR` | `<repo>/backups` | where archives are written |
| `JESS_BACKUP_KEEP` | `30` | archives to retain locally |
| `JESS_BACKUP_REMOTE` | *(unset)* | rsync target for off-box copy |
| `JESS_BACKUP_METRICS_PATH` | *(unset)* | Prometheus textfile for the freshness metric |

Exit codes: `0` = backup written · `1` = nothing to back up · `2` = failed.

## Restore

The archive is a plain `tar.gz` with `data/`, `credentials/`, and (when the
live store is outside `data/`) `chroma/` at the top:

```bash
cd /home/labadmin/gateway_nerves
docker compose stop orchestrator            # avoid writing over a restore

# inspect first
tar tzf backups/jess-state-20260704-033000.tar.gz | head

# restore into place (this overwrites current state — be sure)
tar xzf backups/jess-state-20260704-033000.tar.gz -C .

chmod 600 data/app/auto_learn.key data/app/webpush_vapid.pem credentials/*.json   # tar preserves mode, but confirm
docker compose start orchestrator

# new disk / no data/hf_cache: the embedding model isn't in the archive and
# loads offline only — fetch it, then restart (memory is off until then)
docker exec brain-orchestrator python -m orchestrator.embedding_pin fetch && docker restart brain-orchestrator
```

To restore a single database without touching the rest, extract just that path:
`tar xzf <archive> data/app/brain_state.db`. It holds the Light Phone Budget tool's
record of purchases written to Actual (`light_budget_writes`): a purchase written
after that backup and resent late by the phone would then be written again (very
unlikely: the phone resends only what it never got an answer for).

**Chroma:** `chroma/` extracts into the repo dir — copy its contents to the
live `CHROMA_HOST_PATH` with the orchestrator stopped. The sqlite is a
consistent snapshot, but the HNSW `.bin` files were copied raw while live and
may be inconsistent with it; if searches error or miss recent memories after a
restore, rebuild the index (the sqlite is the source of truth).

## Actual Budget (finance source of truth)

Separate nightly job for the Actual Budget server (`actual/` compose project,
container `actual-budget`, data at `/opt/apps/actual/data`, owned `1000:1000`
mode `700`). Not covered by `backup_state.py`, which only holds the
orchestrator's `finance.db` mirror.

| | |
|---|---|
| Script | `actual/backup_actual.sh` (bash + stdlib python, runs as the host user — no sudo) |
| Schedule | cron 03:55 on Jupiter |
| What | every `*.sqlite` via the online-backup API + `PRAGMA quick_check` (fails the run on error); all other files (budget blobs) copied, retried once if they change mid-read; symlinks skipped |
| Local | `/home/labadmin/actual/backups/actual-YYYYmmdd-HHMMSS.tar.gz` (mode 600), keep 30. A one-off `pre-compose-*.tar.gz` rollback snapshot there is not rotated. |
| Off-box | rsync to `saturn:/home/labadmin/actual-backups/` (`JESS_ACTUAL_BACKUP_REMOTE`; plaintext, like the other backups) |
| Log | `/home/labadmin/actual/backup.log` |
| Metrics | textfile `jess_actual_backup.prom`: `jess_actual_backup_success_timestamp_seconds`, `jess_actual_backup_offbox_success`, `jess_actual_backup_files` |
| Alerts | `JessActualBackupStale` (>36h, paging), `JessBackupOffboxFailing` (`backup="actual"`, quiet) |

Overrides: `JESS_ACTUAL_DATA`, `JESS_ACTUAL_BACKUP_REMOTE`,
`JESS_ACTUAL_BACKUP_METRICS_PATH`.

**The one write path.** Everything Jupiter does with Actual reads, except
`orchestrator/actual_writer.py`, which the Light Phone's Budget tool uses to add
a purchase (`POST /light/v1/budget/transactions`, `docs/LIGHT_PHONE.md` →
Tools). Off unless `ACTUAL_WRITE_ENABLED=true`. What it can do, and nothing else:

- insert **one transaction** into an account that exists and is open, with an
  existing category or none (none for an off-budget account), by **id**, never
  by name, so a typo can't create a category;
- match the payee by name (ignoring case) among non-transfer payees, or create
  a new payee, as typing one in Actual does. It never sets a transfer payee, so
  it can't make a transfer;
- record each purchase (`<device>:<client_msg_id>`) in `brain_state.db`'s
  `light_budget_writes` (90 days): pending, with the new transaction's id, just
  before Actual's commit, done right after. The same purchase sent again (a lost
  answer, an offline outbox) is answered as a duplicate with nothing written; a
  pending one is first looked up in Actual (deleted there counts as taken). The transaction itself carries no imported id: Actual's bank
  sync never merges an incoming transaction with one that has an imported id, so
  the bank's copy would land as a second row.

It never updates or deletes a transaction, never runs Actual's rules, never
creates an account or category. It downloads the budget into a temp copy under
the same SQLite sandbox as the sync (`actual_client._confine_actualpy`), on the
sync's single worker (one Actual operation at a time), and commits once. A wrong
purchase is fixed in Actual's web app; this nightly backup is the safety net.
A restore from this backup loses phone purchases made since it ran (the phone
won't resend them: Jupiter's record says they were written); list them from Loki,
`{container="brain-orchestrator"} |= "[LIGHT] Budget add" |= "added"` (dates and
transaction ids, no amounts), and re-enter them. Switch it off: `ACTUAL_WRITE_ENABLED=false`, then
`docker compose up -d --force-recreate orchestrator` (purchases waiting on the
phone stay there until it's back on). Writes count in
`bgw_actual_writes_total{result}` (`monitoring/README.md`).

**Restore** (archive has `data/` at the top):

```bash
cd /home/labadmin/gateway_nerves/actual && docker compose down
tar tzf /home/labadmin/actual/backups/actual-<stamp>.tar.gz | head   # inspect
mkdir -p /tmp/actual-restore && tar xzf /home/labadmin/actual/backups/actual-<stamp>.tar.gz -C /tmp/actual-restore
sudo rsync -a --delete /tmp/actual-restore/data/ /opt/apps/actual/data/
sudo chown -R 1000:1000 /opt/apps/actual/data && sudo chmod 700 /opt/apps/actual/data
docker compose up -d
rm -rf /tmp/actual-restore
```

Verify: `curl -s -H "Authorization: Bearer $API_TOKEN" http://localhost:8888/api/finance/sync/status`
(or trigger a sync) and open the Actual UI at https://jupiter-amds.tail74fc4a.ts.net:5007 (tailnet only).

### Upgrade

The image is pinned by digest in `actual/docker-compose.yml`. `actualpy` (the
orchestrator's client) downloads the server's migration files and runs them on
its own copy of the budget, so a server ahead of the client can break the sync.
Check https://pypi.org/project/actualpy/ for a release that supports the new
server; if there is none, dry-run first. Giving a new release about a week
before upgrading is a cheap guard against a bad one. That migration SQL runs
confined (`orchestrator/actual_client.py` → `_confine_actualpy`: no ATTACH /
VACUUM, no PRAGMA); when bumping `actualpy` itself, re-read
`Actual.run_migrations` in the new release and run
`orchestrator/tests/test_actual_sqlite_confinement.py` — if the hook no longer
fits, every sync fails closed with "cannot confine actualpy's SQLite
connections" (`BudgetSyncFailing`).

Merging the pin changes the live checkout (CI git-pulls it), and from then on
any `docker compose up -d` in `actual/` (the `ActualDown` runbook, the
pruned-network fix) performs the upgrade. So take the backup (step 2) before
merging and do steps 4-5 right after.

1. **Dry run.** Use copies only: never the live container, its data dir, or the
   live password.
   - `umask 077; D=$(mktemp -d /home/labadmin/actual/dryrun.XXXXXX)`, outside
     the repo (`*.sqlite` and `actual-*.tar.gz` aren't gitignored, and the repo
     is public). Extract the newest `actual-*.tar.gz` twice, into `$D/old/` and
     `$D/new/`.
   - Give each copy a throwaway password so the live one never leaves `.env`:
     `docker run --rm -it --network none --user 1000:1000 -v "$D/new/data:/data" <image> node /app/scripts/reset-password.js`
     (on 26.11+ this also signs out the session tokens copied with the backup).
     Never `--env-file .env`, and never put a password on the command line.
   - `docker network create --internal actual-dryrun`. Every dry-run container
     runs with `--network actual-dryrun` only: never gateway-net or
     monitoring-net, never `--network host`, no `-p`. Use `docker run`, never
     `docker compose` in `actual/` (that targets the live container and data).
     Start the test server with the production settings:
     `docker run -d --rm --name actual-dryrun --network actual-dryrun --user 1000:1000 --read-only --cap-drop ALL --security-opt no-new-privileges:true --tmpfs /tmp:size=64m --memory 512m -v "$D/new/data:/data" <image>`.
     Clients use `http://actual-dryrun:5006`.
   - Run `orchestrator.actual_client.fetch_snapshot()` from a throwaway
     orchestrator-image container on that network, given only
     `ACTUAL_SERVER_URL`, `ACTUAL_PASSWORD` (the throwaway one) and
     `ACTUAL_BUDGET_FILE` from a mode-600 env file in `$D`. Do the same against
     the current image on `$D/old/`. Compare the two by sha256 and row counts;
     don't print snapshot contents.
   - Let the new client touch the budget, in two steps. First install, with
     nothing mounted but an empty dir:
     `docker run --rm --user 1000:1000 -e HOME=/w -v "$D/node:/w" -w /w node:22-alpine npm install --no-audit --no-fund @actual-app/api@<exact server version>`.
     Then run a script that calls `downloadBudget`, adds one marker
     transaction and calls `sync`, with `--network actual-dryrun --user 1000:1000`
     and its `dataDir` under `/w`. Run `fetch_snapshot()` again: it must still
     work and see the marker.
   - List the new migrations with `Actual.data_file_index()`. A `.js`
     migration can yield no SQL in `actualpy`
     (`actual.migrations.js_migration_statements`). Read every such file and
     confirm it adds no table or column that clients sync. If it does, write to
     it in the dry run: once a client syncs into an unknown table or column,
     `actualpy` raises `ActualError` and the sync stops.
   - Clean up with `docker rm -f actual-dryrun; docker network rm actual-dryrun; rm -rf "$D"`,
     then check that `$D` is gone. The copies hold the full budget and every
     session token.
2. **Back up**: `bash actual/backup_actual.sh`, then copy the newest archive to
   `pre-upgrade-<old version>.tar.gz` (rotation only deletes `actual-*.tar.gz`).
   The script ships only its own archive off-box, so check that its last log
   line says `offbox=1`, or copy the pre-upgrade file off-box by hand. Delete
   it once the upgrade has synced cleanly for a week: it is a plaintext full
   budget.
3. **Pin**: take the digest from
   `docker buildx imagetools inspect actualbudget/actual-server:<version>`,
   update the image line + comment, merge. CI does not deploy `actual/`.
4. **Upgrade**: `cd actual && docker compose pull && docker compose up -d`.
   `docker logs actual-budget | head` should show `Migrations: DONE` and
   `Listening on :::5006`, and `docker ps --filter name=actual-budget` usually
   shows `(healthy)` within 5-10 s. Still `health: starting` after ~2.5 min
   means it failed. The ~5 s outage is too short for `ActualDown` (5 min) or
   `BudgetSyncFailing` (6 h).
5. **Verify before entering anything new.** Wait 60 s after it is healthy
   (manual syncs have a 60 s cooldown that returns the previous result), then
   `POST /api/finance/sync` (bearer `API_TOKEN`); the response must not
   say `"cooldown": true`. `GET /api/finance/sync/status` must show
   `last_synced_at` later than the upgrade, `last_result.deleted` about 0 and
   `last_result.fun_money_balance` not null. `bgw_budget_history_rows` should
   not drop, and Loki `{container="brain-orchestrator"} |= "[ACTUAL]" |= "Could not evaluate"`
   should return nothing. `last_result.degraded` must be `[]` (since
   2026-11-07 a sync that applies bad data — budget figures fallen back to 0,
   fun-money category unmatched — is listed there and in
   `bgw_budget_sync_degraded_state{reason}`), and `last_error` must not start
   with `refused:` (a snapshot that would delete most synced rows is refused
   whole instead of wiping them and their discretionary overrides; if the
   deletion is real, `POST /api/finance/sync/accept-deletions`, never
   `/sync/reset`). Hard-refresh the UI (it caches the old app); Settings shows
   the version.
6. **Rollback**, by a revert PR, not an edit in the live checkout (CI's
   deploy refuses a dirty checkout). Save `docker logs actual-budget`
   first: a recreate deletes them, and they aren't shipped to Loki. Put the old
   image line back **before** running the Restore block above, whose last
   `up -d` starts whatever is pinned. Restore the pre-upgrade archive: once any
   new client has opened the budget, the file records a migration the old app
   doesn't know, and the old app refuses to load it. Then, on **every device**
   that opened the budget on the new version, close the budget and download it
   again from the server (or clear the site's data): its local copy is
   migrated too, and would otherwise fail to load or push its newer changes
   back. Anything entered after the upgrade is lost. Jess needs nothing:
   `actualpy` keeps no copy between syncs.

Opening the budget in any Actual client posts scheduled transactions that came
due since it was last opened, so Quest Board spending can jump on the first
open after an upgrade. That is not caused by the upgrade.

## Grist (spreadsheets)

Separate nightly job for the Grist server (`grist/` compose project, container
`grist`, data at `/opt/apps/grist/persist`, owned `1000:1000` mode `700`).
Runbook: `docs/SPREADSHEETS.md`.

| | |
|---|---|
| Script | `grist/backup_grist.sh` (bash + stdlib python, runs as the host user — no sudo) |
| Schedule | cron 04:05 on Jupiter (`5 4 * * *`) |
| What | every `*.grist` doc + `home.sqlite3` (users, orgs, API keys) via the online-backup API (`mode=ro`) + `PRAGMA quick_check` (fails the run on error); `grist-sessions.db` and `-wal/-shm/-journal` skipped; other files copied, retried once if they change mid-read; symlinks skipped |
| Local | `/home/labadmin/grist/backups/grist-YYYYmmdd-HHMMSS.tar.gz` (mode 600), keep 30 |
| Off-box | rsync to `saturn:/home/labadmin/grist-backups/` (`JESS_GRIST_BACKUP_REMOTE`; plaintext, like the other backups — `home.sqlite3` holds the Grist API keys) |
| Log | `/home/labadmin/grist/backup.log` |
| Metrics | textfile `jess_grist_backup.prom`: `jess_grist_backup_success_timestamp_seconds`, `jess_grist_backup_offbox_success`, `jess_grist_backup_docs` |
| Alerts | `JessGristBackupStale` (>36h, paging), `JessBackupOffboxFailing` (`backup="grist"`, quiet) |

Overrides: `JESS_GRIST_DATA`, `JESS_GRIST_BACKUP_REMOTE`,
`JESS_GRIST_BACKUP_METRICS_PATH`. Run it once by hand after install to seed the
metric — `JessGristBackupStale` can't fire before the first run.

**Restore** (archive has `data/` at the top):

```bash
cd /home/labadmin/gateway_nerves/grist && docker compose down
tar tzf /home/labadmin/grist/backups/grist-<stamp>.tar.gz | head   # inspect
mkdir -p /tmp/grist-restore && tar xzf /home/labadmin/grist/backups/grist-<stamp>.tar.gz -C /tmp/grist-restore
sudo rsync -a --delete /tmp/grist-restore/data/ /opt/apps/grist/persist/
sudo chown -R 1000:1000 /opt/apps/grist/persist && sudo chmod 700 /opt/apps/grist/persist
docker compose up -d
rm -rf /tmp/grist-restore
```

Verify: open https://jupiter-amds.tail74fc4a.ts.net:8485 (tailnet only) and ask
Jess "what spreadsheets do you have?".

## LibreOffice spreadsheets

Separate nightly job for the files made in LibreOffice (`/opt/apps/libreoffice/sheets`).
Setup: `docs/LIBREOFFICE.md`.

| | |
|---|---|
| Script | `libreoffice/backup_sheets.sh` (runs as the host user, no sudo) |
| Schedule | cron 04:10 on Jupiter (`10 4 * * *`) |
| What | every regular file, subfolders included; symlinks and lock files skipped. Fails (no metric, so the stale alert fires) if anything can't be read, the total passes 2 GB, or the folder is empty while earlier backups exist |
| Local | `/home/labadmin/libreoffice/backups/sheets-YYYYmmdd-HHMMSS.tar.gz` (mode 600), keep 30 |
| Off-box | rsync to `saturn:/home/labadmin/sheets-backups/` (plaintext, never pruned) |
| Metrics | textfile `jess_sheets_backup.prom`: `jess_sheets_backup_success_timestamp_seconds`, `jess_sheets_backup_offbox_success`, `jess_sheets_backup_files` |
| Alerts | `JessSheetsBackupStale` (>36h, paging), `JessBackupOffboxFailing` (`backup="sheets"`, quiet) |

Overrides: `JESS_SHEETS_DATA`, `JESS_SHEETS_BACKUP_DIR`, `JESS_SHEETS_BACKUP_REMOTE`,
`JESS_SHEETS_BACKUP_METRICS_PATH`. Run it once by hand after setup: the stale
alert can't fire before the first run.

**Restore.** Copy into the existing folder; replacing the folder would leave the
running containers on the old one.

```bash
docker stop libreoffice
mkdir -p -m 700 /tmp/sheets-restore && tar xzf /home/labadmin/libreoffice/backups/sheets-<stamp>.tar.gz -C /tmp/sheets-restore
rsync -a /tmp/sheets-restore/sheets/ /opt/apps/libreoffice/sheets/   # add --delete to also drop newer files
docker start libreoffice
rm -rf /tmp/sheets-restore
```

## Local mirror of /mnt/media

`/mnt/media` is a single 10 TB HDD. Three things on it exist nowhere else: the
audiobooks (with Audiobookshelf's config, database and metadata), the Immich
library (with Immich's own nightly database dumps), and the model archive's
`jess-live` folder (the copy of Helios's models and the downloads Jess needs to
rebuild offline). `scripts/media_mirror.py` copies them every night to
`/mnt/mirror`, a 1 TB NVMe in the same box. That covers the HDD dying or a
folder being wiped. It does not cover losing Jupiter. The rest of the model
archive (about 5 TB) is not copied: it needs a second big disk.

| | |
|---|---|
| Script | `scripts/media_mirror.py` → installed as `/usr/local/sbin/media-mirror` (docstring = spec + install lines) |
| Units | `scripts/media-mirror/media-mirror.service` + `.timer` → `/etc/systemd/system/`, daily 02:30 UTC, `Persistent=true`. Host step, CI never installs them |
| Copied | `audiobooks`, `podcasts`, `ebooks`, `config`, `metadata`, `immich/library`, `model-archive/{jess-live,_tools,software,README.md}` (`ITEMS` in the script) |
| Not copied | `immich/postgres` (a file copy of a running Postgres can't be restored; the dumps in `immich/library/backups/` are copied instead), the rest of `model-archive/` |
| Mirror disk | `/mnt/mirror`, fstab by UUID with `nosuid,nodev,noexec,nofail`, root mode 700 |
| History | Every file a night deletes or overwrites moves into `/mnt/mirror/.deleted/<UTC stamp>/<item>/` (all folders but `model-archive/software`). Kept 30 days, pruned only after a run where every item succeeded |
| Diagnostics | rsync's own error lines (they name files) for a failed folder: `/mnt/mirror/.media-mirror-errors/<folder>.txt`, root-only |
| Metrics | textfile `jess_media_mirror.prom`: `jess_media_mirror_success_timestamp_seconds`, `_used_bytes`, `_duration_seconds`, `_last_files{change="new\|moved"}` |
| Alert | `JessMediaMirrorStale` (no good run for 36 h, or the metric is missing while `/mnt/mirror` is mounted; quiet tier) |

**How a night works.** For each folder the script compares the mirror with the
source file by file (no rsync involved) and counts what the copy would take out
of the mirror: files gone from the source, turned into a folder or a hard link
to something else, or changed in size or mtime. When tonight's count, or
tonight's plus everything moved in the last 30 days (the same 30 days
`.deleted/` keeps), is more than 500, or more than 10 % of the folder once 10 or
more files are involved, the folder is **held**: nothing is copied, new files
included, and the run fails. (For the 30-day total the Immich library uses 60
instead of 10: its ~20 files churn daily.) A hold stays while the loss is there;
one that came only from the 30-day total clears by itself as old nights age
out. Files turned into symlinks or FIFOs in the Audiobookshelf and Immich
folders don't count: rsync skips those and the mirror keeps its copy.

What this does and doesn't stop: a wipe, a mass overwrite or encryption, or a
fast drain is held before anything leaves the mirror. A slow drain that stays
under the budget (10 %, or 500 files, per 30 days) is only slowed down:
each removed file still sits in `.deleted/` for 30 days, and
`jess_media_mirror_last_files{change="moved"}` shows every night's count, but
nothing alerts on it. The mirror is a second copy, not an audit.

After each copy, the files that actually moved into `.deleted/` are counted
too, even when rsync failed or the run was killed (the next run counts an
interrupted copy). More than the limit **trips** the folder: it stays held, and
the journal names the `.deleted/<stamp>` holding those files and the exact
number to accept. Before copying, a dry run checks the new and changed files
fit, keeping 5 % of the disk (at least 10 GB) free; a copy that wouldn't fit
holds the folder instead of filling the disk. `model-archive/software` is
exempt and keeps no history (public source, re-fetchable; git's housekeeping
churns it). Audiobookshelf's database is snapshotted with SQLite's online
backup instead of copied, also on nights its folder is held or fails, and a
changed snapshot moves the previous one into `.deleted/`.

The folders Audiobookshelf and Immich write are copied without symlinks and
without hard links, so nothing in the mirror can point elsewhere or share
content with a planted file. A real copy refuses unless `/mnt/media` is
read-only to it, which is what the unit's sandbox does (it also hides `/home`,
`/var/lib`, the container specs under `/run`, sockets and secrets), so it only
runs through the unit:

```bash
sudo systemctl start media-mirror          # a real run, same as the nightly one
journalctl -u media-mirror -n 30            # per-folder counts; never file names
sudo media-mirror --check                  # anywhere: what each folder would do; writes nothing
sudo media-mirror --check --list           # ... and the names of files that would leave (terminal only)
sudo less /mnt/mirror/.media-mirror-errors/<folder>.txt   # rsync's own lines after a FAILED copy
```

**When a folder is HELD** (`journalctl` says `HELD` and prints the exact line):

1. `sudo media-mirror --check --list`: see what would leave the mirror. For a
   trip, look in the `.deleted/<stamp>` the journal names.
2. If it's wrong (a wiped folder, an app gone bad), fix the source first. The
   mirror still has everything; restore from it (below).
3. If it's expected (you deleted a series, an app rewrote its metadata), write
   the number the journal printed into the folder's accept file, then run it:
   `echo 812 | sudo tee /mnt/mirror/.accept/audiobooks` (the file name is the
   folder with `/` as `-`, e.g. `immich-library`), then
   `sudo systemctl start media-mirror`. The accept file is used up as soon as
   that folder starts, whatever happens next; it allows that number plus 10 %
   (at least 10 more), it must be at least what a trip moved, and it is ignored
   when older than 24 h. The old copies go to `.deleted/` as usual.
4. HELD because it "would not fit": nothing to accept. Find what grew in the
   source (`sudo du -xh --max-depth=2 /mnt/media/<folder> | sort -h | tail`). A
   sudden huge file in an Audiobookshelf or Immich folder is worth treating as
   an attack, not as clutter.

The counts and trips live in `/mnt/mirror/.media-mirror-state.json`. If the run
finds it unreadable, it sets it aside (`…json.unreadable-state-<stamp>`) and
holds every gated folder until each is accepted (`echo 0` is enough when
nothing is known to be lost), so a broken state file can never clear a trip.

**Restore.** Stop the app that owns the folder first. The mirror holds what the
containers wrote (minus device files, symlinks, hard links and setuid bits), so
look before you copy a whole folder back. The source folder is
container-writable too: check it for planted symlinks before you write into it
as root, and use `mv` and `rsync` (which replace a symlink) rather than `cp`
(which follows one).

```bash
# A whole folder (example: audiobooks)
docker stop audiobookshelf
sudo find /mnt/media/audiobooks -type l          # must print nothing: a symlink here was planted, so stop
sudo rsync -a --numeric-ids /mnt/mirror/audiobooks/ /mnt/media/audiobooks/
docker start audiobookshelf

# The Audiobookshelf database (the mirror's copy is from the last good night;
# older ones are under /mnt/mirror/.deleted/<stamp>/config/)
docker stop audiobookshelf
sudo find /mnt/media/config -maxdepth 1 -type l   # must print nothing; if it prints anything, stop
sudo mv -T /mnt/media/config/absdatabase.sqlite /mnt/media/config/absdatabase.sqlite.broken   # -T: never into a folder
sudo rm -f /mnt/media/config/absdatabase.sqlite-journal /mnt/media/config/absdatabase.sqlite-wal \
    /mnt/media/config/absdatabase.sqlite-shm   # stale sidecars would be replayed over the restored file
sudo rsync -a --numeric-ids /mnt/mirror/config/absdatabase.sqlite /mnt/media/config/absdatabase.sqlite
docker start audiobookshelf

# One deleted or overwritten file: the newest stamp holds the version before the last change
sudo find /mnt/mirror/.deleted -path '*/audiobooks/*' -name '<file name>'
```

For Immich, copy `immich/library/` back, then restore the database from the
newest `immich/library/backups/immich-db-backup-*.sql.gz` with Immich's own
restore procedure (Immich docs → Backup and Restore). `jess-live` copies back
into `/mnt/media/model-archive/jess-live/`, or straight onto Helios.

## File ownership

The orchestrator container runs as non-root `jess` with uid/gid
`ORCHESTRATOR_UID`/`ORCHESTRATOR_GID` (default 1000, the installing user), so
everything it writes under `data/app/` is owned by the same user the backup
cron runs as. `config_writer.match_parent_owner` is a no-op by default (kept
only for root-run deployments). Hosts that ran the old root container may
still have root-owned files (including SQLite `*-wal`/`*-shm`/`*-journal`
sidecars): `bash scripts/orchestrator_state_perms.sh` reports them, `--apply`
chowns them.

> **Test your restore.** A backup you've never restored is a hypothesis. Once a
> quarter, extract the latest archive into a scratch dir and confirm the DBs
> open (`python3 -c "import sqlite3; sqlite3.connect('data/app/brain_state.db').execute('pragma integrity_check')"`).
