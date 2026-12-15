# Light Phone bridge

The "Jess" tool on a Light Phone III is a separate Kotlin repo, built with Light's SDK. It talks to one API, `/light/v1/*`. From the phone you can:
- chat with Jess, by typing or by voice (tap to talk; Jess answers out loud);
- see today's and tomorrow's events from the merged calendar (home + work), with an alarm-style heads-up 10 minutes before each timed event (scheduled on the phone);
- see and clear inbox cards (reminders, selfcare nudges, briefings, finished pictures and songs);
- open the pictures, videos and songs Jess made (see [What Jess made](#what-jess-made));
- send Jess a photo from the phone's album with a typed or spoken question (see [Photos](#photos));
- set and cancel reminders;
- run a few Home Assistant shortcuts, and switch or dim room lights (see [Rooms](#rooms));
- see how many messages wait (a quiet "3 new messages" line on Home, unmuted conversations only); reading and answering them is the Comms app below.

Single-purpose tools sit next to Jess in the Toolbox, each its own app (see [Tools](#tools)):
- **Shopping**: the shopping lists, as a big-tick checklist.
- **Workout** (Workout 1.0.0): today's gym session, one set at a time, with a rest timer that buzzes, and logging that works with no signal.
- **Pantry**: the kitchen stock (fridge, freezer, pantry, spice rack): used one, it's out (onto the grocery list), got more, add by typing.
- **Comms** (Comms 1.2.0): messages (iMessage, Signal and WhatsApp; rows say which service when the list mixes them): every conversation, read, reply by typing (also with no signal), mute, remove a conversation from the Light (the iPhone and Mac keep it). Needs `MESSAGES_ENABLED`: `docs/MESSAGES.md`.

Default off (`LIGHT_ENABLED=false`).

## How it is exposed

```
Light Phone ──HTTPS──▶ Tailscale Funnel (Jupiter :10000)
                         └▶ 127.0.0.1:8099 ─▶ light-edge (Caddy, profile "light")
                                               └▶ orchestrator:8888 over light-edge-net
                                                    /light/v1/* only, LIGHT_TOKEN only
orchestrator ──empty POST──▶ Light's UnifiedPush gateway ──▶ phone wakes, GET /light/v1/sync
```

This is the only part of Brain Gateway meant to be reachable from the internet. Everything else stays tailnet-only. Five layers keep it narrow:

1. **Funnel** publishes one port (10000). Funnel only allows 443, 8443 and 10000, and on Jupiter the other two are tailnet-only Tailscale Serve ports: 443 is the dashboard, 8443 is the whole orchestrator API. **Never funnel 443 or 8443.**
2. **Caddy** (`deploy/light-edge/Caddyfile`):
   - forwards `/light/v1/*` (GET, POST, DELETE, ≤ 16 KB) and answers 404 to everything else. The two exceptions to 16 KB, POST on exact paths only, are `/light/v1/voice/turn` (≤ 1 MB, the tap-to-talk clip) and `/light/v1/photos` (≤ 1 MB, one JPEG). The orchestrator holds them to `light_voice.max_body()` and `LIGHT_PHOTO_MAX_BYTES`, gives every other path, method or spelling 16 KB, and refuses any `/light/` request that carries `Transfer-Encoding` (411), so every body has a checked length;
   - takes request headers up to 16 KB (`max_header_size`): the phone sends a few short ones;
   - has header/body/idle timeouts and no access log;
   - runs read-only with `cap_drop: ALL` and pids/memory/CPU limits.
3. **Edge confinement** (`orchestrator/light_auth.py`, checked first in `BearerAuthMiddleware`):
   - A request "came through the proxy" if it arrived on the orchestrator's own light-edge-net address (`LIGHT_EDGE_ADDRESS`) or its peer is in `LIGHT_EDGE_SUBNET`.
   - Such a request reaches `/light/v1/*` and nothing else. Everything else is a 404: `/health`, `/api/*` (even with a valid API_TOKEN, including `/api/light/*`), speaker audio, reminder taps.
   - `light-edge-net` is internal with `gateway_mode_ipv4: isolated`. Its only members are Caddy and the orchestrator.
   - At startup the orchestrator checks that it holds `LIGHT_EDGE_ADDRESS`. If not, it turns the bridge off with an ERROR (alert `LightBridgeOff`).
4. **Scoped token:**
   - `/light/*` accepts `LIGHT_TOKEN` (and `LIGHT_PREVIOUS_TOKEN` during a rotation) and nothing else. API_TOKEN opens nothing under `/light/`; LIGHT_TOKEN opens nothing outside it.
   - The token is checked first, so a valid token is never locked out.
   - After more than 20 bad tokens in a minute, further bad tokens get 429 for 15 minutes without being counted again (alert `LightAuthLockout`).
   - A valid token gets 120 requests a minute per phone. Edge traffic skips the per-IP limiter, which would otherwise put the phone and every internet caller in one bucket.
5. **Owner approval:**
   - A new phone (a new `X-Light-Device` id) is approved only inside a pairing window. `scripts/light_pair.py` opens the window just before it shows the QR, and the window closes after the first approval.
   - The script then prints the approved phone's id: compare it with the id the tool shows.
   - Outside a window the phone waits as pending (every route answers 409 `not_approved`, and `POST /device` carries no `features`, so it can't learn what this Jupiter offers) and can't unpair itself. The dashboard inbox gets a "A new Light Phone wants to pair" card, at most one an hour.
   - A second new phone arriving right after a window was used gets a loud card: one of the two isn't yours.
   - Limits against churn: at most 3 new device ids an hour, at most 2 pending, at most 8 devices. Each tool on the phone (Jess, Shopping, …) pairs as its own device.
   - No window can be opened while `LIGHT_PREVIOUS_TOKEN` is set, so the old token can't race a re-pair.
   - So a leaked LIGHT_TOKEN alone opens nothing.

What an approved phone can do:
- **Chat** goes through `/v1/chat/completions` (`light_chat.py`), the same relay as Telegram. So the phone has **full Jess**, behind the same `ha_intent` / `tool_intent` / `ha_guard` gates as every other channel.
- **Shortcuts** and **rooms** can only use entries from `LIGHT_SHORTCUTS_PATH`, each call checked by `ha_guard`.
- **Tool devices** (Shopping, Pantry, …) get the same whole `/light/v1` surface as Jess, except Budget's routes, which only the Budget app's own pairing may call (`light_devices.tool`). So any approved device can also change the pantry and the grocery list.
- **Inbox cards** resolve through `reminder_actions` (`via="light"`).
- The self-audit digest (an ops report built from logs) stays off the phone.

## Push

LightOS gives each tool a UnifiedPush endpoint (in principle: sideloaded apps get none yet, Known limits). When a new inbox card appears (`inbox.notify`), a chat reply misses its request (that phone only), or a new message raises the unread count (Jess apps only, `light_push.is_jess_app`; at most one per 2 min, none while Jess is muted: `docs/MESSAGES.md` → Waking the phone), the orchestrator POSTs to that endpoint (`light_push.py`):
- The POST has an **empty body and no Content-Type**. Light's gateway drops payloads and has refused Content-Type (light-sdk #243).
- The phone wakes and fetches `GET /light/v1/sync`. So no reminder, reply or message text ever passes through Light's servers. Only a wake's time does: for messages wakes, Light could see when messages arrive (never from whom or how many).
- Endpoints must be https on a host in `LIGHT_PUSH_ALLOWED_HOSTS`, checked by the same guard as Web Push: no userinfo, no other port, both URL parsers agree on the host, redirects refused. Prefer exact hosts to `.suffix` entries.
- An endpoint that isn't allowed doesn't stop pairing. The phone registers without push (`push_error` in the answer) and polls instead.
- Wakes are debounced per phone, whatever their reason: a burst sends one wake, plus one trailing wake. The trailing wake is re-checked against the phone's current endpoint before it is sent.
- A 404/410 drops the endpoint (`push_state=gone`), but only if it's still the endpoint the wake went to.

The phone's banner (LightOS shows one notification per tool) follows Web Push's lock-screen rule (`webpush_manager.lock_screen_text`):
- briefings and medication nudges never show their text;
- `LIGHT_SHOW_TEXT=false` makes every banner generic;
- a chat reply's banner reads "Jess replied";
- from Jess 1.5.2 the app adds the unread messages count ("2 new messages · …", count only) and posts only for news, never for a lower count, and never for messages while `dnd` (Jess muted, `/sync`, Jess app only) is true (`docs/MESSAGES.md` → Waking the phone).

Reminder delivery counts the phone as reached only when all of these hold (`light_push.has_reachable_device`):
- the phone is approved;
- it has a push endpoint;
- it synced within the last 2 hours;
- its last wake didn't fail.

Otherwise the reminder retries like any undelivered one.

## Setup on Jupiter

1. **Token.** Generate one with `python3 -c "import secrets; print(secrets.token_urlsafe(32))"` and put it in `.env`:
   ```
   LIGHT_ENABLED=true
   LIGHT_TOKEN=<token>
   ```
   The validator turns the bridge off (one ERROR line ending `Light Phone bridge OFF.`, alert `LightBridgeOff`) if the token is shorter than 32 characters, equals another secret (API_TOKEN, the webhook / ntfy / model keys…), or `LIGHT_EDGE_*` don't parse.
2. **Push host.** Until push works, the phone polls every 15 minutes.
   - After pairing, the registration log line says whether the phone offered a push endpoint: `[LIGHT] Device <id8> registered (push none, …)` means LightOS gave the tool none; `(push push_not_configured, …)` or another error code means one was offered and refused. `--list` can't tell these apart: it shows `push=none (-)` for both.
   - Jupiter never shows the refused host: refused endpoints aren't stored, and logs only name the matching allow-list entry. Get the host of Light's push gateway from the phone side, then set `LIGHT_PUSH_ALLOWED_HOSTS=<that host>`, run `docker compose up -d --force-recreate orchestrator`, and reopen the tool.
3. **Shortcuts and rooms** (optional): write `data/app/light_shortcuts.yaml`. Format: the `light_shortcuts.py` docstring. See [Rooms](#rooms). A shortcut that plays sounds or music uses `service: play_media` with `data: {preset: <name>}` (a Settings → Media presets name); any other media id is refused by `ha_guard`.
4. **Edge.** Add `light` to `COMPOSE_PROFILES` in `.env`, then:
   ```
   docker compose --profile light up -d light-edge
   docker compose up -d --force-recreate orchestrator
   ```
   The recreate is what makes the orchestrator read the new `.env`. A plain `up -d orchestrator` does nothing here: `LIGHT_ENABLED`, `LIGHT_TOKEN` and the other app settings come from the mounted `/app/.env`, not the compose file, so compose sees no change. The deploy that shipped the bridge already joined the orchestrator to `light-edge-net`.

   CI never starts or recreates `light-edge`. After a change to the Caddyfile or the image pin, run:
   ```
   docker compose --profile light up -d --no-deps --force-recreate light-edge
   ```
5. **Funnel.** The tailnet policy must give Jupiter the `funnel` node attribute. Then:
   ```
   sudo tailscale funnel --bg --https=10000 http://127.0.0.1:8099
   ```
   Check with `tailscale funnel status`: only `:10000` may show "Funnel on". Never use 443 or 8443.
6. **Check from outside the tailnet** (phone on cellular, or any non-tailnet machine):
   ```
   curl -s https://<jupiter>.<tailnet>.ts.net:10000/light/v1/status \
     -H "Authorization: Bearer $LIGHT_TOKEN" -H "X-Light-Device: 00000000-0000-4000-8000-000000000000"
   ```
   - That should answer `409 not_registered`, which proves the token worked.
   - The same URL without the token: 401.
   - `/health`, `/api/inbox`, `/api/light/devices`, `/v1/models`: 404.
   - API_TOKEN on `/light/v1/status`: 401.
7. **Pair the phone** (opens a 10-minute window, then prints the QR into the renderer):
   ```
   python3 scripts/light_pair.py --url https://<jupiter>.<tailnet>.ts.net:10000/light/v1 | qrencode -t ansiutf8
   ```
   Scan it with the tool, then clear the terminal. The script refuses to print the token straight to a terminal.
   - **One run per tool.** The window closes after the first approval, so pair Jess, then run the script again for Shopping, and so on. The script prints the approved device's id and name (`<model> - Shopping`): check the id against the one the tool shows.
   - If a "Two Light Phones tried to pair at once" card names two of your own tools (a second tool scanned the same QR), `--approve` the second one rather than rotating the token.
   - **The QR is the token.** Run this in your own terminal on Jupiter. Where output is captured (an AI agent's shell, `ssh host '…'` without `-t`, `> file`, `| tee`, tmux/`script` logging), a text QR would land in that transcript or log. There, render a PNG instead, never print or view it in the capture, open it in an image viewer, and delete it afterwards. Keep it private and out of synced folders: `(umask 077; python3 scripts/light_pair.py --url … | qrencode -t PNG -o qr.png)`. A plain `> qr.png` would be readable by everyone on the box.
   - Keep the script directly on the left of the pipe, and don't merge stderr into it (`2>&1`). If the pipe to `qrencode` sits outside a subshell or a `{ }` group around the script, that wrapper keeps the pipe open until the script exits, so the QR only appears after the window has closed. If that happens, put `head -n 1 |` before `qrencode`.

Manage phones with:
```
python3 scripts/light_pair.py --list
python3 scripts/light_pair.py --approve <id8>
python3 scripts/light_pair.py --remove <id8>
```
- `--approve` is for a phone that registered outside a window.
- `--remove` frees a slot (8 devices, 2 pending max).
- An approved tool can also unpair itself (`DELETE /light/v1/device`).

Optional hardening, to keep Caddy from opening connections anywhere (it only needs to answer Funnel, and it reaches the orchestrator over `light-edge-net`):
```
sudo iptables -I DOCKER-USER -i br-jesslightin -j DROP
sudo iptables -I DOCKER-USER -i br-jesslightin -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
```
These rules don't survive a reboot unless you save them.

## Rotating the token / losing the phone

1. Set `LIGHT_PREVIOUS_TOKEN=<old>` and `LIGHT_TOKEN=<new>`.
2. Run `docker compose up -d --force-recreate orchestrator`. A startup WARNING says the old token still works.
3. Re-pair the phone with `python3 scripts/light_pair.py --url … --no-window | qrencode -t ansiutf8`. It's already approved, so it needs no window, and no window can be opened while the previous token is set. Re-pair **every tool** (Jess, Shopping, …): a tool left on the old token gets 401s once the previous token is cleared, and while Jess keeps calling no alert notices.
4. Clear `LIGHT_PREVIOUS_TOKEN` and recreate again.

For a lost phone:
- `scripts/light_pair.py --remove <id8>` cuts that phone off at once, even if the token still works. Remove **every row the phone owns**: `--list` shows one per tool (`<model> - Shopping`, …). Do this first when messaging is on: an approved phone reads 14 days of messages and can reply as you.
- Set a new `LIGHT_TOKEN` with no previous token, then run `docker compose up -d --force-recreate orchestrator`, so a finder can't re-pair either. Until the recreate, the old token still works.

To cut everything off at once:
- **Right away:** `sudo tailscale funnel --https=10000 off`. Nothing from the internet reaches the bridge after that, though a tailnet or LAN caller with the token still can until the step below.
- **To turn the bridge off:** set `LIGHT_ENABLED=false`, then run `docker compose up -d --force-recreate orchestrator`. Editing `.env` alone changes nothing: the orchestrator reads it once at start.

## API

Request and response shapes: `TECHNICAL_REFERENCE.md` → Light Phone API.

## Today

`GET /light/v1/today?days=1|2` is the same merged read as the dashboard and `check_calendar` (`calendar_sources`): home CalDAV plus the work calendar the iPhone pushes.
- `unavailable` names a source that couldn't be read, so a missing work calendar is never shown as a clear day. `work_synced_minutes` is the age of the iPhone's last work push; the phone warns past 12 h.
- Complete answers are cached 60 s (a Radicale read costs ~2 s). Titles and locations go to the approved phone as they are (`LIGHT_SHOW_TEXT` only shapes banners and the phone's own alerts).
- The phone schedules its own LightOS alerts 10 minutes before every timed event in the next 36 h and re-plans them after every sync. They fire without push, turn the screen on and come back until DISMISS.
- **Work freshness:** the work calendar reaches Jupiter only when the iPhone's Shortcut runs, which today means opening Calendar on the iPhone (iOS skipped the earlier time-of-day automation while the phone was locked: `docs/CALENDAR.md` → Work calendar: iPhone Shortcut). With the iPhone left at home, work events are as old as the last time someone opened Calendar there; the phone's "synced X ago" line says how old.

## Voice

Tap to talk on the phone; the phone detects silence, uploads the clip, and plays Jess's answer as it's synthesized (`light_voice.py`, its docstring is the spec):
1. `POST /voice/turn`: a 16 kHz (or 8 kHz) mono 16-bit WAV, ≤ `LIGHT_VOICE_MAX_SECONDS`, with `X-Client-Msg-Id` → 202 + job id. A retry with the same id gets the same job, before the body is read; a second turn while one runs gets 429 `busy`, also before the read.
2. **transcribing**: only a rebuilt PCM WAV (fresh header + the parsed samples) goes to STT on Helios, never the upload (ffmpeg probes its input). STT down and `HELIOS_WAKE_ENABLED` → wake (stage **waking**), wait up to `LIGHT_VOICE_STT_WAIT_SECONDS`.
3. **thinking**: a normal Light chat turn (`light_chat.start_turn(voice=True)`): same history, limits and brain-wake retry. The relay marks it with `X-Jess-Voice-Relay` (a per-process token), so the chat route runs it as a spoken turn (`is_voice`: short replies, the voice tool set). It does **not** count as voice in the house: announcements keep playing.
4. **speaking**: the reply is made speakable and synthesized sentence-chunk by chunk on Jupiter; each segment is served as soon as it's ready, with a 0-255 loudness envelope (50 fps) that drives the phone's KITT bars.
- `POST /voice/speak {chat_job_id}` speaks a reply the phone already has ("Hear it"). The phone never sends text to the TTS.
- Jobs are RAM only: 10 min, ≤ 20, ≤ 32 MB of speech, 1 running and 6 a minute per phone. If the phone stops polling, the reply still arrives as a chat reply in `/sync`.
- Failures end the job with `stt_down`, `tts_down`, `brain_error`, `busy` or `rate_limited` and a short message for the phone. One `[LIGHT] Voice job <id8> … ended <result> (<reason>)` line per job.
- A cold Helios wake makes the first voice turn take ~2-3 minutes (STT ~2 min after the plug, the brain ~30 s later).

## What Jess made

`routes_light_media.py` + `light_media.py` (its docstring is the spec). Needs `LIGHT_MEDIA_ENABLED` (default on; a typo reads as off). Pictures and videos also need `COMFYUI_ENABLED`, songs `MUSIC_ENABLED`: a kind that's off is neither listed nor served (with music off its files aren't pruned either). `features.media` tells the phone either kind is on.
- **Cards:** a finished picture, video or song card on `/sync` and `/inbox` carries `media: {type, id}` while its file is still on Jupiter. The phone shows **View** / **Play** on it; **GOT IT** in the viewer dismisses the card.
- **`GET /light/v1/media`:** the last 20 pictures, videos and songs whose files still exist (kept `COMFYUI_KEEP_DAYS` / `MUSIC_KEEP_DAYS`, 7 by default), newest first. Ids, types and times only: the rows keep no prompts.
- **`GET /light/v1/media/{id}`:** a picture as a JPEG re-encoded for the phone (≤ 1080 px, nothing but pixels; the stored PNG is ~3 MB) or a video as the stored MP4 (~5 MB, no ffmpeg in the image). **`GET /light/v1/music/{id}`:** the stored MP3.
- A file is served only for its own done row, as `<id>.<ext>` with its kind's extension, never through a symlink. Everything goes out `private, no-store` + `nosniff`, like `/api/media`.
- The phone streams the file into its own storage while the viewer is open and deletes it on close. It gives up after 90 s (~56 KB/s for a 5 MB video); the edge puts no size or time cap on responses. A video or song over 48 MB isn't sent (`too_big`); one `Range` (a seek) is served, several are refused (416) before Starlette parses them.
- A card whose file can't be checked (an unreadable media dir) goes out without `media`: the sync never fails for it (`bgw_light_media_served_total{type="card",result="error"}`, WARNING `[LIGHT] Card media lookup failed: <Class>`).

## Photos

`light_photo.py` (its docstring is the spec). Needs `LIGHT_PHOTOS_ENABLED` (default on; a typo reads as off) and `VISION_ENABLED`; `features.photos` tells the phone. The Light SDK has no camera a tool may use, so the photo is taken with the Light Phone's Camera and picked from the album in Jess.
1. `POST /light/v1/photos`: one JPEG (`image/jpeg`, ≤ `LIGHT_PHOTO_MAX_BYTES`, 600 KB) with `X-Client-Msg-Id` → `{photo_id}`. The phone already shrank it (1280 px, no EXIF). Jupiter checks it is a JPEG that decodes (≤ 4 MP from the header and ≤ 64 scans, both before decoding; at most two decodes at once), turns it upright, shrinks it to 1280 px and re-encodes it with no metadata: only that copy is kept, in RAM, 30 minutes, ≤ 2 per phone, ≤ 20 overall. A retry with the same id gets the same photo; one upload at a time and 6 a minute per phone, both checked before the body is read.
2. The next `POST /light/v1/chat` with `photo_id` (the message may be empty), or `POST /light/v1/voice/turn` with `X-Light-Photo`, takes the photo (used once) and sends it to Jess as an `image_url` part, exactly like the dashboard. The chat route's vision step describes it (framed as untrusted photo content) and keeps it as "the last shared photo", so "make a picture of this on the moon" works. History keeps "[Shared a photo] <text>", never the image. A wake-and-retry re-sends it.
3. With Helios asleep, the first pass can't describe the photo (vision is on Helios too); the chat route wakes Helios and the wake-and-retry sends the photo again, described this time. With a fallback model on another box (not the live setup), a turn while Helios sleeps would answer without the photo and use it up, as a dashboard photo would.
4. A photo that's gone (used, expired, another phone's) → 404 `photo_expired`; a voice turn checks it before the clip is read, and again when the words are ready (`photo_expired`, "That photo isn't here any more"). A turn refused for being busy or rate-limited leaves the photo in place, and so does a turn Jess couldn't answer (brain asleep, relay error): its "try again" can name the same `photo_id`.

## Chat behaviour

- A turn is a RAM job.
  - Answered within `LIGHT_CHAT_SYNC_SECONDS` → 200 with the reply.
  - Otherwise → 202 with a `job_id`. The reply then arrives with a wake + `/sync`, or by polling `/chat/jobs/{id}`.
- `/sync` keeps returning a reply until the phone acks it (`?ack=<job ids>`), so a response lost on a flaky connection isn't a lost reply.
- A retried request with the same `client_msg_id` never runs twice. If the retry gets a 202, the reply still wakes the phone.
- When Helios is asleep and the chat route says it dispatched a wake, the job waits for the brain (up to `LIGHT_CHAT_WAKE_WAIT_SECONDS`) and re-sends once.
  - With wake off, or if the wake wasn't dispatched, the asleep reply is the answer.
  - A wake from the phone leaves Helios on, like every chat wake: sleep is manual.
- History is a RAM-only rolling window per phone (`LIGHT_CHAT_HISTORY_TURNS`), like Telegram.
  - `POST /chat/new` or a restart clears it.
  - A restart drops unfinished jobs; the shutdown log says how many.
- Limits per phone: 10 turns a minute, at most 2 turns queued or running, at most `LIGHT_CHAT_MAX_CHARS` per message.

## Tools

Each single-purpose tool is its own app in jess-light (its README has the build and sideload steps), with its own `routes_light_<tool>.py`. They answer instantly with no LLM, so they work while Helios sleeps. They have no push: they call Jupiter while on screen (Shopping also sends changes made offline from a background job, below), and re-register when opened (after an update, every 6 h, and until approved), so `features` reach them.

- **Shopping** (`routes_light_shopping.py`; shapes in `TECHNICAL_REFERENCE.md` → Light Phone API): the same lists as the dashboard's `/shopping` and the `shopping_list` tool.
  - Ticked items stay visible for 12 h, so a mis-tap in the shop can be undone.
  - An add that's already on the list (open, same name) answers the existing row.
  - A retried add with the same `client_msg_id` gets the first answer.
  - Caps for adds from the phone only: 150 open items a list, 20 lists, 2000 rows in the table (ticked rows count until cleared: Clear on the phone or the dashboard). `list_full` means one of those was hit.
  - **Offline mode (Shopping 1.1.0).** Adds and ticks work while Jupiter can't be reached. Every change goes into an outbox on the phone first and the list shows the last copy Jupiter gave ("List as of 14:14", rows "not sent yet"). The outbox sends in order when Jupiter answers: on screen, and from a background job every 15 min while changes wait, so an item typed offline lands about 15 min after the connection comes back (later while the phone dozes), Shopping open or not. It relies on the two rules above (a resent add gets the first answer for 1 h, then the name match), and on ticks being idempotent.
    - **CLEAR is online-only**: it wipes every ticked row of the list, ticks made elsewhere since included, so it never runs hours late.
    - Only Jupiter's refusals of that one change (`list_full`, `too_many_lists`, `bad_item`, …, and a ticked row that's gone) drop it, said on the phone. Anything about the phone (401, 403, `not_approved`, `not_registered`, `bad_device`) or Jupiter being down waits; an unexpected error is retried and dropped after 5. A 404 is double-checked with a read first, because the bridge answers 404 for every path while it's off: switching the bridge off never makes the phone drop its changes. While the pairing is expired or refused, the background job stops (no dead-token calls every 15 min) until it's re-paired.
    - Up to 100 changes wait on the phone (app-private storage, not encrypted, like the rest but the token; the saved list copies are capped to what Jupiter can send). They belong to the Jupiter they were made with and are never sent to, shown for or ticked by id on another: Forget Jupiter wipes them, pairing with a different Jupiter wipes them once it answers, and a rejected pairing code puts the old pairing back and keeps them. The mechanism (`Outbox`, `SnapshotCache` in jess-light's light-common) is meant for Workout and Pantry too.
- **Workout** (`routes_light_workout.py`; shapes in `TECHNICAL_REFERENCE.md` → Light Phone API): the same workouts as the dashboard's `/workouts` and the workout chat tools. Off while `WORKOUTS_ENABLED` is off (`features.workout`, 404 `feature_off`).
  - Start plans today's workout once (`workout_manager.generate_today`, shared with the dashboard); a second start answers the plan there is. No location = the last-used (or only) one.
  - Logging fills in a planned set by its id and overwrites it, so the phone can resend; the exercise comes from the row. Timed or not follows the rule the phone is shown (`exercise_measure`); a loaded lift needs a weight.
  - Log and end reach only a workout started in the last 36 h: older history is the dashboard's.
  - Swaps, setup, history and how-to photos stay on the dashboard; how-to steps come as plain text.
  - The app (jess-light `workout/`, its README has the screens): DONE and END go through the same offline outbox as Shopping (`workout-outbox` job), so sets logged with no signal land once Jupiter answers; planning and how-to need Jupiter. The phone asks for a weight exactly when the log would refuse one (a rep set with `gear` or a planned weight). A saved workout from an earlier day isn't shown as today's, so it can't take today's sets offline.
  - The rest timer is a LightOS alert, so it wakes and buzzes the phone with the screen off; that needs notifications allowed for Workout (it asks once after pairing).
- **Budget** (`routes_light_budget.py`; shapes in `TECHNICAL_REFERENCE.md` → Light Phone API): Actual Budget at a glance, and add a purchase. Off by default.
  - **Only the Budget app's own pairing** gets in (403 `tool_not_allowed` for any other, Jess and Shopping included). Each app sends `tool` in `POST /device`; Jupiter records it on the device's first registration and never changes it (a different one later is 409 `tool_mismatch`, logged as a WARNING), and a pairing from before the field stays without one. So a leaked Shopping pairing can't read or add to the budget as itself; it still holds LIGHT_TOKEN, so rotate the token (Rotating the token, above) before you next open a pairing window. The lock is one-way: the Budget pairing can still use every other `/light/v1` route, as any pairing can.
  - **Pairing:** a pairing window never approves the Budget app (`light_push.LOCKED_TOOLS`), so anyone with LIGHT_TOKEN can't slip a Budget device into a window you open for something else. Run `light_pair.py` and scan its code in the Budget app as usual; the script then prints the waiting Budget device's id and the command to approve it (`light_pair.py --approve <id>`): check the id matches what the app shows. A Budget device that asks outside a window posts an inbox card that names the app. `--list` shows `tool=budget`.
  - **View** (`LIGHT_BUDGET_ENABLED` + a configured Actual sync; that flag alone puts balances on the Funnel surface for the Budget pairing): this month's categories with the money left, open accounts with balances, the newest 20 transactions and 20 recent payees, from the sync's last snapshot (no notes). A stale snapshot starts a sync and is served marked `stale` if it doesn't finish in 6 s.
  - **Add** (also `ACTUAL_WRITE_ENABLED`): one transaction through `actual_writer.py`, the only write into Actual (`docs/BACKUP.md` → Actual Budget → The one write path). Jupiter records each purchase as `<device>:<client_msg_id>` (pending just before Actual's commit, done right after), so a resend (a lost answer, the phone's offline outbox days later) comes back `duplicate: true` instead of a second transaction. The transaction carries no imported id, so a bank sync or import merges with it like any entry typed in Actual. Limits: ≤ `LIGHT_BUDGET_MAX_CENTS` ($5,000), dated today (Jupiter's zone, +1 day for a phone ahead) back to 31 days, payee ≤ 50 and note ≤ 200 characters, an existing visible spending category or none, 30 adds an hour per device. An add answers within ~20 s (503 `actual_unavailable` past that: the phone retries; a pending record makes the retry look the transaction up in Actual first, so it's never written twice).
  - **Switch adding off:** `ACTUAL_WRITE_ENABLED=false` + recreate the orchestrator; purchases already on the phone wait (a 404 never drops one) and go out once it's back on.
  - **Known limits:** Actual's rules aren't run on a phone purchase; one added to an off-budget account doesn't appear in the phone's recent list (the sync mirrors on-budget spending only); restoring Actual from a backup loses phone purchases since that backup (they're in the logs by transaction id: `[LIGHT] Budget add from <dev8>: transaction <id> added`).
- **Comms** (`routes_light_messages.py`; shapes in `TECHNICAL_REFERENCE.md` → Light Phone API → Messages; setup, storage and limits in `docs/MESSAGES.md`): the conversations in Jupiter's message store, whichever service they came from. Off while messaging is (404 `feature_off`). **Only the Comms app's own pairing** gets in (`light_push.device_tool` = `comms`, else 403 `tool_not_allowed`, logged once per device per 10 min as WARNING `[MESSAGES] <action> refused for <dev8>: not the Comms app's pairing`), so a leaked token or a lost phone with only Shopping paired can't read or send messages. `messages_unread` in `/status` and `/sync` stays a count for every pairing (Jess's Home). **Pairing:** like Budget, a window never approves Comms (`LOCKED_TOOLS`), and a new Comms (or Budget) device ends the window it registers in, so nothing else slips in after it: scan the code in Comms, then run the `light_pair.py --approve <id>` the script prints, checking the id matches the app. If more than one locked app is waiting, the script approves none (one isn't yours: remove them and rotate the token). The gates read approval and app in one query (`light_push.approved_tool`). The lock is one-way, as for Budget: the Comms pairing can still use every other `/light/v1` route.
  - The app (jess-light `comms/`, its README has the screens): the list (newest first, muted ones flagged), a conversation (the newest 30, EARLIER for more), MUTE / UNMUTE, a typed reply, and **Remove from Light** (Comms 1.1.0; `/remove`, two taps): Jupiter's copy of the conversation goes, never the iPhone's or the Mac's; a newer message from that person brings it back with only that message (`docs/MESSAGES.md` → Remove from Light). 409 `reply_sending` while a reply made in the last minute is still on its way. Comms then drops that conversation's waiting replies and refusal notes. Opening a conversation marks it read (`/read`). Replies go through the same offline outbox as Shopping (`comms-outbox` job), keyed on `client_msg_id`, so one typed with no signal is sent once Jupiter answers; "send again" on a failed reply sends `resend: true` under its id (or one derived from the message when the phone no longer knows it, which Jupiter takes as a new reply; the thread's `client_msg_id` on each of the phone's replies lets a later Comms resend under the real one). Without `resend`, a repeat of a known id is only answered from its row: an outbox replay never sends twice. A reply that waited 24 h becomes a note instead of going out late. On the phone: waiting replies, refusal notes (kept 14 days) and the sent ids; conversations stay in memory only. A burst of replies hits the 2-in-flight limit (`busy`, `Retry-After: 2`): normal after a stretch offline.
  - Jess's Home shows the unread count from `messages_unread` (`/status`, `/sync`); from Jess 1.5.2 the Jess app's notification adds it when it rises (Push, above).
- **Pantry** (`routes_light_pantry.py`; shapes in `TECHNICAL_REFERENCE.md` → Light Phone API): the same inventory as the dashboard's `/pantry` and the `pantry` tool, while `PANTRY_ENABLED` is on (`features.pantry`). Photo stock-takes, receipts and the meal plan stay on the dashboard.
  - One answer holds every place (≤ 500 items); the phone filters by place and FIND searches them all. `places` is the server's list (`pantry_manager.LOCATIONS`): Pantry 1.0.2 shows those plus any place an item names, so a new place needs no phone update. 1.0.0–1.0.1 list only fridge, freezer and pantry: a spice rack item shows only in FIND there.
  - "It's out" also puts the item on the grocery list, like the chat tool, unless it's already there or the list is at Shopping's caps (`grocery: full`).
  - "Used one", "Got more" and Add take a `client_msg_id`, so a retry never counts twice; the phone's writes run one at a time. A tap that would change no amount only stamps the item seen (no ledger row).
  - Add with the same name in the same place restocks it. Phone adds stop at 500 items that aren't gone (`pantry_full`).
  - Each paired device gets 1000 changes a day (`daily_limit`, then only reading until midnight). Each Light tool pairs as its own device and any approved one may call these routes, so a leaked token reaches 1000 a day per device. Real use is tens a day: the limit stops a stuck app or a stolen token from flooding the pantry history. The count is in RAM: an orchestrator restart (or re-pairing) unlocks a device today. Pantry changes made by talking to Jess don't count toward it. Alerts `LightPantryDailyLimit` and `PantryWriteRateHigh` (`monitoring/README.md` → Pantry writes).

## Rooms

Jess 1.5.0 lists **Rooms** at the top of Home, above the shortcuts. Each room is one Home Assistant light, usually a light group for the whole room. Its row shows "on · 60%", "off", or "no answer" when HA couldn't say. Tapping it opens a page with **Turn on**, **Turn off** and, for a light that dims, a brightness slider. The big number follows the finger; the level is sent 300 ms after the finger stops, and 0 turns the light off.

The operator lists the rooms in the same `data/app/light_shortcuts.yaml`:

```yaml
rooms:
  - id: office              # [a-z0-9_], ≤ 40
    label: Office           # ≤ 40
    entity_id: light.office # exactly one light.* id
```

- **What the phone can do:** send a room id and `{"on": true|false}` or `{"brightness": 0-100}`. Jupiter turns that into `light.turn_on` (with `brightness_pct`) or `light.turn_off` and checks it with `ha_guard`, like a shortcut. The phone never names an entity or a service.
- **State:** `GET /ha/rooms` reads HA's state cache, refreshed when it is over 5 s old. The answer to a change is what was asked for: HA's own state lags. Going back to the list, Jess keeps the level you just set for that row, since a list read within 5 s of the last one comes from the same cache.
- **Up to 20 rooms.** A bad entry is skipped with WARNING `[LIGHT] Room #<n> skipped: <reason>`. A file with only `rooms:` is fine.
- **`features.rooms`** is on while the file lists a room. Jess shows the Home button for shortcuts or rooms. The phone sees a change at its next registration (an app update, or every 6 hours); the Home page itself reads both lists every time it opens.
- **Logs:** INFO `[LIGHT] Room <id>: on|off|dim`; WARNING `[LIGHT] Room <id> refused by the HA guard`, `… Home Assistant doesn't know its light`, `[LIGHT] Room <id>: <action> failed: <reason>` (the HTTP status or exception class, never HA's text). Metric `bgw_light_room_changes_total{action,result}` (`monitoring/README.md`).
- **A refusal** answers a fixed message, never the guard's text (it names the HA entity, and this is the Funnel surface).
- **Offline devices:** HA answers 200 to a call on an `unavailable` light and does nothing, so Jupiter reads each device's live state first, for rooms and shortcuts alike. One that's unavailable fails the whole change before anything is sent: 409 `offline` (the message names the room or shortcut label, never the entity); one gone from HA is 404 `unknown_entity`. If HA can't say, the change goes ahead. Jess 1.5.x has no text for either: it shows "Error: offline", and "Off on Jupiter." for `unknown_entity` (it reads every 404 it doesn't know as a feature that is off). WARNING `[LIGHT] Shortcut <id> not run: <n> of <m> devices dead in HA (<states>)` / `[LIGHT] Room <id>: <action> not sent, its light is <state> in HA`.

## Find my phone

LightOS gives tools no push and no location, so "find" means "ring" (`light_ring.py`, its docstring is the spec):
1. Ask Jess "ring my phone" (house speaker, dashboard, Telegram: tool `find_phone`, a voice tool), or call `POST /api/light/ring {"action": "ring"}` (API_TOKEN, tailnet only). A dashboard button keeps the token server-side; an HA button would need API_TOKEN in HA's secrets, which opens every `/api` route.
2. Jupiter keeps one ring request for 3 hours (a still phone's syncs were measured up to 148 min apart), in the `app_state` KV, so a deploy doesn't lose it. A new request replaces the old one.
3. The Jess app gets it in `/sync` at its next check-in (every ~15 min, or at once when Jess is opened): **sent**. It schedules a LightOS alert and confirms with `POST /light/v1/ring/ringing`: **rang**. It sounds at alarm volume with vibration for 2 minutes, then stays on its alert screen until **FOUND IT** (`POST /light/v1/ring/found`).
- Sent but never rang = a Jess app older than 1.2.3 (it syncs but can't ring) or a failed confirmation; Jess says so rather than claiming it rang.
- Jess says roughly when it will ring: 15 minutes minus the time since the Jess app last checked in; "a little overdue" past 15 minutes, "may be off, flat, out of signal or asleep" past 30.
- "Where's my phone?" (`find_phone` status, `GET /api/light/ring`) says whether it was sent, rang, was found or ran out, and when the Jess app last checked in. Nothing says where it is.
- A request the phone already has can't be recalled: "stop" only keeps it from a phone that hasn't checked in yet.
- Only the Jess app gets the request (`light_push.is_jess_app`: a pairing stored with tool `jess`, or one from before the tool field whose name isn't `<model> - <Tool>`): single-purpose tools are skipped, and their calls don't count toward the estimate.
- Ringing goes through the write-tool gate (`tool_intent`, family `phone`): after an email, web page or other outside text, Jess rings only when your own words ask ("ring my phone", "where's my phone", "I lost my phone") or you say yes to her offer.
- **Still lost?** Remove the phone's devices and rotate the token: Rotating the token / losing the phone above.

## Monitoring

Voice: `bgw_light_voice_turns_total{kind,result}` and `bgw_light_voice_stage_seconds{stage}` (`monitoring/README.md`). Tools: `bgw_light_tool_actions_total{tool,action,result}` (`tool` shopping / workout / budget / pantry / comms; Grafana "Light Tool Actions"). Comms counts every list / thread / read / mute / remove / reply request there; each send's outcome is `bgw_messages_sent_total{source,result}` (Grafana "Light Phone Messages", alerts `MessagesSendFailing`, `MessagesSourceDown`). The access log writes Comms paths as `/light/v1/messages/threads/…/<action>`: thread ids never reach Loki. Find my phone: `bgw_light_ring_events_total{event}`. What Jess made: `bgw_light_media_served_total{type,result}`. Photos: `bgw_light_photo_uploads_total{result}`.

Alerts:
- `LightPushFailing`: no successful wake in 6 h while wakes fail.
- `LightAuthLockout`: bad tokens hammering `/light/v1`.
- `LightPhoneSilent`: no approved phone (push or not) has called in 12 h+, so Funnel or the edge may be down, or the token was rotated without re-pairing. 12 h leaves room for a phone switched off overnight; once a day while it lasts.
- `LightBridgeOff`: `.env` has `LIGHT_ENABLED=true` but the orchestrator turned the bridge off at startup (a refused Light setting, not on light-edge-net, or an init failure), so the phone gets 404 everywhere and `LightPhoneSilent` can't fire. `docker logs brain-orchestrator 2>&1 | grep 'bridge OFF' | tail -1` names the cause (Loki keeps it longer: `{container="brain-orchestrator"} |= "bridge OFF"`); fix it, then recreate the orchestrator. Once a day while it lasts.
- `LightPantryDailyLimit`: a paired device hit its daily Pantry write limit (a stuck tool or a leaked token); `PantryWriteRateHigh` watches the pantry history's rate from every source. Runbook: `monitoring/README.md` → Pantry writes.

Metrics, runbook and panels: `monitoring/README.md` → Light Phone bridge; Grafana: the "Light Phone" row of the "Brain Gateway" dashboard. Logs are tagged `[LIGHT]` and carry ids (first 8 chars), lengths, results and the matched push allow-list entry: never message or reply text, tokens or endpoint URLs.

Caddy logs only to `docker logs light-edge`.

## Known limits

- **No push yet.** On the real phone (2026-12-09) LightOS gave the sideloaded tool no push endpoint (`push` stays `none`; still so for every app on 2026-12-12, light-sdk #343 / #420), so the phone polls every 15 minutes and a chat reply, card or new message can wait that long (wakes count `no_devices`). When an endpoint appears, add Light's push host to `LIGHT_PUSH_ALLOWED_HOSTS` (the registration log names it as refused: `push_not_configured`) and check its rate limits: one failed or refused wake makes `has_reachable_device` stop counting the phone for reminders until the next ok. Scheduled alerts (meeting heads-ups) fire and dismiss on the phone; the sync banner (a posted notification, light-sdk #343) is still unchecked.
- **Full Jess.** An approved phone gets full Jess, not a reduced tool set: the same trust as Telegram's allow-listed chat. That includes every tool device.
- **Everything Jess made, from any channel.** Any approved device (the Shopping, Workout, Budget, Pantry and Comms apps too) can fetch every picture, video and song of the last week, dashboard-made ones included. The picture model is uncensored, so a picture can be adult content; it shows only when opened, and nothing stays on the phone or in a cache.
- **Tool devices mask `LightPhoneSilent`.** The last-seen gauge is the newest call from any approved device, so using Shopping, Workout, Budget, Pantry or Comms hides a Jess tool whose background sync has died, for 12 h after each use. Comms can hide it longer: a reply waiting while messaging is off is retried by its background job every 15 min for up to 24 h. Funnel, edge and token failures hit every tool and are still caught. The tool each pairing now records (`light_devices.tool`, apps from Budget 1.0.0 and Pantry 1.0.0 on) could fix this and confine the other tools' routes too.
- **Chat can plan a second workout.** The `generate_workout` chat tool always plans, so after "make me a workout" the phone's next read shows the newer plan; sets already logged stay on the first. Only the dashboard and the phone plan once.
- **Caddy's egress is open.** `light-ingress` is an ordinary bridge, so Caddy can reach the LAN and the internet. Its bridge name is fixed (`br-jesslightin`), so an owner `DOCKER-USER` rule can pin it to established traffic.
- **Slow uplinks.** A ~1 MB clip must arrive within Caddy's 30 s body timeout (~33 KB/s); a photo is ~150-400 KB. A failed upload at the edge leaves no metric (Caddy keeps no access log).
- **A photo is "the last shared photo" for every channel.** The vision cache is process-wide (the last 5 photos, until replaced or a restart): `analyze_image` asked on the dashboard or by voice can look at a photo sent from the phone (and the other way round), and so can a picture "from my photo" within 30 minutes.
- **Photos don't survive a restart.** A deploy drops photos not yet used: the next turn naming one gets 404 `photo_expired` (the phone says to attach it again).
- **Find my phone is slow and blind.** A ring waits for the next check-in (usually ~15 min; up to 2.5 h measured on a still phone, when LightOS stretches the sync), there is no location, and a phone that is off or flat never rings. Whether the alarm sound plays on silent is up to LightOS. The "is Jess" check is the device name the phone registered, so any approved device can name itself like Jess; they're all the owner's.
- **CI never redeploys `light-edge`.** A merged Caddyfile or image change waits for the manual recreate (Setup step 4). Until then, voice clips over 16 KB get Caddy's 413, and so do photos (`/light/v1/photos` gets the 16 KB cap: the phone shows "That's too big to send"), with no metric or log on Jupiter. So recreate the edge **before** installing a Jess version that sends photos (1.4.0+). CI doesn't validate the Caddyfile either: a broken one takes the whole bridge down on the recreate, so validate first (Setup step 4).
