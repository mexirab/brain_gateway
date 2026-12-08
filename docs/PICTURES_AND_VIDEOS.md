# Pictures and short videos (`make_media`)

Jess can make a picture or a short video (1-5 s) when the user asks: "make me a
picture of…", "draw…", "make a 3 second video of…", "animate this photo". A
ComfyUI server on a GPU box draws them; the result shows up as a card in the
dashboard chat inbox (with a Web Push when `WEBPUSH_ENABLED`). Default off.

Code: `orchestrator/media_maker.py` (its module docstring is the spec: rules +
known limits), `routes_media.py` (`GET /api/media/{id}`), dashboard
`frontend/src/components/chat/MediaCard.tsx`. Tool schema and endpoint:
`TECHNICAL_REFERENCE.md` → make_media, Pictures + videos. Env vars:
`docs/ENV_VARS.md` → Pictures + videos. Metrics: `monitoring/README.md` →
Pictures + videos (make_media).

## How it works

1. The brain calls `make_media` with `kind`, a written-out `prompt`, and
   optionally `shape`, `seconds`, `from_photo`. The model never picks a node, a
   model file or a path: both graphs are fixed in `media_maker.py`
   (Qwen-Image 2.1 for pictures, Wan 2.2 TI2V 5B for videos, node for node what
   ComfyUI's own templates run).
2. `start()` checks the request (content screen, at most
   `COMFYUI_MAX_PENDING` jobs at once), uploads the start photo for a video
   from a photo, queues the graph (`POST /prompt`), writes a `media_jobs` row
   and returns. The tool answers "Started …, about N minutes" at once; the
   chat turn doesn't wait.
3. A watcher task polls ComfyUI. When the job is done it downloads the file,
   checks its type by its first bytes (PNG for a picture, MP4 for a video),
   strips the embedded metadata (a stalled download is retried until the
   deadline), stores it as
   `COMFYUI_MEDIA_DIR/<id>.png|mp4`, deletes the job from ComfyUI's
   `/history`, and posts the inbox card. A failure posts a "didn't work" card
   instead.
4. A restart in the middle of a job loses nothing: `resume_pending()` picks
   the queued rows up again at startup.

Measured on an RTX 3090 with an idle queue: a picture ~1 min; a video 1 s
~2 min, 3 s ~6 min, 5 s ~11 min (720p, 24 fps). Deadlines: picture 20 min,
video 60 min. ComfyUI's queue is shared with whatever else uses the box, so a
busy box makes everything slower.

## The GPU box

Tested with ComfyUI 0.46.3, core nodes only (`--disable-all-custom-nodes`
works). Every node the graphs use is core: `TextEncodeQwenImage21`,
`Wan22ImageToVideoLatent`, `CreateVideo`, `SaveVideo`.

### Model files

| Folder (ComfyUI `models/`) | File | Used for | Set by |
|----------------------------|------|----------|--------|
| `diffusion_models/` | a Qwen-Image 2.1-family checkpoint | pictures | `COMFYUI_PICTURE_MODEL` |
| `text_encoders/` | `qwen3vl_8b_int8_convrot.safetensors` | pictures | fixed in code |
| `vae/` | `qwen_image_2.1_vae_bf16.safetensors` | pictures | fixed in code |
| `loras/` | optional style LoRA | pictures | `COMFYUI_PICTURE_LORA` (+ `_STRENGTH`) |
| `diffusion_models/` | `wan2.2_ti2v_5B_fp16.safetensors` | videos | `COMFYUI_VIDEO_MODEL` |
| `text_encoders/` | `umt5_xxl_fp8_e4m3fn_scaled.safetensors` | videos | fixed in code |
| `vae/` | `wan2.2_vae.safetensors` | videos | fixed in code |

The fixed files come from Comfy-Org's repackaged repos on Hugging Face
(`Comfy-Org/Qwen-Image-2.1`, `Comfy-Org/Wan_2.2_ComfyUI_Repackaged`). Model
file names live in `.env`, never in the repo. Leave `COMFYUI_PICTURE_MODEL`
empty for videos only, or `COMFYUI_VIDEO_MODEL` empty for pictures only. A
24 GB card runs either graph; 16 GB is not tested.

### Network

ComfyUI has **no login**. Anyone who reaches it can queue work, read every
queued graph (prompts included), and download inputs and outputs.

- Run it on loopback (`--listen 127.0.0.1`, never `0.0.0.0`) and publish it
  on the tailnet with Tailscale Serve:
  `sudo tailscale serve --bg --https=8188 http://127.0.0.1:8188`. Never
  Funnel.
- Jess reaches it as `https://<box>.<tailnet>.ts.net:8188`. Containers can't
  resolve MagicDNS names, so `COMFYUI_CONNECT_IP` (the box's `100.x` Tailscale
  IP) pins the address, while TLS still checks the certificate against the
  host name. If the box re-joins the tailnet and gets a new IP, update
  `COMFYUI_CONNECT_IP`: until then every request fails the certificate check
  (`unreachable`).
- The orchestrator reaches the box through Docker's `FORWARD` path (container
  → tailnet). A container → LAN firewall on that path (planned, not
  installed) must allow the box's Tailscale IP and port 8188 in its host
  config, never the repo, or every job reports `unreachable`. The
  `jess-docker-input` INPUT allow-list doesn't touch this traffic.

### Recommended on the box

- **`--disable-metadata`.** ComfyUI writes the whole graph, the prompt
  included, into every output: PNG text chunks, MP4 metadata. Jess's own copy
  is cleaned anyway (see Privacy below), but the box's copies in
  `output/jess/` keep it. The flag turns that off for every app on the box,
  so ComfyUI's "drag a PNG back in to reload its workflow" stops working
  there too.
- **Prune Jess's folders.** ComfyUI never deletes anything. Jess's outputs go
  to `output/jess/` and the start photos (re-encoded, see below) to
  `input/jess/`. A daily timer or cron line on the box keeps them short:
  `find <comfyui>/output/jess <comfyui>/input/jess -type f -mtime +7 -delete`.

## Turning it on (Jupiter)

1. Put the model files on the box (table above) and check that ComfyUI
   answers: `curl -s https://<box>.<tailnet>.ts.net:8188/system_stats` from a
   tailnet device.
2. In Jupiter's `.env`:

   ```bash
   COMFYUI_ENABLED=true
   COMFYUI_URL=https://<box>.<tailnet>.ts.net:8188
   COMFYUI_CONNECT_IP=<box's 100.x Tailscale IP>
   COMFYUI_PICTURE_MODEL=<checkpoint file name>
   COMFYUI_PICTURE_LORA=<optional LoRA file name>
   ```

   `COMFYUI_URL` is the server root (no path). The other knobs have working
   defaults (`docs/ENV_VARS.md`).
3. `docker compose up -d --force-recreate orchestrator` (settings are read at
   process start).
4. Check:
   - `docker logs brain-orchestrator 2>&1 | grep -E 'COMFYUI|\[MEDIA\]|\[SERVICES\]'`:
     no `disabling make_media` line, and `comfyui` under healthy services.
   - `curl -s localhost:8888/metrics | grep bgw_media_jobs_total` shows the
     series.
   - Ask Jess for a picture in dashboard chat: a card arrives about a minute
     later, and `bgw_media_jobs_total{outcome="done"}` goes up by one.
5. With the satellite or other voice clients: the schema adds ~1.4 KB to
   every voice turn's prompt. Compare voice first-word latency before and
   after (`monitoring/README.md` → Voice latency + TTFT).

**Rollback:** `COMFYUI_ENABLED=false`, force-recreate the orchestrator. Queued
rows stay as they are (harmless). Delete `data/app/generated_media/` by hand to
remove the files at once; otherwise they stay until you turn it back on (the
prune runs only while the feature is on).

## Using it

- "Make me a picture of…", "draw…", "paint…", "generate a wallpaper with…",
  "make a 3 second video of…". Shape: portrait for people, landscape for
  scenes, square for pictures only. Length 1-5 s, default 3.
- "Animate this photo" / "turn this photo into a video" right after sharing a
  photo in chat: the video starts from that photo (the last one shared,
  JPEG / PNG / WebP, held in memory only, so a restart forgets it).
- The card shows a thumbnail; tap it for the full size (videos play, muted
  and looping). **Save** opens the share sheet on a phone ("Save Image" /
  "Save Video" puts it in Photos) or downloads on a computer. The card clears
  after a day or on "Got it"; Jess keeps the file for `COMFYUI_KEEP_DAYS`
  (default 7), and nothing else in the dashboard shows it.

## Safety and privacy

- **Asked for, not injected.** `make_media` is a gated write
  (`tool_intent.py`, family `media`). After an email, a web page or a photo's
  text has been read in the same turn, it runs only when the user's own
  message asks for a picture or video in so many words ("make me a picture
  of…", "animate this photo"), or says yes to Jess's own offer of one: "Want
  me to make a picture of it?", or a do-over of the last one, which she offers
  when the user shares a picture back. "Want me to redo the picture with …?"
  counts at any time ("redo the receipt photo?" doesn't); "Want me to redo it…?", "another version?", or "try
  again?" next to a picture word only within an hour of a picture or video and
  when the offer names nothing else. A photo word alone never counts (the
  user's shared photo is usually what made the turn strict): "I couldn't read
  the photo. Want me to try again?" opens nothing. "Show me the photos from
  that email" or "log this photo as lunch" don't count, and nor does the
  user's own "try again" on such a turn. When it refuses, Jess is told to ask
  naming the picture or to have the user say it, never that any other message
  will run it (her prompt also asks her to say where an idea came from: soft
  guidance, not a control). Known limit: within an hour of a picture or video,
  a yes to a do-over of "it" (about a draft too) or to "try again?" after a
  sentence naming the user's photo lets make_media run that turn.
- **Content screen (a backstop, not a control).** A prompt that names
  someone young (child, kid, teen, girl, boy, son, daughter, an age under 18, …)
  gets the safe variant: no LoRA, and nudity terms in the negative prompt. With
  sexual words or clothes coming off as well it is refused. A video from a
  photo shows a real person, so it always gets the safe variant and refuses
  the same words. The prompt is Unicode-normalized before the check, and
  ComfyUI gets that same text, so full-width letters, hidden characters and
  look-alike letters don't slip a word past it. These are word lists
  (English plus a few Chinese, Japanese and Korean terms): a reworded or
  spelled-apart prompt gets through, and the photo itself isn't looked at.
  Adult content of fictional adults is not filtered.
- **What is kept where:**

| Where | What | How long |
|-------|------|----------|
| Jupiter `COMFYUI_MEDIA_DIR` (`data/app/generated_media/`) | The pictures and videos, without the prompt (PNG text chunks dropped, MP4 metadata boxes blanked) | `COMFYUI_KEEP_DAYS` (default 7). Not in the nightly backup (`docs/BACKUP.md`) |
| Jupiter `brain_state.db` → `media_jobs` | id, kind, ComfyUI job id, status, file name, error code. Never the prompt | Rows pruned with the files |
| The box, `output/jess/` | ComfyUI's own copy, with the prompt in its metadata unless `--disable-metadata` | Until pruned on the box |
| The box, `input/jess/` | Start photos, re-encoded on Jupiter first: EXIF (GPS too) dropped, at most 1280 px | Until pruned on the box |
| The box, ComfyUI memory | The queued graph (prompt included), visible on `/queue` and then `/history` | Until Jess collects the job or gives up on it and deletes it from `/history`. A job still running at its deadline, or one ComfyUI reports later than a `lost` / crashed watcher, stays in `/history` until ComfyUI restarts |
| The phone | Nothing unless Save is used (`/api/media` is sent `no-store`) | — |

- **Logs** carry job ids, kinds, sizes, durations and error codes only, never
  the prompt.

## Troubleshooting

| Symptom | Meaning | Fix |
|---------|---------|-----|
| "The image box isn't answering" (`unreachable`) | No connection, or the certificate check failed | Box off or ComfyUI down; Tailscale Serve not running; `COMFYUI_CONNECT_IP` stale; the container → LAN firewall dropping it |
| "doesn't have a model file named in Jess's settings" (`rejected_models`) | ComfyUI refused the graph: a file isn't in its model lists | Compare `.env` with the box's `models/` folders and the table above; WARNING `[MEDIA] ComfyUI refused the graph: … ['value_not_in_list']` |
| "took too long" card (`timeout`) | Past the deadline: the queue held other work first, or the box is slow | A pending job is taken off the queue; a running one finishes on the box but isn't collected |
| "The image box restarted" card (`lost`) | ComfyUI forgot the job (not queued, not in history, three checks in a row) | Ask again |
| "already being made" (`busy`) | `COMFYUI_MAX_PENDING` jobs in flight | Wait for the cards |
| "doesn't make sexual or nude pictures … of anyone young" (`unsafe`) | The content screen refused the prompt | Working as intended. An adult prompt that says "girl" trips it: say "woman" |

## Known limits

- The content screen is a word list (see above).
- A job still running at its deadline is left to finish on the box (an
  interrupt would also stop other apps' work).
- `bgw_service_healthy{service="comfyui"}` is checked at startup only. It is
  not a live signal, and nothing alerts on it.
- Anyone on the tailnet can read the box's queue, inputs and outputs (ComfyUI
  has no login).
- The schema promises the chat inbox; without the dashboard (HA Assist, the
  satellite with no dashboard open) the result still lands there only.
