# Songs (`make_music`)

Jess can write and sing a short song when the user asks: "make me a song
about…", "write a lullaby for…", "sing me something about tacos", "make some
lo-fi music for studying". An ACE-Step 1.5 server on a GPU box makes the
music; the result shows up as a card with a player in the dashboard chat inbox
(with a Web Push when `WEBPUSH_ENABLED`). Default off.

Code: `orchestrator/music_maker.py` (its module docstring is the spec: rules +
known limits), `routes_music.py` (`GET /api/music/{id}`), dashboard
`frontend/src/components/chat/SongCard.tsx`. Box side: `music/acestep.service`
(repo copy of the live unit) and `music/launch.py`. Tool schema and endpoint:
`TECHNICAL_REFERENCE.md` → make_music, Songs. Env vars: `docs/ENV_VARS.md` →
Songs (make_music). Metrics: `monitoring/README.md` → Songs (make_music).

## How it works

1. The brain calls `make_music` with a `style` line (genre, mood,
   instruments, voice), the `lyrics` it wrote, with section tags (`[Verse]`,
   `[Chorus]`, `[Bridge]`, `[Outro]`), or `instrumental: true`, and a length
   in `seconds` (30-240, default 120). The model never picks an endpoint, a
   file or a path, and no reference audio is ever sent (no voice cloning).
2. `start()` checks the request (lengths, the content screen, at most
   `MUSIC_MAX_PENDING` songs in flight), asks the box `GET /v1/models` with
   the key when nothing else is running (a box that's off or a wrong key
   answers at once), writes a `music_jobs` row and returns. The tool answers
   "Started a 2-minute song, about a minute" at once; the chat turn doesn't
   wait.
3. A task holds one `POST /release_task` open while ACE-Step makes the song:
   its songwriter LM (`thinking`) plans tempo, key and structure from the
   style and lyrics, and the XL turbo DiT renders it. That call returns only
   when the song is done. The task then reads `/query_result`, downloads the
   MP3 from `/v1/audio`, checks it is an MP3 by its first bytes, cuts off any
   tags (ID3, APE, Lyrics3), stores it as `MUSIC_DIR/<id>.mp3` and posts the
   inbox card. A failure posts a "didn't work" card instead.
4. **A restart loses the job.** ACE-Step hands out the task id only once the
   song is done, so a job cut off by an orchestrator restart can't be
   collected: at startup `resume_pending()` closes it with an "ask me again"
   card. The box still finishes that song; nobody collects it. Every CI
   deploy that rebuilds the orchestrator is such a restart. A queued row
   left without a task (a tool call cancelled mid-start) is swept as `lost`,
   without a card, by the next song request.

Measured on Saturn's RTX 3090 (XL turbo + 4B songwriter, 2026-12-08): 30 s of
audio in ~15 s, 60 s in ~17 s. The deadline is 15 min. The box makes one song
at a time, so a second song (or one started in its web UI) waits for the
first.

## The box

The live box is Saturn's RTX 3090 (24 GB). The XL turbo DiT (4B) plus the 4B
songwriter LM on vLLM fill most of the card (~20.6 GB held at idle); a 16 GB
card would need the smaller DiT and the 1.7B songwriter (not tested).

### Install (as done on Saturn)

1. **Code.** ACE-Step 1.5 (`ace-step/ACE-Step-1.5`, tested at main `ca1e85f`,
   2026-08-29) in `~/acestep/ACE-Step-1.5`, venv from its lock file:
   `uv sync --frozen` (Python 3.11). It needs `ffmpeg` on the box for MP3
   output: `sudo apt-get install ffmpeg`.
2. **Weights** into `~/acestep/ACE-Step-1.5/checkpoints/`:
   `acestep-v15-xl-turbo` (DiT), `acestep-5Hz-lm-4B` (songwriter LM) and the
   shared VAE / text encoder files from the `ACE-Step/Ace-Step1.5` repo. On the
   live install they were copied from the offline model archive's `music/`
   folder, and the unit runs with `HF_HUB_OFFLINE=1`.
3. **API key.** `openssl rand -hex 32`, then on the box
   `/etc/acestep.env` (owner root, mode 600) with one line
   `ACESTEP_API_KEY=<key>`. The same value goes in Jupiter's `.env` as
   `MUSIC_API_KEY`. `music/launch.py` reads it and adds `--enable-api
   --api-key` inside the Python process, so the key never shows in `ps` or
   `/proc/<pid>/cmdline`; it refuses to start with a key shorter than 32
   characters.
4. **Unit.** Copy `music/launch.py` to `~/acestep/launch.py` and
   `music/acestep.service` to `/etc/systemd/system/`, put the card's UUID
   (`nvidia-smi -L`) in `CUDA_VISIBLE_DEVICES` (never an index), then
   `sudo systemctl daemon-reload && sudo systemctl enable --now acestep`.
   First start loads both models (~2 min): `journalctl -u acestep -f`.
   `Conflicts=comfyui.service`: on Saturn the two share the 3090, so starting
   one stops the other. Rolling `make_media` back to Saturn's ComfyUI
   (`docs/PICTURES_AND_VIDEOS.md` → Back to Saturn) therefore turns songs
   off until `sudo systemctl start acestep`.
5. **Quiet logs.** The unit sets `LOGURU_LEVEL=WARNING`: at INFO ACE-Step
   writes each job's style and lyrics to the journal. Journal entries from
   before that line was added stay until the journal rotates.

### Network

The web UI (Gradio, :7860) has **no login**. The REST API Jess uses needs the
key; `/health` and the UI don't.

- The unit binds loopback (`--server-name 127.0.0.1`). Publish it on the
  tailnet with Tailscale Serve:
  `sudo tailscale serve --bg --https=7860 http://127.0.0.1:7860`. Never
  Funnel, never `0.0.0.0`.
- Jess reaches it as `https://<box>.<tailnet>.ts.net:7860`. Containers can't
  resolve MagicDNS names, so `MUSIC_CONNECT_IP` (the box's `100.x` Tailscale
  IP) pins the address, while TLS still checks the certificate against the
  host name. If the box gets a new Tailscale IP, update `MUSIC_CONNECT_IP`:
  until then every request fails (`unreachable`).
- As for ComfyUI: a container → LAN firewall on Docker's `FORWARD` path
  (planned, not installed) must allow the box's Tailscale IP and port 7860
  in its host config.

### Prune the box's copies

ACE-Step keeps every API song under `gradio_outputs/api_*` and never deletes
them. A daily cron line on the box (labadmin's crontab on Saturn):

```bash
17 4 * * * find /home/labadmin/acestep/ACE-Step-1.5/gradio_outputs -mindepth 1 -maxdepth 1 -type d -name 'api_*' -mtime +0 -exec rm -rf {} +
```

## Turning it on (Jupiter)

1. Check the box from a tailnet device:
   `curl -s https://<box>.<tailnet>.ts.net:7860/health` answers JSON with
   `"status":"ok"`, and
   `curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $KEY" https://<box>.<tailnet>.ts.net:7860/v1/models`
   answers `200` (without the header: `401`). Jupiter's host can't resolve
   MagicDNS names either; there, add
   `--resolve <box>.<tailnet>.ts.net:7860:<box's 100.x>` to each curl.
2. In Jupiter's `.env`:

   ```bash
   MUSIC_ENABLED=true
   MUSIC_URL=https://<box>.<tailnet>.ts.net:7860
   MUSIC_CONNECT_IP=<box's 100.x Tailscale IP>
   MUSIC_API_KEY=<the key from /etc/acestep.env>
   ```

   `MUSIC_URL` is the server root (no path). The other knobs have working
   defaults (`docs/ENV_VARS.md`). A missing or short key, a URL with a path,
   or plain `http://` to a host off loopback and the tailnet turns the
   feature off with an ERROR line at startup.
3. `docker compose up -d --force-recreate orchestrator` (settings are read at
   process start).
4. Check:
   - `docker logs brain-orchestrator 2>&1 | grep -E 'MUSIC|\[SERVICES\]'`: no
     `disabling make_music` line, and `acestep` under healthy services.
   - `curl -s localhost:8888/metrics | grep bgw_music_jobs_total` shows the
     series.
   - Ask Jess for a short song in dashboard chat: a card with a player
     arrives within a minute, and `bgw_music_jobs_total{outcome="done"}` goes
     up by one.
5. With the satellite or other voice clients: the schema adds ~1.2 KB to
   every voice turn's prompt. Compare voice first-word latency before and
   after (`monitoring/README.md` → Voice latency + TTFT).

**Rollback:** `MUSIC_ENABLED=false`, force-recreate the orchestrator. Queued
rows stay as they are (harmless). Delete `data/app/generated_music/` by hand to
remove the songs at once; otherwise they stay until you turn it back on (the
prune runs only while the feature is on).

## Using it

- "Make me a song about…", "write a lullaby for…", "compose something
  jazzy about Mondays", "sing me a song about tacos", "make an instrumental
  for focusing", "turn this poem into a song". Jess writes the words; say
  "instrumental" for none. Length 30 s to 4 min, default 2 min.
- The card plays the song inline. **Save** opens the share sheet on a phone
  ("Save to Files") or downloads on a computer. The card clears after a day
  or on "Got it"; Jess keeps the file for `MUSIC_KEEP_DAYS` (default 7).

## Safety and privacy

- **Asked for, not injected.** `make_music` is a gated write
  (`tool_intent.py`, family `music`). After an email, a web page or a photo's
  text has been read in the same turn, it runs only when the user's own
  message asks for a song in so many words ("make me a song about…", "sing
  me…", "turn this into a song"). "Play a song", "make me a playlist" or
  "find me a song like this" don't count.
- **Content screen (a backstop, not a control).** The style and the whole
  lyrics, Unicode-normalized, go through the same word lists as pictures: a
  song for or about a child is fine (a lullaby), one that pairs someone young
  with sexual words or undressing is refused. Love songs call adults "baby",
  "girl" and "boy", so in a song those words count as young only within three
  words after a youth word ("little", "young", "teen", "sixth grade" …), next
  to a stated age under 18, or in a lullaby / nursery song; "school" counts
  unless it is "old school". A reworded request gets through.
- **What is kept where:**

| Where | What | How long |
|-------|------|----------|
| Jupiter `MUSIC_DIR` (`data/app/generated_music/`) | The songs, tags cut off (no title, lyrics or prompt) | `MUSIC_KEEP_DAYS` (default 7). Not in the nightly backup (`docs/BACKUP.md`) |
| Jupiter `brain_state.db` → `music_jobs` | id, status, length, file name, error code. Never the style or lyrics | Rows pruned with the files |
| The box, `gradio_outputs/api_*` | ACE-Step's own copy of each song | Until the cron line prunes it (a day) |
| The box, ACE-Step's result cache | The style, lyrics and result of each job | 7 days (ACE-Step's own setting) |
| The phone | Nothing unless Save is used (`/api/music` is sent `no-store`) | — |

- **Logs** carry job ids, lengths, sizes, durations and error codes only,
  never the style or lyrics.

## Troubleshooting

| Symptom | Meaning | Fix |
|---------|---------|-----|
| "the music box isn't answering" (`unreachable`) | No connection, the certificate check failed, or the probe timed out | Box off or `acestep` down (`systemctl status acestep`, still loading models in the first ~2 min); Tailscale Serve not running; `MUSIC_CONNECT_IP` stale; someone is making a song in the web UI right now (try again in a minute) |
| "refused Jess's key" (`rejected_key`) | The box answered 401/403 | `MUSIC_API_KEY` in Jupiter's `.env` differs from `/etc/acestep.env` on the box; fix one, restart that side |
| "didn't work" card after a start (`unreachable` / `rejected_key` mid-job) | The box went away or its key changed while the song was being made (both labels also count refusals before the start) | As the two rows above; ask again |
| "hit an error" card (`error`) | ACE-Step failed the job, e.g. CUDA out of memory while a web UI song shared the card | `journalctl -u acestep`; ask again |
| "took too long" card (`timeout`) | Over 15 min: the box is stuck or very busy | The box may still finish it; nobody collects it |
| "I restarted while your song was being made" card (`lost`) | The orchestrator restarted mid-song (a CI deploy counts) | Ask again |
| Songs stopped after a `make_media` rollback | Saturn's ComfyUI started, and `Conflicts=` stopped `acestep` | `sudo systemctl start acestep` once ComfyUI isn't needed there (that stops ComfyUI) |
| Style or lyrics in Saturn's journal | A unit without `Environment=LOGURU_LEVEL=WARNING` | Restore the line from `music/acestep.service`, `daemon-reload`, restart; older entries stay until the journal rotates |
| "already being made" (`busy`) | `MUSIC_MAX_PENDING` songs in flight | Wait for the cards |
| "doesn't make sexual songs about anyone young" (`unsafe`) | The content screen refused it | Working as intended |

## Known limits

- The content screen is a word list (see above).
- `/release_task` makes the whole song inside the request and blocks
  ACE-Step's web server meanwhile, so the web UI and a second request wait
  for it; a request while someone uses the web UI can be refused as
  `unreachable` when the probe times out.
- A song started in the web UI at the same moment shares the GPU; either may
  run out of memory (Jess's job then fails with `error`).
- The web UI has no login: any tailnet device can use the box and read its
  outputs.
- `bgw_service_healthy{exported_service="acestep"}` is checked at startup only. It is
  not a live signal, and nothing alerts on it.
- The schema promises the chat inbox; without the dashboard (HA Assist, the
  satellite with no dashboard open) the song still lands there only.
