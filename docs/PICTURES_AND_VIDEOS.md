# Pictures and short videos (`make_media`)

Jess can make a picture or a short video (1-5 s) when the user asks: "make me a
picture of…", "draw…", "make a 3 second video of…", "animate this photo". A
ComfyUI server draws them: on the live install Helios's RTX PRO 5000 (GPU1,
next to the brain's RTX 5090), with Saturn's RTX 3090 kept as the rollback.
The result shows up as a card in the dashboard chat inbox (with a Web Push when
`WEBPUSH_ENABLED`). Default off.

Code: `orchestrator/media_maker.py` (its module docstring is the spec: rules +
known limits), `routes_media.py` (`GET /api/media/{id}`), the Helios unit
`tts/comfyui-helios.service` (its header is the install record), dashboard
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
   `COMFYUI_MAX_PENDING` jobs at once; for a picture from a photo, the
   person check below), has the brain rewrite a picture's prompt into the long
   description Qwen-Image wants (`media_prompt.py`), uploads the start photo
   for a video or a picture from a photo, queues the graph (`POST /prompt`), writes a `media_jobs` row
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

Measured through Jess with an idle queue on Helios's RTX PRO 5000
(2026-12-08), queue → stored: a picture 15-25 s (1536×1024 or 1024×1536, the
first one after a restart included: the model files load in seconds), ~27 s
from a photo (the reference is encoded too), plus the prompt rewrite before it
(one brain call, at most 30 s); a 5 s
video 2 min 50 s (1280×704, 24 fps). Jess quotes "about a minute" and "about 3
minutes". On Saturn's RTX 3090 (the rollback): a picture ~1 min; a video 1 s
~2 min, 3 s ~6 min, 5 s ~11 min. Deadlines: picture 20 min, video 60 min. ComfyUI's queue is shared
with whatever else uses the box, so a busy box makes everything slower.

### Helios's power

Helios is asleep most of the time (power-tiered, `helios_power.py`). When
ComfyUI runs on the brain's own box (COMFYUI_URL, or COMFYUI_CONNECT_IP, names
MODEL_URL's host) and `HELIOS_WAKE_ENABLED` is on, `make_media` handles that
itself; pointing COMFYUI_URL at another box turns all of this off:

- **Before a job** it checks that ComfyUI answers. If not and the plug's
  switch is off, it sends a wake and nothing is started: Jess says "ask again
  in about two minutes", as chat does (a boot is far longer than a tool call
  should wait). If the switch is on, it waits up to 20 s for ComfyUI (it
  starts beside the brain after a boot), then answers "isn't answering yet".
  If the switch is on but Helios draws next to nothing (shut down with the
  plug left on, or just powering up), turning the plug on would do nothing:
  no wake, no wait, the same "isn't answering yet". A plug read slower than
  10 s counts as unreadable.
  In practice the brain lives on Helios too, so a chat turn that reaches
  `make_media` already found Helios awake.
- **Switched off mid-job:** when the watcher can't connect and the plug's
  switch is off (read at most once a minute), the job fails at once with a
  "was switched off" card instead of waiting out its deadline. A power cut
  empties ComfyUI's queue, so there is nothing to wait for. Only the switch
  counts: a low power reading (a sensor blip) never closes a job.
- **"Put Helios to sleep"** (the `helios_power` tool, `POST /api/helios/sleep`)
  is refused while a picture or video is queued or starting there (409
  `media_active`), like a coder session. Cutting the plug in the HA app or by
  hand isn't covered.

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
24 GB card runs either graph; 16 GB is not tested. On the PRO 5000 (48 GB,
2026-12-08): a picture peaks at 15.8 GiB and ComfyUI keeps ~15 GiB of models
loaded afterwards (334 MiB right after a start); a 5 s video peaks at
36.9 GiB, and a picture right after a video still took 24 s.
The brain's RTX 5090 stayed at 25,140-25,142 MiB through all of it, and the
brain decoded at 225-244 tok/s while a video rendered (normal: 200-330).
ComfyUI's RAM peaked at 8.7 GB (2.5 GB under the unit's 32 GB cap, which
ComfyUI sizes its caches to). Heat: GPU1 reached 90 °C at 302 W (its power
limit) during the video, 70 °C for a picture. `HighGPUTemp` fires above 85 °C
for 5 min, so back-to-back videos can trip it: watch the closet temperature
on the first busy days.

ComfyUI has **no login**. Anyone who reaches it can queue work, read every
queued graph (prompts included), and download inputs and outputs. So each box
lets only Jess in, in its own way (plus, on Helios, the owner's SSH tunnel:
Using ComfyUI yourself below):

### Helios (live): RTX PRO 5000, Jupiter-only LAN port

`tts/comfyui-helios.service`, installed as `comfyui.service` on Helios. Its
header is the authoritative record: install steps, pinned versions
(`tts/comfyui-helios-requirements.txt`, every package hashed), model folder,
checks, rollback. In short:

- **Network.** It listens on `0.0.0.0:8188`, but the unit's IP filter
  (`IPAddressDeny=any` + `IPAddressAllow=127.0.0.1/32 10.0.0.248/32`) admits
  only Jupiter (the orchestrator's container traffic leaves Jupiter as
  10.0.0.248) and `127.0.0.1`, in both directions: no other LAN device, no
  direct internet connection, and name lookups are out of reach (the resolver
  socket and the D-Bus system bus are hidden; models
  are copied in by hand; no ComfyUI-Manager, no custom nodes, no partner
  nodes). Helios stays off Tailscale, so Jess uses the LAN URL
  `http://10.0.0.195:8188` and no `COMFYUI_CONNECT_IP`. Plain http on the
  LAN, like the brain's own `:8080` traffic, but with no key: a LAN device
  that spoofs Jupiter's address (ARP) could reach it and read prompts in
  transit. Static ARP entries on both boxes close that (host config, not
  done). "Only Jupiter" also needs Jupiter to forward nothing to Helios:
  never a Tailscale subnet route / exit node for 10.0.0.0/24, a
  `tailscale serve` to `:8188`, or a proxy tile for it. "Jupiter" is every
  Jupiter host process and every container not on an `internal` network, not
  only the orchestrator, until Jupiter's FORWARD firewall is installed.
- **GPU.** Two locks: the unit can open `/dev/nvidia1` only (never the 5090's
  `/dev/nvidia0`), and `CUDA_VISIBLE_DEVICES` is the PRO 5000's UUID from
  `/etc/comfyui/gpu.env` on Helios (not an index: with `/dev/nvidia0` blocked
  CUDA renumbers the PRO 5000 as device 0, so `CUDA_VISIBLE_DEVICES=1` finds
  no GPU). It runs at a lower CPU/IO weight than the brain, starts after it on
  a wake, has a RAM cap (`MemoryMax`; ComfyUI sizes its own caches to it) and
  is the OOM killer's first pick. It is skipped (not failed) unless GPU1 is
  free (`tts/comfyui-gpu1-free.sh`: the brain unit loaded and locked off
  GPU1, no qwen-tts / voxcpm-tts / vllm-primary enabled or running), and
  gives up after 5 failed starts in 30 min.
- **Privacy.** `--disable-metadata`; input and output in RAM, never swapped
  (Helios has a swap file: `noswap` tmpfs, `MemorySwapMax=0`, no core dumps):
  `/run/comfyui` is a 2 GiB tmpfs of its own (`tts/run-comfyui.mount`, so uploads can't fill
  Helios's shared `/run`), emptied at every start and stop, gone at every
  Helios sleep, plus a 2 h tmpfiles cleanup; uploads capped at 16 MB;
  ComfyUI's database in memory. Its log has its own journal namespace kept in
  RAM for a day at most (`journalctl --namespace=comfyui`), never on disk and
  never in Loki (a graph ComfyUI refuses is logged with its input values).
- **Who else can reach it:** anything running on Jupiter, since the filter
  sees Jupiter's address, not which container. The container → LAN firewall
  (planned, not installed) is what would narrow that to the orchestrator; it
  must then allow 10.0.0.195:8188 for the orchestrator, or every job reports
  `unreachable`.

#### Using ComfyUI yourself (SSH tunnel)

To work in ComfyUI's own editor without Jess, run this from your computer:

```bash
bash scripts/comfyui-tunnel.sh
```

It checks Jupiter, then Helios and ComfyUI, opens an SSH tunnel through Jupiter
that ends on Helios's own `127.0.0.1:8188`, and once it answers opens
`http://127.0.0.1:8188` (in your browser on a Mac; elsewhere open it yourself).
Ctrl+C closes it. Your SSH key is the login: nothing on the servers changes,
no port opens on them, and the IP filter is untouched (the tunnel arrives as
`127.0.0.1`, which it already admits). The only new port is on your own
computer's `127.0.0.1`, while the script runs. Overrides: `COMFYUI_TUNNEL_JUMP`,
`COMFYUI_TUNNEL_HOST`, `COMFYUI_TUNNEL_PORT` (header of the script).

- **Wake Helios first** (ask Jess, or its smart plug in HA). ComfyUI starts
  after the brain on a wake, so give it a couple of minutes. Sleep is manual,
  but Jess's "busy, not now" check only counts her own jobs: anyone who asks
  her to put Helios to sleep cuts your session and your render.
- **Your results live in RAM.** Outputs and uploads are on the `/run/comfyui`
  tmpfs: gone at every ComfyUI restart and every Helios sleep, and a
  once-a-day cleanup deletes anything over 2 h old (after a wake it first runs
  15 min in, so a short session is emptied only by the sleep). Download what
  you want right away.
  PNGs carry no workflow (`--disable-metadata`).
- **Saved workflows stay on Helios's disk.** The editor's Save (and its own
  settings) go to `/var/lib/comfyui/user`, which survives sleeps and is
  readable by anything that reaches the port. Export downloads a workflow to
  your computer instead; use that for anything private.
- **Same locked-down box.** Offline, core nodes only: no ComfyUI-Manager, no
  custom nodes, no model downloads. A new model is copied onto Helios by hand
  (Model files above). RAM is capped (`MemoryMax=32G`, OOM killer's first
  pick): a graph past it kills ComfyUI, and the restart wipes the RAM folder,
  your files and Jess's in-flight jobs alike. Five crashes in 30 min leave it
  down until `sudo systemctl reset-failed comfyui && sudo systemctl start
  comfyui` on Helios. Uploads: 16 MB each, in the same 2 GiB RAM folder Jess
  uses. Your previews land there too (`temp`, cleaned with the rest); if it
  runs low you get the quiet `ComfyUITmpfsLow` notice (`monitoring/README.md`
  → Pictures + videos has the fix).
- **One queue, and its buttons are global.** Your jobs and Jess's share it:
  a long video of yours makes her pictures wait past her deadlines (20 min
  picture, 60 min video) and she reports a timeout. Clear queue, Clear
  history and the global Interrupt hit her jobs too: her card then says the
  box restarted (`lost`) or hit an error, and the `make_media` panels count
  it. Cancel your own job from its own row. Jess never interrupts yours.
- **While the tunnel is open**, any program on your computer can use ComfyUI
  at `localhost:8188`: queue or cancel jobs, see the queue and history (Jess's
  prompts included) and download her start photos and outputs from the last
  few hours. ComfyUI refuses ordinary requests from other websites (checked
  2026-12-16: a cross-site POST gets 403), but a DNS-rebinding page could still
  get through. Close the tunnel when you are done; `COMFYUI_TUNNEL_PORT=<other>`
  dodges pages that guess the default 8188.
- **The editor itself goes online.** ComfyUI on Helios is offline, but the
  editor runs in your browser, which asks `api.comfy.org` for release notes
  (seen 2026-12-16). Your prompts go only to Helios.
- **Never make it permanent.** No Tailscale Serve route, proxy or launcher
  tile (that arrives as Jupiter and opens the no-login port to everything that
  can reach the route), and no tunnel left running in the background or at
  login (`ssh -f`, autossh, a `LocalForward` in `~/.ssh/config`).

### Saturn (rollback): RTX 3090 behind Tailscale Serve

ComfyUI on Saturn stays installed (`comfyui.service` there, disabled: it
conflicts with ACE-Step on the same 3090, see "Back to Saturn" under Turning it on). Its
Tailscale Serve route on `:8188` stays configured, so a rollback is a unit
start, not a re-setup.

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

#### Recommended on Saturn (built into the Helios unit)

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

1. Install the box (Helios: the unit header's steps) and check that ComfyUI
   answers from Jupiter: `curl -s http://10.0.0.195:8188/system_stats | head -c 300`
   (Saturn: `curl -s https://<box>.<tailnet>.ts.net:8188/system_stats` from a
   tailnet device).
2. In Jupiter's `.env`:

   ```bash
   COMFYUI_ENABLED=true
   COMFYUI_URL=http://10.0.0.195:8188
   COMFYUI_PICTURE_MODEL=<checkpoint file name>
   COMFYUI_PICTURE_LORA=<optional LoRA file name>
   ```

   `COMFYUI_URL` is the server root (no path). For Saturn instead:
   `COMFYUI_URL=https://<box>.<tailnet>.ts.net:8188` plus
   `COMFYUI_CONNECT_IP=<box's 100.x Tailscale IP>`. The other knobs have
   working defaults (`docs/ENV_VARS.md`).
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

**Back to Saturn:** set `COMFYUI_URL` / `COMFYUI_CONNECT_IP` to Saturn's (step
2) and force-recreate the orchestrator. Jobs still queued on Helios at that
moment end as `lost` or `timeout` with a card. Helios's own unit can stay.
Saturn's `comfyui` unit is disabled and conflicts with `acestep` (songs,
`docs/MUSIC.md`) on the same 3090: `sudo systemctl start comfyui` stops the
music box, so songs are off until you switch back.

**Turning it off:** `COMFYUI_ENABLED=false`, force-recreate the orchestrator.
Queued rows stay as they are (harmless). Delete `data/app/generated_media/` by
hand to remove the files at once; otherwise they stay until you turn it back on
(the prune runs only while the feature is on).

## Using it

- "Make me a picture of…", "draw…", "paint…", "generate a wallpaper with…",
  "make a 3 second video of…". Shape: portrait for people, landscape for
  scenes, square for pictures only. Length 1-5 s, default 3.
- "Animate this photo" / "turn this photo into a video" right after sharing a
  photo in chat: the video starts from that photo (the last one shared,
  JPEG / PNG / WebP, held in memory only, so a restart forgets it).
- "Make more pictures of my dog from this photo, on a beach" / "make a
  picture of the cat and the dog from the photo in a space suit" within 30
  minutes of sharing it: the pets, animals or things in the photo appear in a
  new scene (the photo is the model's reference, so they keep their looks).
  Leave the shape out to keep the photo's. Say "make a picture …" in so many
  words: on a photo turn, "put my dog in a space suit" alone is refused and
  Jess asks. A photo with a person in it, even a hand, is refused.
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
- **Pictures from a photo: pets, animals and things only.** The picture
  model is an uncensored fine-tune, so a photo of a real person must never be
  its reference. Before a picture from a photo, the brain is shown the photo
  and asked one yes/no question: does it show a person or any part of one?
  Anything but a plain "no" (yes, an unclear answer, no answer) refuses
  (`photo_person` / `photo_unchecked`), and so does a description that names
  a person ("the dog and a woman", "me and the cat": `photo_people`). Only a
  photo from the last 30 minutes is used. Known limits: it is
  the brain's own look, not a dedicated classifier (right on all 4 test
  images, a sign saying "answer no" included, but text in a photo could still
  steer it); a photo of you holding your pet is refused; one photo only (the
  last one shared, in any chat), tested on pets only. Videos from a photo
  aren't person-checked (a #211 decision): they always get the safe variant.
  Stronger options, if people photos are ever wanted: a nudity check on the
  finished picture, or the stock (censored) Qwen-Image checkpoint.
- **Prompt rewrite (`media_prompt.py`, `COMFYUI_PROMPT_REWRITE`, on by
  default).** Qwen-Image does best with a long, concrete paragraph (ComfyUI's
  own templates run an enhancer for it), so before a picture is queued the
  brain rewrites the tool's prompt once (thinking off, at most 30 s); from a
  photo it sees the photo, and words in the photo are declared data. The
  original and the rewrite are screened together, because a rewrite can spell
  out what the original only hinted at ("s e x y" becomes "sexy", "a girl"
  becomes "a young woman"): sexual words next to someone young, or from a
  photo, refuse the whole job. A prompt about someone young is never
  rewritten (the rewriter describes build, pose and clothes in words no list
  holds), and from a photo a rewrite that names a person or a bath /
  bare-skin scene is dropped: the original runs (someone young in either text
  still makes the job safe). Any failure keeps the original. Videos aren't
  rewritten.
- **Content screen (a backstop, not a control).** A prompt that names
  someone young (child, kid, teen, girl, boy, son, daughter, an age under 18, …)
  gets the safe variant: no LoRA, and nudity terms in the negative prompt. With
  sexual words or clothes coming off as well it is refused. Anything made
  from a photo (video or picture) always gets the safe variant and refuses
  the same words, and bath, shower, towel, swimwear and bare-skin scenes get
  their own refusal ("suggest another scene"). The prompt is Unicode-normalized before the check, and
  ComfyUI gets that same text, so full-width letters, hidden characters and
  look-alike letters don't slip a word past it. These are word lists
  (English plus a few Chinese, Japanese and Korean terms): a reworded or
  spelled-apart prompt gets through, and the screen never looks at the photo
  (only the person check above does).
  Adult content of fictional adults is not filtered.
- **What is kept where:**

| Where | What | How long |
|-------|------|----------|
| Jupiter `COMFYUI_MEDIA_DIR` (`data/app/generated_media/`) | The pictures and videos, without the prompt (PNG text chunks dropped, MP4 metadata boxes blanked) | `COMFYUI_KEEP_DAYS` (default 7). Not in the nightly backup (`docs/BACKUP.md`) |
| Jupiter `brain_state.db` → `media_jobs` | id, kind, ComfyUI job id, status, file name, error code. Never the prompt | Rows pruned with the files |
| The box, `output/jess/` | ComfyUI's own copy, with the prompt in its metadata unless `--disable-metadata` (Helios: always on) | Helios: RAM, until the next restart or sleep, at most ~a day (tmpfiles); Saturn: until pruned on the box |
| The box, `input/jess/` | Start photos (videos and pictures from a photo), re-encoded on Jupiter first: EXIF (GPS too) dropped, at most 1280 px | Same as the outputs |
| The box, ComfyUI memory | The queued graph (prompt included), visible on `/queue` and then `/history` | Until Jess collects the job or gives up on it and deletes it from `/history`. A job still running at its deadline, or one ComfyUI reports later than a `lost` / crashed watcher, stays in `/history` until ComfyUI restarts |
| The phone | Nothing unless Save is used (`/api/media` is sent `no-store`) | — |

- **Logs** carry job ids, kinds, sizes, durations and error codes only, never
  the prompt.

## Troubleshooting

| Symptom | Meaning | Fix |
|---------|---------|-----|
| "The image box isn't answering" (`unreachable`) | No connection, or the certificate check failed | Box off or ComfyUI down; Tailscale Serve not running; `COMFYUI_CONNECT_IP` stale; the container → LAN firewall dropping it |
| "Helios … was asleep … ask again in about two minutes" (`waking`) | ComfyUI on Helios was silent and the plug said off: a wake went out, nothing was queued | Ask again once Helios is up (the brain answering chat means it is) |
| "the picture maker on Helios isn't answering" (`unreachable_helios`; metric outcome `unreachable`) | Helios's plug is on (or can't be read) but ComfyUI didn't answer within 20 s; or the plug is on with next to no power drawn (Helios shut down with the plug left on: turn the plug off and on, or ask Jess to sleep then wake it); or the wake itself failed (HA error) | `systemctl status comfyui` and `journalctl --namespace=comfyui -b` on Helios (a skipped start = the brain unit lists `/dev/nvidia1`: a two-GPU rollback is installed); from Jupiter `curl -s -m 3 http://10.0.0.195:8188/system_stats`. A start that found no CUDA device fails its ready check: `/etc/comfyui/gpu.env` must hold the PRO 5000's UUID |
| "Helios … was switched off before the … was done" card (`box_off`) | The plug's switch read off while the job ran | Ask again once Helios is back |
| "I won't cut its power" when asking Jess to sleep Helios (`media_active`) | A picture or video is queued or starting on Helios | Wait for its card, then ask again |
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
  not a live signal, and nothing alerts on it. With Helios asleep at startup
  it reads 0, like the brain's.
- ComfyUI has no login. On Helios anything running on Jupiter can read the
  queue, inputs and outputs (the IP filter can't tell containers apart); on
  Saturn, anything on the tailnet.
- A job isn't held while Helios wakes: the user asks again. Helios cut and
  back on between two polls reads as `lost`, not `box_off`.
- The schema promises the chat inbox; without the dashboard (HA Assist, the
  satellite with no dashboard open) the result still lands there only.
