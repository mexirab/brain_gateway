# Voice Assistant & TTS

## Voice satellite (ATOM Echo → Jess)

ESPHome voice devices (M5Stack ATOM Echo S3R, ESP32-S3; one per room, up to 8) talk to Jess **without Home Assistant's voice pipeline**; HA only plays the reply. Code: `orchestrator/voice_satellite.py` (module docstring is authoritative). Firmware: `models/atom-echo-jess.yaml`. **Default off** (`VOICE_SATELLITE_ENABLED=false`). Status 2026-11-10: firmware flashed OTA to the real device, "Hey Jess" verified on-device (7/7 wakes, confidence 0.97–1.00). 2026-11-11, after the first live tests: VAD rebuilt for the measured room (below) and a firmware lock-up fixed (Firmware rules). 2026-11-12: several devices (Several devices; Add a device). 2026-11-25: voice match, a per-room TV filter (Voice match, D14).

```
"Hey Jess" (micro_wake_word on the device) → beep
  -> 16 kHz mono PCM over the ESPHome native API (:6053, noise-encrypted with the device API key)
  -> voice_satellite.py (Jupiter): energy VAD (EnergyVad, learns the room's level each run) ends the utterance
  -> RUN_END to the device (it goes straight back to wake-word listening)
  -> voice match (VOICE_MATCH_DEVICES rooms only): not an enrolled voice -> the turn ends here, silently
  -> STT on Helios (STT_URL /v1/audio/transcriptions)
  -> cloud_brain.chat(messages, stream=False, is_voice=True)   one Jess voice turn, voice tool subset
  -> reminder_manager._announce_voice(...) -> VoxCPM2 (TTS_URL) -> HA play_media on that device's room speaker
       (reply > 200 chars: audio_stream.py streams it, the rest synthesized while it plays — Progressive replies)
```

- **Connection:** outbound from the orchestrator to each device; no ports opened on Jupiter (`handle_start` returns port 0 = audio over the API connection). `expected_name` = the device's configured node name pins it, so a DHCP reshuffle can't point it at another ESPHome device. The real device check is the noise key, and **all devices share one** (`VOICE_SATELLITE_API_KEY`). ESPHome stores it readable in flash (no flash encryption by default): a minute of physical access to any one device (read over USB), a lost device or the build box's `secrets.yaml` leaks it, and the holder can pose as any room's device on the LAN or talk to every device's API. Rotating = reflashing every device with the new key + `.env`.
- **Lifecycle:** one forever asyncio task started in `orchestrator.py` startup (like the Telegram bot; handle `shared.voice_satellite_task`), cancelled at shutdown; `log_loop_exit` logs an unexpected exit at ERROR. Inside it, every device's loop runs in an `asyncio.TaskGroup`: shutdown waits for each device's cleanup. A device loop that crashes logs `[SATELLITE] <name>: device loop exited unexpectedly: <Type>` and the others keep running; that device stays offline until an orchestrator restart (`VoiceSatelliteDisconnected` follows ~35 min later). Reconnects with backoff 5 s → 120 s (back to 5 s after a session that stayed up > 60 s), per device.
- **Not in HA:** the devices must NOT be added/enabled in HA's ESPHome integration. Each takes one voice-assistant client; HA and Jess would fight over it.
- **Hardware:** the on-device wake word needs the ESP32-S3 (not the original ATOM Echo). No programmable RGB LED on the S3R (GPIO35 conflicts with PSRAM). Mic and speaker share one I2S bus.
- **Dependency pin:** `aioesphomeapi==44.16.1` (exact, `orchestrator/requirements.txt`) is the newest release that accepts the `cryptography<45` pin; 44.20+ need `cryptography>=46.0.7`. Bump the two pins together.

### Event contract (bridge → device)

| Event | When |
|-------|------|
| `RUN_START` + `STT_START` | first audio chunk arrives |
| `STT_VAD_START` | VAD confirms speech |
| `RUN_END` **alone** | utterance captured, nothing said, no audio, or 30 s run wall clock |
| `RUN_START` + `STT_START` + `RUN_END`, **no** `ERROR` | duplicate run (another device claimed the wake word, Several devices): ended at its first audio chunk, so no sound; the firmware's `on_end` resumes the wake word |
| `VOICE_ASSISTANT_ERROR` `{code}` | an outcome the device should make audible (below). Also sent after the run has ended; ESPHome still fires `on_error` |

**Gotcha:** never send `STT_VAD_END` before `RUN_END`. It leaves ESPHome 2026.x in STOP_MICROPHONE when `RUN_END` arrives, which ignores it; the device then sits in AWAITING_RESPONSE and never listens again (verified in ESPHome `voice_assistant.cpp`, 2026.10). From STREAMING_MICROPHONE, `RUN_END` stops the mic and goes IDLE.

| Code | Means | Sound (firmware `on_error`) |
|------|-------|------------------------------|
| `jess-no-speech` | nothing (or no words) heard after the wake word | `mute_switch_on.flac` |
| `jess-busy` | a turn from this device is still running, or the rate limit hit | `center_button_double_press.flac` |
| `jess-waking` | Helios asleep (woken) or still booting; the answer comes when it's up. Not a failure, the turn continues | `center_button_long_press.flac` |
| `jess-asleep` | Helios asleep and `HELIOS_WAKE_ENABLED` off | `jack_disconnected.flac` (same as error) |
| `jess-error` | anything else failed (STT, brain, TTS, speaker, wake) | `jack_disconnected.flac` |

Wake beep: `wake_word_triggered.flac`. Sounds are the Home Assistant Voice PE set, pinned to commit `a5429c2b` (CC BY 4.0, attributed in the YAML). The mapping is a first guess; swap files by ear.

### Listening (VAD)

`VadConfig` / `EnergyVad` in `voice_satellite.py`; their docstrings and comments are authoritative. Input: one level per 50 ms frame, RMS around the frame's own mean (DC removed), 0..1 of full scale.

| Parameter | Value |
|-----------|-------|
| Smoothing | every decision uses the 200 ms moving mean of frame RMS ("smoothed level") |
| Room level (`floor`) | 25th percentile of the smoothed level over the last 2 s. Starts at 0.045; nothing learned from the first 300 ms (mic start-up); held between 0.036 and 0.045 for the first 1.5 s (words straight after the beep can't become "the room"); frozen while speaking; never below 0.003 |
| Speech start | smoothed ≥ `max(0.03, floor × 1.8)`, with ≥ 2 single frames above that bar in the last 200 ms (rejects clicks), for 150 ms |
| End of utterance | for 1.2 s no smoothed level reached the speech bar **and** the mean frame level over those 1.2 s < `max(0.015, floor × 1.35)` |
| Cap | 15 s, then processed as is (`max_utterance`) |
| Nothing said | 5 s → `jess-no-speech` |
| Backstops | no audio within 4 s → `no_audio` (`jess-error`); run wall clock 30 s (`wall_timeout`) |

**Why (2026-11-11):** measured on the device (per 50 ms frame), the room in silence reads 0.025–0.09 (median 0.042: fans, air, mic hiss) and a spoken question 0.19–0.24. The first VAD, a port of the dashboard's browser-mic VAD (`frontend/src/lib/vad.ts`), capped its learned floor at 0.015, so its end-of-speech bar (0.027) sat below the room itself: every question ran to the 15 s cap (answer ~15 s late) or was missed as no-speech. Grafana looked healthy, because a capped run still counts as an `ok` turn; `bgw_satellite_listen_end_total{reason}` now shows it. Simulated on the measured levels (400 runs per case): questions of 0.8–10 s caught 100 % with no cut-offs, end decided ~1.25–1.35 s after the last word; a quiet voice 95–99.5 %; nobody speaking ≥ 99.75 % correctly `no_speech`. Rejected alternatives: D13.

**Not the cause (don't re-check):** ESPHome's `voice_assistant` `noise_suppression_level` / `auto_gain` / `volume_multiplier` are only hints sent to the server (HA applies them); the device streams raw audio and the bridge ignores them, so they were removed from the firmware. The mic's DC offset was ~0; the firmware keeps `correct_dc_offset: true` and `frame_rms` removes the frame mean anyway.

**Diagnosing:** each run logs `listening ended (<reason>)` with the numbers the VAD decided on (room level, both bars, peak, tail mean). Fields, metric, LogQL: `monitoring/README.md` → Voice Satellite. **New room:** measure the room's levels first (bridge off); much louder than ~0.045 means expect `max_utterance` (Known limits).

### A turn

In a voice-match room the voice is checked first (D14, Voice match below); a question turned away ends there, before any of these steps.

1. **Helios check (D5):** `stt`, `model`, `tts` via `service_registry.check_service` (3 s each). All up → go. Nothing on the brain's host answering and the plug says off → wake (`HELIOS_WAKE_ENABLED`), `jess-waking`, wait ≤ `VOICE_SATELLITE_HELIOS_TIMEOUT_SECONDS` (180) → else `wake_timeout`. Only services on the brain's host count as proof that Helios is on (`Satellite._on_brain_host`), so the always-on Jupiter TTS answering while Helios sleeps doesn't skip the wake. Another box = a URL naming the orchestrator's own host (`host.docker.internal`, `localhost`, a loopback IP: the live `TTS_URL`) when `MODEL_URL` doesn't, or two different **IP literals** (the live `.env` uses IPs for `MODEL_URL` and `STT_URL`). Other hostnames (compose DNS names, or a name against an IP) may be one machine, so they count as the brain's host, as before. If Helios is not powered and a service on another box is down too, the turn fails as `service_down` at once without a wake: waking Helios can't make the turn work. Helios on but a service down (boot, brain reload, crashed unit) → no wake, `jess-waking`, wait 90 s → else `service_down`. Wake off → `jess-asleep`. The plug is only read with `HELIOS_WAKE_ENABLED`, so with wake off a booting Helios also counts as asleep.
2. **STT** (30 s). No words → `jess-no-speech`.
3. **Brain:** `cloud_brain.chat(..., stream=False, is_voice=True)` with the short history (D7); 300 s backstop (`CHAT_TIMEOUT_S`). Counts in `bgw_voice_pipeline_seconds{path="buffered"}` like any buffered voice turn.
4. **Speak:** `speakable()` keeps link text, drops URLs and markdown marks, caps at 1200 chars on a sentence end. One `play_media`: `_announce_voice(spoken, speaker=<this device's room speaker>, announcement_type="voice_reply", ignore_voice_session=True, ignore_dnd=True, style=current_reply_style(), allow_fallback=False, record_history=False, progressive=VOICE_SATELLITE_PROGRESSIVE_TTS)` (120 s). Over 200 chars it returns once the first ~8 s are playing (Progressive replies).
5. Only a turn whose reply started playing goes into the follow-up history (a progressive reply cut short later is still remembered whole).

One turn per device at a time (else `jess-busy`); at most 6 turns per 5 min per device (`rate_limited`, `jess-busy`). Device button: short press = push-to-talk (wake word label `button`); 10 s press = factory reset.

### Several devices

`VOICE_SATELLITE_DEVICES=name@ip=speaker,…` (format and rules: `docs/ENV_VARS.md` → Voice satellite). One `Satellite` per device, each with its own connection, busy flag, rate limit (6 turns / 5 min) and 5-min follow-up history; each answers only on its own room speaker (D10). Name devices by room, never by a person: names land in logs, the `device` metric label, alert text and the self-audit's LLM input.

**Duplicate wakes (`WakeArbiter`, `DUPLICATE_WAKE_S` = 3.0 s; D11).** One "Hey Jess" heard by two devices:

- The first device to report a wake word (not the button) holds the claim for 3 s from that first wake; its own re-wakes don't extend it. Any other device's wake word in that window is a duplicate. A button press is never a duplicate and never takes the claim.
- A busy or rate-limited device still claims: you hear "busy" in the room you're in, not an answer from the next room.
- A duplicate run is accepted, then ended silently at its first audio chunk (`RUN_START`, `STT_START`, `RUN_END`; no `ERROR`, so no sound). Turn result and listen-end reason `duplicate`; log `[SATELLITE] <name>: wake (<label>) also heard by <holder>, which answers`.
- A duplicate that never streams (no audio within 4 s, or the device stops first) gets the **normal** ending (`RUN_END` + `ERROR` sound, result `no_audio` / `no_speech`): `RUN_END` alone is only safe while the device streams (Event contract).
- A duplicate on a device whose own turn is still running leaves that turn's busy flag alone and plays no busy sound.
- A voice-match device that holds the claim and turns the question away while another device also heard it reports `contested` (Voice match): the other device stayed quiet as a duplicate, so nobody answers.

Limits: Known limits below.

### Decisions

| # | Decision | Why / consequence |
|---|----------|-------------------|
| D1 | Reply plays on the room's Google speaker via HA `play_media`, not on the device | The ATOM Echo speaker is tiny and shares the I2S bus with the mic; the device plays only short sounds |
| D2 | Turn = in-process `cloud_brain.chat(..., is_voice=True)`, not HTTP to `/v1/chat/completions` | Same brain call the dashboard makes. The route spots voice only from HA's IP, the STT beacon, or the Light Phone's voice-relay header (`light_chat.is_voice_relay`), so a direct call is exact. No API token in the bridge |
| D3 | One `play_media` per reply, synthesized in pieces (amended 2026-11-11; was "one TTS clip") | ≤ 200 chars: one clip, the first word waits for its whole synthesis. Longer (≤ 1200): one stream URL, playing once ~8 s of audio exists while the rest is synthesized (Progressive replies below) |
| D4 | Answers even under sleep mode (`ignore_dnd`), but never in vacation mode | You asked out loud, so you want the answer. Announcements and reminders stay muted. Vacation mode (the owner is away, someone else is home) ends the turn silently before voice match, Helios, STT and the brain (result `vacation`) |
| D5 | Helios asleep → wake it and answer late, capped | `jess-waking` says the answer is coming; capped by `VOICE_SATELLITE_HELIOS_TIMEOUT_SECONDS` |
| D6 | Reply bypasses the mid-conversation guard (`ignore_voice_session`) | Each turn calls `shared.mark_voice_activity()` so reminders hold off while you talk; without the bypass the reply would hold itself off |
| D7 | Short history: RAM, ≤ 12 messages, reset after 5 min of silence, only replies that started playing | Follow-ups ("and tomorrow?") work; a restart loses it. A progressive reply cut short is remembered whole |
| D8 | **Full access** (owner decision 2026-11-10) | Below |
| D9 | Privacy | Below |
| D10 | Every device has a required room speaker (`=speaker` in its `VOICE_SATELLITE_DEVICES` entry, or `VOICE_SATELLITE_SPEAKER`); no fallback to other rooms (`allow_fallback=False`) | Replies play under sleep mode, so they must never land in another room. Speaker unavailable in HA → `speaker_unavailable` + `jess-error` |
| D11 | Several devices: one wake word heard twice → the first device to report it answers, the other stays silent (`WakeArbiter`, 3 s; amended 2026-11-12, was "no multi-device arbitration") | First to report wins, not necessarily the nearer device. 3 s, not HA's 2 s cooldown, because the device reports the wake only after its beep, whose bus waits can add a second or more. A busy/rate-limited device keeps the claim so "busy" sounds in the room you're in. Limits in Known limits |
| D12 | Wake words run on the device only, never server-side | "Hey Jess" = local model (`models/hey_jess.json` + `.tflite`, the trainer's manifest: `probability_cutoff` 0.97, `tensor_arena_size` 30000). On the device (2026-11-11) the Hey Jess model also fires on "Okay Jess" (0.98–0.99) and on other "-ay Jess" phrases ("Play Jess", "May Jess"); owner-accepted, so it covers both wake words alone. A dedicated "Okay Jess" model (`models/okay_jess.json` + `.tflite`, microwakeword.com 2026-11-10, "robust" variant, manifest as delivered: `probability_cutoff` 0.35 = its benchmark threshold, recall 86.2% / 0.38 false accepts per hour in hard conditions; cutoff scale not comparable with Hey Jess's) is kept in the repo but commented out in the YAML: Hey Jess always fired first, so it only added a second way to wake by accident. The stock `okay_nabu` model was a bring-up control, removed 2026-11-10: it is said in many public HA videos, an easy false/remote trigger |
| D13 | VAD = loudness only; the room level is learned fresh every run and frozen while speaking (2026-11-11) | Rejected in review, don't re-propose: (a) a "steady level = it's the room" escape hatch — speech from this device is steady too (smoothed p90/p25 ≈ 1.3), so it cut off questions longer than ~3.5 s; (b) remembering each room's level between runs — a cut-off run, a TV, Jess's own reply or a muted run can poison it, and it didn't help in the tuning room. Telling a loud room from speech needs a spectral VAD |
| D14 | Voice match per room (`VOICE_MATCH_DEVICES`, 2026-11-25; owner: the TV room on, other rooms off) — a question in a voice that isn't enrolled ends silently, checked before Helios/STT/brain | A TV or game false wake no longer gets its dialogue answered. A TV filter, **not a security control**: a recording passes, D8 stays the assumption for every room, and the verdict never reaches the chat call (never make a tool depend on who is speaking). Fails open. In those rooms guests need enrolling. Speaker model: WeSpeaker ResNet34-LM (VoxCeleb) by the WeNet community, [huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM](https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM), **CC-BY-4.0**, pinned revision + sha256, operator-fetched |

**D8 — full access.** Room voices get the same voice tool subset as dashboard voice (`tool_definitions.VOICE_TOOL_NAMES`, filtered by the usual feature flags), and anyone in the room can use it: a visitor, a TV, a radio, someone on speakerphone. That includes reading meds/projects/profile (`get_data`) and memories (`search_memory`), storing a "fact" (`update_memory`), reading and creating calendar events (`check_calendar`, `create_calendar_event`), setting and cancelling reminders, logging meds/meals as done (`selfcare_log`, `log_meal`), sleep mode (mutes announcements until morning), focus sessions, routines (`start_routine`), tasks, shopping list, pantry/meal plan, web search, and device control (`home_assistant`, still behind `ha_guard` and the `ha_intent` did-the-user-ask gate, which checks that the transcript asked, not who asked). The meds block and IDENTITY CONTEXT are in every system prompt anyway, and every answer is spoken aloud in the room. Safeguards: these turns never feed auto_learn (`cloud_brain.skip_auto_learn_var`); replies are not written to `announcement_history` (not in the dashboard history, not replayed into `/chat`, and ha_intent's yes-path to Jess's own question still works — it treats history rows as announcements); replies play only on the room speaker; 6 turns / 5 min. Known limit, accepted by the owner. Media presets (a radio station or stream Jess plays at bedtime, `media_presets.py`) are third-party audio in the room too: a broadcast that says "Hey Jess" and a command near a puck runs as the user asking, bounded by the same guards.

**D9 — privacy.** Mic audio is held in RAM for one utterance and never written to disk (voice match scores it in RAM too). The one exception: voice-match enrollment clips, recorded on purpose by the operator and deleted after `enroll` (Voice match → Enrollment clips). The spoken reply is served to the Cast speaker by a bearer-exempt URL whose name is a 144-bit secret: a short reply as an audio file in `/tmp/brain_audio` (`/api/audio/<secrets.token_urlsafe(18)>.<ext>`, deleted after 1 h by the 15-min `audio_cleanup` job), a long one as an in-memory stream (`/api/audio/s-<token>.wav`, gone 300 s after it finishes). Access-log lines never show the name (`log_config.StripQueryStringFilter` masks it as `/api/audio/…` and cuts encoded spellings of the route), and `ha_guard` refuses a stream name in a chat-model `play_media`. Logs (`[SATELLITE]`) carry lengths, levels, outcomes, stage timings and the fixed wake-word label, never the transcript or the reply (`tests/test_no_user_content_in_logs.py`). The `aioesphomeapi` / `zeroconf` loggers are held at WARNING, and `log_config.DropPayloadArgsFilter` drops their arguments and exception text (their records can carry raw audio bytes).

### Progressive replies

`orchestrator/audio_stream.py` (module docstring authoritative), via `_announce_voice(..., progressive=True)`; only the satellite sets it (announcements and reminders keep one clip). Measured 2026-11-11 on a Nest Hub Max (Default Media Receiver).

1. `audio_stream.start()` first stops synthesis of any older stream on the same speaker (`superseded`), also for a short reply, so "stop" → "Okay." doesn't wait behind it.
2. One clip instead when the reply is ≤ 200 chars (`ONE_CLIP_MAX_CHARS`), splits into a single chunk, or the TTS backend doesn't return plain PCM WAV (`not_wav`).
3. `split_for_tts()`: first chunk = whole sentences, 150–240 chars (≈ 8 s of speech; cut at a clause or space if no sentence break fits), later chunks ≤ 320 chars.
4. Chunks are synthesized until ≥ 8 s of audio exists (`START_BUFFER_S`), then one `play_media` with `ORCHESTRATOR_URL/api/audio/s-<token>.wav`: an in-memory WAV whose RIFF and data sizes are 0xFFFFFFFF ("keep reading"), served by `api_routes.serve_audio` → `audio_stream.response()` (`ClosingStreamingResponse`; always 200 from byte 0, also for the speaker's `Range: bytes=0-`).
5. A background producer appends the remaining chunks while the speaker plays. Per-chunk timeout 3 × (0.4 s + 16 ms/char), at least 10 s; whole reply within 240 s.

**Why 8 s** (what the speaker does):

| Tried | Result |
|-------|--------|
| Open-ended WAV, first piece 3 / 5 / 6 / 6.7 s | Sat in "buffering" until more arrived (6.7 s played once, once not) |
| First piece 8 s | Plays at once |
| 3 s as 48 kHz stereo (576 KB) | Stalled too: the receiver counts seconds of audio, not bytes |
| Stream type LIVE | No change |
| Chunked MP3 (with or without Xing frame, BUFFERED or LIVE) | Waits for the whole download: no gain, so WAV only. Non-WAV backends (ElevenLabs, OpenAI) keep one clip |
| Once playing | Runs down to ~0.7 s of buffer, then pauses until more arrives (no audio lost). VoxCPM2 makes audio ~3× faster than it is spoken, so after the 8 s head start the rest stays ahead |

**Measured:** a 445-char reply starts playing ~3.8 s after synthesis begins instead of ~8.5 s (VoxCPM2 ≈ 0.4 s + 16 ms/char per call), no stalls. Stopping the speaker mid-reply stops synthesis ~3 s later (`abandoned`; the chunk in flight is discarded).

**Outcomes** — `bgw_tts_progressive_total{result}`, one per stream, counted once synthesis is over and it's known whether a speaker played it:

| `result` | Means |
|----------|-------|
| `complete` | Synthesized to the end and fetched |
| `chunk_failed` | **Cut short:** a later chunk's TTS failed or hung |
| `format_mismatch` | **Cut short:** a later chunk came back in another audio format |
| `too_long` | **Cut short:** hit the 24 MB stream cap |
| `deadline` | **Cut short:** not synthesized within 240 s |
| `stalled` | **Cut short:** no new audio for 30 s, or the speaker hung up after running dry |
| `never_read` | **Cut short:** HA accepted `play_media` but the speaker never fetched within 15 s |
| `abandoned` | The speaker hung up with audio left (stopped, or another cast replaced it) |
| `superseded` | A newer reply on the same speaker (or a 9th stream pushed out the oldest) |
| `not_played` | No speaker accepted `play_media`, or the announcement failed before it |
| `cancelled` | The caller was cancelled (120 s announce timeout) or the orchestrator shut down |
| `not_wav` | The TTS backend can't stream; one clip instead |

Cut-short results still count as an `ok` turn; quiet alert `VoiceReplyCutShort` covers them. Underruns (a chunk arriving with < 0.7 s left to play): `bgw_tts_progressive_underruns_total`. Runbook: `monitoring/README.md` → Voice Satellite.

**Stream limits:** name = `s-` + `secrets.token_urlsafe(18)` (144 bits; the route is tokenless because the speaker can't send a bearer); readable until 300 s after it finishes, even with a reader attached, then 404 (the 15-min `audio_cleanup` job also drops expired streams from RAM); ≤ 3 readers per stream (more → 429); ≤ 8 streams (the oldest is cancelled as `superseded`). `audio_stream.shutdown()` runs in `_shutdown_logic` before the shared HTTP client closes. `[TTS-STREAM]` logs carry lengths, counts and timings only.

**Kill switch:** `VOICE_SATELLITE_PROGRESSIVE_TTS=false` + `docker compose up -d --force-recreate orchestrator` (whole reply synthesized first, one clip, slower start).

### Setup

First device (single-device settings; for more, see Add a device):

1. Deploy the change first (the `VoiceSatelliteDisconnected` / `VoiceSatelliteConfigInvalid` alerts and the Grafana row ship with it).
2. Give the device a DHCP reservation. `VOICE_SATELLITE_HOST` must be an IP; `.local` names are rejected.
3. Remove the device from HA's ESPHome integration (or don't add it when HA discovers it).
4. Build and flash the firmware (below) with a fresh `api_encryption_key`.
5. Jupiter `.env`: `VOICE_SATELLITE_ENABLED=true`, `VOICE_SATELLITE_HOST`, `VOICE_SATELLITE_API_KEY` (same value as the firmware's `api_encryption_key`), `VOICE_SATELLITE_NAME` (the node name the device runs), `VOICE_SATELLITE_SPEAKER` (e.g. `media_player.kitchen`). Also needs `STT_URL`, `TTS_URL`, `HA_URL`, `HA_TOKEN`. Full table: `docs/ENV_VARS.md` → Voice satellite.
6. `docker compose up -d --force-recreate orchestrator`. A bad config logs `[CONFIG] VOICE_SATELLITE_ENABLED=true but …; disabling the voice satellite.` and stays off.
7. Check: `docker logs brain-orchestrator 2>&1 | grep SATELLITE` shows `connected, listening for runs`; "Hey Jess, what time is it?" answers on the room speaker.

Turn off: `VOICE_SATELLITE_ENABLED=false` + `docker compose up -d --force-recreate orchestrator`.

### Add a device

1. New device: out of HA's ESPHome integration, DHCP reservation, flashed with the **same** `api_encryption_key` as the others and a unique node name named after the room (`-s name <node>`, Firmware build + flash). Measure the room's levels first (Listening (VAD) → New room).
2. Jupiter `.env`: one line listing every device, **no spaces**, e.g. `VOICE_SATELLITE_DEVICES=atom-echo-kitchen@192.168.1.50=media_player.kitchen,atom-echo-study@192.168.1.51=media_player.study` (the existing device included). Comment out the single-device `VOICE_SATELLITE_HOST` / `_NAME` / `_SPEAKER` lines; keep them for rollback.
3. Check `.env` still sources: `bash -c 'set -euo pipefail; set -a; source .env' && echo ok` (a space breaks the monitoring render).
4. `docker compose up -d --force-recreate orchestrator` (`restart` isn't enough).
5. Verify + drills (both rooms alone, then both in earshot): `monitoring/README.md` → Voice Satellite → Adding a device.

Rollback: comment out `VOICE_SATELLITE_DEVICES`, uncomment the single-device lines, `docker compose up -d --force-recreate orchestrator`.

### Voice match

`orchestrator/voice_match.py` (module docstring = the spec); bridge side: `Satellite._check_voice` in `voice_satellite.py`. Per room (D14), default off (`VOICE_MATCH_DEVICES` empty). Settings: `docs/ENV_VARS.md` → Voice satellite.

**What it does.** A TV or game false-wakes the mic, the bridge records its dialogue as the question, and Jess answers it. On a device in `VOICE_MATCH_DEVICES`, the captured question is scored against the enrolled voiceprints right after listening ends, before the Helios check, STT and the brain (a TV false wake costs only CPU). Scored audio = the VAD's speech span, from 200 ms before speech started to 300 ms into the trailing quiet (a span under 1 s, or no speech start: the whole capture). Best cosine similarity below `VOICE_MATCH_THRESHOLD` (0.35) → the turn ends silently (no error sound: the device is already back on the wake word), turn result `not_recognized`, and its rate-limit slot is freed (a TV waking the mic six times must not lock out the owner).

**What it is not.** A security control. It is a TV filter: a recording of an enrolled voice passes, and a similar voice can. D8 stays the security assumption for every room, and the controls on what a voice turn may do stay where they are (`ha_guard`, `ha_intent`, the voice tool subset). The verdict never reaches the chat call: never make a tool depend on who is speaking. It doesn't help the VAD find where a question ends over a loud TV (`max_utterance`, D13): the VAD decides before voice match runs.

| Result (`bgw_satellite_voice_match_total{result}`) | Means | Turn |
|------|-------|------|
| `recognized` | Score ≥ threshold | Answered |
| `not_recognized` | Below the threshold: TV, game, a guest | Turned away, silent |
| `contested` | Below the threshold while another device also heard this wake word (maybe the owner from the next room) | Turned away, silent |
| `too_short` | Under ~0.3 s of audio to compare (a verdict about the audio, not a fault) | Turned away, silent |
| `unavailable` | Model or voiceprints missing / unreadable / wrong checksum / from another model, or `kaldi-native-fbank` missing | **Goes ahead unchecked** |
| `failed` | Scoring error, over 3 s (`VOICE_MATCH_TIMEOUT_S`), or the pool still busy with 2 calls | **Goes ahead unchecked** |

**Fails open** on purpose: a broken TV filter must not lock the owner out of the room's mic. While it is broken that room answers every voice, the TV too; quiet alert `VoiceMatchFailing` shows it (`monitoring/README.md` → Voice Satellite).

**Model + runtime.** WeSpeaker ResNet34-LM (VoxCeleb), ONNX, 26 MB, CC-BY-4.0 (attribution: D14), pinned by revision + sha256 in `voice_match.py`. Not baked into the image and not fetched at run time: the operator fetches it once to `VOICE_MATCH_MODEL_PATH`, and every load hashes the bytes it loads. Features: 80-bin Kaldi fbank (what WeSpeaker trained on) via `kaldi-native-fbank==1.22.3`, minus the per-utterance mean (exact pin: re-check scores on the measurement clips before a bump). onnxruntime on the orchestrator's CPU, ~40–80 ms a question (cold model load ~0.2 s), in the matcher's own 2-thread pool, never the event loop's shared one, so a hung call can't starve the rest of the orchestrator. One matcher serves every voice-match device. A background task loads it at startup and re-checks the model + voiceprints every 5 min, so the ready gauge follows `fetch`, `enroll` or a deleted file without anyone speaking.

**Voiceprints.** `VOICE_MATCH_VOICEPRINTS_PATH`: JSON, one 256-number unit vector per person (the mean embedding of their enrollment speech), ≤ 8 ids (`[a-z][a-z0-9_-]{0,31}`, a label the operator picks, never logged). Re-read whenever the file changes. A voiceprint made with another model is refused (`voiceprints_stale`): a model change means re-enrolling. Biometric: file 600 in a 700 directory named `voice_match` (config refuses another directory and keeps voice match off), never logged or served by an API, and the whole `voice_match/` directory is left out of the nightly backup (`scripts/backup_state.py`; `docs/BACKUP.md`). After a restore, enroll again.

**Enrollment clips** (the one exception to D9): `record` writes raw mic audio to `voice_match/clips/` (600, bare clip names only, so they stay inside the backup exclusion); `enroll` deletes them once the voiceprint is saved, unless `--keep-clips`. Raw voice is enough to clone a voice: delete kept clips when done.

**Measured once** (2026-11-25: one owner, one TV show, one mic, read-aloud speech). Clip scores: owner leave-one-out 0.63–0.70, owner talking over the TV 0.77 / 0.87, TV alone 0.12 / −0.01. Piece medians: owner 0.67, owner over the TV 0.68, TV alone 0.02, TV highest 0.30 (on 1.5 s pieces). At 0.35, on 2–3 s of speech: owner 98–100 % recognized, owner over the TV 92–100 %, TV 0 %; on 1.5 s pieces 95 / 84 / 0 %. Short questions score lower. A TV voice that sounds like an enrolled one was not tested.

**Set up** (owner's choice: the TV room on, other rooms off). While it works, a voice-match room answers enrolled voices only: guests and family there need their own voiceprint.

1. Deploy first: the image must be rebuilt with `kaldi-native-fbank` (CI does it on merge; the alert and Grafana panels ship with it). Then fetch the model: `docker exec brain-orchestrator python -m orchestrator.voice_match fetch` (`downloaded … bytes, checksum ok`).
2. Bridge off, because `record` needs the device's single voice-assistant connection: `VOICE_SATELLITE_ENABLED=false` + `docker compose up -d --force-recreate orchestrator`.
3. Record three clips on that room's satellite: `docker exec -it brain-orchestrator python -m orchestrator.voice_match record <device-node-name> me1`, then `me2`, `me3`. At `ready:` press the mic's button (or say the wake word) and read aloud for ~20 s (`--seconds`, 3–40): once from your usual spot, once across the room, once softer.
4. `docker exec brain-orchestrator python -m orchestrator.voice_match enroll owner me1 me2 me3`: prints each clip's leave-one-out score (≥ 0.5 good; a lower one is flagged, re-record it) and deletes the clips. Needs ≥ 2 clips and ~12 s of speech in all.
5. Jupiter `.env`: `VOICE_MATCH_DEVICES=<the TV room's node name>` (comma-separated, no spaces), `VOICE_SATELLITE_ENABLED=true`, then `docker compose up -d --force-recreate orchestrator`. Check: log `[SATELLITE] Voice match on for <device>`, and `bgw_satellite_voice_match_ready{device}` = 1.
6. Test: a question → `voice match recognized score=… audio=…ms` and an answer; the TV alone false-waking it → `voice match not recognized score=…` and silence.

Other commands (`docker exec brain-orchestrator python -m orchestrator.voice_match …`): `list` (voiceprint ids), `remove <id>`, `score <clip>…` (a recorded clip against the voiceprints, with the verdict at the current threshold). Guests and family: `record` their own clips, then `enroll <their-id> …` (≤ 8 ids; enrolling an existing id replaces it). Only `record` needs the bridge off.

**Tuning:** watch "Voice Match Scores by Band (24h)" and `retried` in "Voice Match Results (24h)" (`bgw_satellite_voice_match_retry_total`: turned away, then recognized on the same device within 30 s, most likely a false reject of the owner). Rising `retried` = too strict for that room; TV dialogue getting answered = too loose. Read the per-question `score=` lines first, then move `VOICE_MATCH_THRESHOLD` in small steps + recreate.

**Turn off:** empty `VOICE_MATCH_DEVICES` + `docker compose up -d --force-recreate orchestrator`. The voiceprints stay on disk until `remove`d.

### Firmware build + flash

`models/atom-echo-jess.yaml`: no HA bits; "Hey Jess" as a local model file (it also wakes on "Okay Jess"); wake word listens from boot; `api: reboot_timeout: 0s` (no reboot every 15 min while Jess isn't connected); `on_error` maps the `jess-*` codes to sounds; node name and friendly name are substitutions. Validated and compiled with ESPHome 2026.10.2.

Build dir: `atom-echo-jess.yaml`, `hey_jess.json`, `hey_jess.tflite` (plus `okay_jess.json` + `okay_jess.tflite` only if that model is uncommented) (from `models/`) and a `secrets.yaml` (gitignored) with `wifi_ssid`, `wifi_password`, `api_encryption_key`, `ota_password`, `ap_password`. The fallback-AP password used to be a literal in the YAML (still in git history), so use a new value.

```bash
# api_encryption_key / VOICE_SATELLITE_API_KEY: base64 of 32 random bytes
python3 -c 'import base64, os; print(base64.b64encode(os.urandom(32)).decode())'

# Build + flash over the air (<dir> = the build dir above)
docker run --rm -it -v <dir>:/config -v <dir>/.cache:/cache ghcr.io/esphome/esphome:stable \
  -s name <node> run atom-echo-jess.yaml --device <ip>

# Keep an existing unit's identity (the configured node name must match the name):
esphome -s name atom-echo-kitchen -s friendly_name "Kitchen Mic" run atom-echo-jess.yaml --device <ip>
```

First flash of a blank device: USB (web.esphome.io). After that, OTA. A new API key = reflash **every** device (one shared key) + `.env` + recreate the orchestrator. Firmware is always flashed by hand; CI never flashes devices.

**Firmware rules (lock-up fix, 2026-11-11).** In the first live test a second "Hey Jess" mid-run deadlocked the device: the speaker retried "Parent bus is busy" forever, and the device stayed connected (alert green) but deaf. Causes: the media player's `on_idle` restarted the wake word during the voice run, and the wake-detected automation waited for its beep with no timeout. Mic and speaker share one I2S bus, so the YAML now follows these rules (keep them when editing it):

- Stop the wake word, and wait for it to stop, before any sound. `play_sound` also waits for the voice assistant to release the mic, and stops the wake word twice (a start already pending survives one stop).
- Every wait is bounded; a sound that can't finish is cancelled, so the media player can't keep retrying it.
- `start_wake_word` refuses while the speaker amp is on. No `on_idle` restart: whoever plays a sound restarts the wake word when done.
- `on_end` waits for the voice assistant to go idle and leaves the restart to `play_sound` when a sound is playing. `on_client_disconnected` restarts the wake word (a run cut by a disconnect goes idle without `on_end`/`on_error`). Push-to-talk waits for the wake word to stop. A run that never starts (Jess not connected) goes back to the wake word.
- Self-heal `interval:` (15 s): nothing running for two checks in a row → restart the wake word (WARN log); a voice run still "running" after ~60 s → `voice_assistant.stop`.

### False wakes

- **Signal:** a wake followed by nothing said is almost always false. `sum by (wake_word) (increase(bgw_satellite_turn_total{result=~"no_speech|empty_transcript|not_recognized"}[24h]))` against all wakes (`result!="duplicate"`: a duplicate is the same wake counted on a second device); add `device` to the `by` to compare rooms. In a voice-match room a TV or game false wake ends as `not_recognized` (a guest does too). Grafana "Wakes vs. False Wakes by Wake Word (24h)". `{helios="woken",result="empty_transcript"}` = Helios booted for nothing.
- **A TV or game in the room:** voice match (D14, Voice match above) turns its false wakes away silently instead of answering the dialogue. It doesn't stop the wakes themselves.
- **Tune:** `probability_cutoff` in the wake word's manifest (`models/hey_jess.json`), useful range 0.95–0.99: higher = fewer false wakes, more missed ones. Rebuild + OTA.
- **Still bad:** retrain the model with more negatives from the room (TV, radio).
- The rate limit (6 turns / 5 min) caps the damage from a TV that keeps waking it.

### Known limits

- Devices are env-configured (≤ 8) and share one API key, readable from any device's flash (Connection).
- Duplicate wakes (D11): the first device to report wins, not the nearest; if it then hears nothing, nobody answers. Two people saying "Hey Jess" in two rooms within 3 s get one answer, and a TV or game false-waking one room swallows a real wake in another for that long. A device whose wake report is held up more than 3 s (beep waiting on its bus) answers too.
- Two rooms answering at once queue on the single llama slot and the one VoxCPM2 worker (a long streamed reply can then stall → `VoiceReplyCutShort`), and share the process-wide one-reply voice style. The rate limit is per device, not bridge-wide.
- A device whose loop crashed stays offline until the orchestrator restarts (Lifecycle). A skipped `VOICE_SATELLITE_DEVICES` entry has no connection gauge: only `VoiceSatelliteConfigInvalid` shows it.
- Energy VAD can't tell the user from a TV or another person talking. Voice match (where it's on) turns a TV away only after the capture, so a loud TV still costs a full listening run.
- A room much louder than ~0.045 RMS (TV on ≈ 0.075) false-starts and records to the 15 s cap (`max_utterance`, answer ~15 s late): loudness alone can't separate a loud room from steady speech (D13). Before enabling a satellite in a new room, measure the room's levels first; if it is much louder than ~0.045, expect `max_utterance`.
- No follow-up listening: every question needs the wake word (or the button).
- A turn that hits `CHAT_TIMEOUT_S` (300 s) may already have run tools (reminder set, light switched) before the device plays the error sound.
- No error sound when nothing is connected (orchestrator down, bridge off): ESPHome logs `No API client connected`, so you hear the wake beep, then silence.
- Reply audio is reachable without a token by its unguessable URL: a short reply's clip in `/tmp/brain_audio` for ≤ 1 h, a long reply's stream in RAM until 300 s after it ends.
- Progressive replies are measured on a Nest Hub Max only. Another speaker model may need more (or less) than 8 s buffered before it plays: measure it first (play a stream, poll the HA `media_player` state) — before the living-room mic goes in.
- An `ok` turn doesn't guarantee the whole reply was heard: `_announce_voice` returns once `play_media` is accepted, so a later chunk's failure only shows in `bgw_tts_progressive_total` (no error sound on the device).
- A reply cut short is still remembered whole in the follow-up history (D7): a follow-up can refer to a part never heard.
- Anyone in the room has full access (D8). `jess-asleep` and `jess-error` share a sound.
- Voice match (D14) is a TV filter, not access control: a recording of an enrolled voice passes, a similar voice can, and when it fails it fails open (that room answers every voice until `VoiceMatchFailing` is fixed). In a voice-match room, guests and family get silence until enrolled.
- Voice match + two devices: one "Hey Jess" heard by both, and the voice-match room reports first. It may not recognize a voice from the next room, the other device stays quiet as a duplicate, and nobody answers (`contested`; say it again nearer).
- Voice match was measured once (one owner, one TV show, one mic, read-aloud speech). Short questions score lower (1.5 s pieces: 95 % of the owner's recognized, 84 % over the TV), so a one-word question ("stop") can be turned away.

**Tests:** `orchestrator/tests/test_voice_satellite.py` (fake ESPHome client, respx STT/HA, injected brain; VAD cases built from the room levels measured 2026-11-11; the listen-end counter + log line; also `skip_auto_learn_var`, the config validator, `DropPayloadArgsFilter`, shutdown; several devices: `VOICE_SATELLITE_DEVICES` parsing + skip-by-position, the config-problems gauge, `WakeArbiter` + duplicate runs, per-device speakers and metric labels, the TaskGroup loop). Needs an orchestrator image built with `aioesphomeapi`. The `_announce_voice` flags it added (`ignore_dnd`, `style`, `allow_fallback`, `record_history`): `tests/test_announce_speaker_liveness.py`. Progressive replies: `tests/test_audio_stream.py` (chunking, WAV parsing, stream lifecycle, outcomes, limits) and `tests/test_announce_progressive.py` (`_announce_voice(..., progressive=True)`). Voice match: `tests/test_voice_match.py` (speech span, voiceprint file validation + cache, matcher and its pool, enrollment quality check, CLI incl. path refusals, `fetch` via respx, `record` with a stubbed `APIClient`; onnxruntime stubbed; the fbank tests skip without `kaldi-native-fbank`, and the two real-model tests run only with `VOICE_MATCH_TEST_MODEL=<model path>`) and the voice-match cases in `test_voice_satellite.py` (verdicts, fail-open, `contested` claims, freed rate-limit slot, what a turned-away turn skips, the verdict never reaching the chat call, the shared matcher, upkeep task, config checks).

**Monitoring:** metrics, `VoiceSatelliteDisconnected`, `VoiceSatelliteConfigInvalid`, `VoiceReplyCutShort`, `VoiceMatchFailing`, Grafana row: `monitoring/README.md` → Voice Satellite.

### HA Assist pipeline (Wyoming; the ATOM Echo no longer uses it)

HA's own voice pipeline, for HA Assist and for installs that flash `ha_automations/atom_echo.yaml` (mic-only template, TTS redirected to a Cast speaker by HA) instead of the satellite firmware:

```
wake word on the device -> HA voice pipeline
    -> Wyoming Whisper STT (:10300, wyoming-faster-whisper)
    -> HA Conversation Agent -> Brain Gateway :8888
    -> Wyoming TTS bridge (:10301, container `wyoming-jessica-tts`) -> TTS (`TTS_URL`; gets no audio from the Jupiter server)
```

- **Known gap:** the HA Conversation Agent still points at `http://10.0.0.195:8888` (Helios); the orchestrator has lived on Jupiter (`http://10.0.0.248:8888`) since the HA migration, so HA Assist turns fail at the conversation step until the agent's base URL is repointed in the HA UI (Settings → Voice assistants → the Jess conversation agent). The ATOM Echo is not affected: it goes through the voice satellite.
- **TTS bridge:** `wyoming-jessica-tts` (name kept for HA wiring back-compat) bridges Wyoming → the HTTP TTS server at `TTS_URL`. It advertises the TTS program `jessica-tts` and the voice `jessica` (`tts/wyoming_jessica_bridge.py`): wire IDs existing HA voice pipelines reference, so don't rename them. After the Jupiter move it gets no audio: it runs on Helios, and the Jupiter server admits Jupiter's Docker networks only (see VoxCPM2 on Jupiter). Default voice: `TTS_VOICE` env / `user_profile.yaml` `voice:`; the live deployment uses a personal reference clone (`voice: "jessica"`).
  - **Fresh install note:** the bridge advertises a voice named `jessica` (wire ID, kept for back-compat); the compose default `--voice` is `default`. Either set `TTS_VOICE=jessica` in `.env` (matching the wire ID) AND `POST /voices/load` to register a `jessica` voice on your TTS server, OR change the advertised wire ID in `tts/wyoming_jessica_bridge.py` to match your registered voice name. Without alignment, HA TTS calls return HTTP 400 from the TTS server with no audio (silent on the HA side).
- `ha_automations/hey_jess.json` still carries the old manifest values (`probability_cutoff` 0.5); `models/hey_jess.json` has the trainer's.

**Key files:** `ha_automations/atom_echo.yaml`, `ha_automations/hey_jess.{json,tflite}`, `tts/wyoming_jessica_bridge.py`, `tts/Dockerfile.wyoming-jessica`

## TTS Pacing

Qwen3-TTS (`Qwen3-TTS-1.7B-Base`) on Helios (GPU1 RTX PRO 5000, port 8002) is the rollback TTS — **disabled since 2026-10-24**: the Qwen3.8-Flash-Next brain uses its ~4.5 GiB on GPU1, so it only comes back with the 27B brain rollback (`tts/llama-server-primary-27b-q6k.service` header). The live orchestrator voice is VoxCPM2 on :8004 (see VoxCPM2 TTS server below). The pacing notes here are Qwen-specific. The GPU1 pin comes from a systemd drop-in, `/etc/systemd/system/qwen-tts.service.d/gpu1.conf` → `Environment="CUDA_VISIBLE_DEVICES=1"` (added 2026-09-28; before that the unit's `QWEN_TTS_DEVICE=cuda:0` with no `CUDA_VISIBLE_DEVICES` silently put it on the 5090 next to the brain). Pacing control:

- **Sentence pauses:** `inject_sentence_pauses()` in `/home/labadmin/server.py` on Helios — inserts `...` between sentences for calmer delivery

```bash
# Restart TTS after pacing changes (only when qwen-tts is re-enabled for a rollback)
ssh labadmin@10.0.0.195 'sudo systemctl restart qwen-tts'
```

TTS announcements support per-speaker targeting via `_announce_voice(text, speaker="media_player.bedroom_pair")`. Without an explicit `speaker=`, the target comes from the `/settings` Speakers panel (`announcement_routes.route_for(type)`), else the legacy `REMINDER_SPEAKER` / `MORNING_BRIEFING_SPEAKER` / `FOCUS_AUDIO_PLAYER` env vars (comma-separated = multi-room broadcast). Categories: `selfcare`, `reminder`, `calendar`, `ambient`, `progress`, `focus`, `briefing`, `temperature` (closet heat alerts; panel row "Server closet temperature"). `temperature` was added after the panel shipped: left unset it follows the panel `default` → `reminder` route (then legacy `REMINDER_SPEAKER`), as before it had a row. The morning and evening briefings and the wind-down nudge call `_announce_voice(..., speaker=None, announcement_type="briefing")`, so they follow the panel's `briefing` route (then `MORNING_BRIEFING_SPEAKER`); keep new scheduled announcements on `speaker=None` so the panel can route them.

Other `_announce_voice` flags (defaults keep the announcement behaviour; the voice satellite sets all of them):

| Flag | Default | Effect |
|------|---------|--------|
| `ignore_voice_session` | `False` | Play even while a voice session holds announcements (see Reminder Voice Retry) |
| `ignore_dnd` | `False` | Play under Do Not Disturb. Only for the reply to something just asked out loud (voice satellite, D4); proactive announcements never set it. Vacation mode is checked first and ignores it: nothing plays |
| `style` | `None` | TTS style note instead of the announcement-type default |
| `allow_fallback` | `True` | `False` = report failure when every target is unavailable instead of falling back to the reminder speakers (like `manual`) |
| `record_history` | `True` | `False` = metrics only, no `announcement_history` row (`_record_announcement(..., persist=False)`) |
| `progressive` | `False` | Text of 2+ chunks on a WAV backend: start the speaker on a stream URL after ~8 s of audio, synthesize the rest while it plays (`audio_stream.py`; Voice satellite → Progressive replies). Returns after `play_media`, so later chunk failures never reach the result |

### Speaker liveness (dead-speaker skip + fallback)

HA returns 200 for `play_media` on an `unavailable` Cast entity, so a dead speaker used to log as delivered. `_announce_voice` now checks each target's HA state BEFORE synthesizing TTS:

| HA state result | Treated as |
|-----------------|-----------|
| `unavailable` or 404 | dead — skipped |
| `unknown`, `off`, any other state, HA error/timeout | live — attempted |

- If every routed speaker is dead, falls back to the live reminder-route speakers — for every `announcement_type` except `manual` (`/api/announce` naming a speaker), which fails honestly (HTTP 502), and calls with `allow_fallback=False` (voice satellite replies).
- Return dict may carry `unavailable` (dead targets) and `fallback` (speakers used instead).
- Speaker ids must match `media_player\.[a-z0-9_]+` — enforced at announce time, in the Speakers panel validator (`announcement_routes._validate_speaker_string`), and on a routine's `speaker` (`routines_config`). The state read is `ha_integration.fetch_live_state` (shared with the chat and device paths), over the announcer's own client, `HA_URL` and token, 10 s cap on the whole read; an id that fails the entity format check is not read (treated live).
- Metrics: `bgw_announcement_speaker_unavailable_total{speaker}` (configured speakers, else `other`; pre-seeded at 0 by `seed_announcement_metrics` at startup), `bgw_announcement_fallback_total{type}`, and every read on `bgw_ha_target_check_total{path="announce"}` (one per target speaker, satellite replies included). Alert `AnnouncementSpeakerUnavailable` — see `monitoring/README.md`.
- Fix for a dead speaker is physical: power-cycle it; a stereo pair that doesn't return in HA needs re-pairing in Google Home.

## VoxCPM2 TTS server (port 8004)

The live voice, replacing Qwen3-TTS (:8002). It ran on Helios GPU1 from 2026-10-15 and moves to **one of Jupiter's two RTX 5080s** (see VoxCPM2 on Jupiter below) so the brain can use GPU1 for its 262144 context. Jupiter `.env` then has `TTS_URL=http://host.docker.internal:8004`. The Helios unit stays installed but disabled, as rollback. `qwen-tts` on :8002 is an older rollback, disabled since 2026-10-24. Chosen over a Qwen3-TTS clone and IndexTTS-2.5 by listening A/B; also Apache-2.0 vs IndexTTS's bilibili license.

| Property | Value |
|----------|-------|
| Unit / source | `voxcpm-tts.service` / `tts/voxcpm_server.py`. Repo copies: `tts/voxcpm-tts-jupiter.service` (Jupiter, live after the move), `tts/voxcpm-tts.service` (Helios, rollback), `tts/voxcpm_server.py`; packages pinned in `tts/requirements-voxcpm.txt` |
| Model | `openbmb/VoxCPM2` (Apache-2.0, 2B), weights copied to `/home/labadmin/models/VoxCPM2`, loaded offline; HF revision + sha256s in the unit header |
| GPU / VRAM | One Jupiter RTX 5080 (16 GB), picked by UUID in `/etc/voxcpm-tts.env` (the two cards are identical). ~7.4 GiB fresh; 13.1–13.8 GiB after the install's longest texts (the PyTorch cache keeps its peak and is never released; on Helios ordinary texts took it to ~9.7 GiB). A 10 GB card is too small (Saturn's RTX 3080 was ruled out 2026-11-12). On Helios it shared GPU1 with part of the brain, which then decoded at ~30–85 instead of ~135–180 tok/s while it synthesized |
| Speed | Short sentences ~0.8–2.2 s on the 5080 (~1.3–1.7× the Helios RTX PRO 5000, table below); ~0.4× real time on long text (1990 chars in ~36 s); output 24 kHz WAV (`VOXCPM_OUTPUT_SR`, same rate as Qwen) |
| Startup | first-ever start ~100 s on Jupiter (torch.compile); warm ~15–30 s — compile cache in `/var/cache/voxcpm`, persists across boots |
| API | Same as `tts/server.py`: `/health`, `/voices`, `/tts` (honors `emotion`), `/v1/audio/speech` (honors OpenAI `instructions`) |
| Voices | Same `voices.json` as the Qwen server (`VOXCPM_VOICES_DIR`); only `ref_audio` is used — reference-only cloning keeps the timbre, not the clip's mood, so the style note can steer. The orchestrator asks for the voice named by `TTS_VOICE` (`config.py` default `default`, the profile's voice when blank; `docker-compose.yml` passes `${TTS_VOICE:-jessica}`). The live deployment sets `jessica`, the personal cloned voice |
| Logs | `journalctl -u voxcpm-tts` on Jupiter (text never logged, lengths only). **Not in Loki or the self-audit:** Jupiter's promtail ships Docker container logs only. On Helios this unit's journal was shipped by promtail-helios |

**Style note:** `emotion` / `instructions` becomes a VoxCPM2 controllable-cloning prefix, `(calm, gentle and reassuring)text`. No note = the model infers prosody from the text.

**Server guards:** `()` / `[]` and their NFKC lookalikes are stripped from body text (so text can't inject a style note); text capped at 2000 chars (`VOXCPM_MAX_CHARS`), style at 80; more than 8 pending requests → 503 (`VOXCPM_MAX_PENDING`); `/health` returns 503 when no voice is usable; refuses to start without CUDA (`VOXCPM_REQUIRE_CUDA=true`).

**Sandbox** (mirrors `llama-server-primary`). On Jupiter: nologin `voxcpm` user; systemd listens for it (`tts/voxcpm-tts-jupiter.socket`, socket activation) on `172.17.0.1:8004` (Docker's bridge gateway, what `host.docker.internal` resolves to in containers), and the socket admits Docker's address pools only (`172.16.0.0/12 192.168.0.0/16`; no loopback, no LAN, no tailnet). The service itself runs with `IPAddressDeny=any`, so the server process can't open connections of its own: an allow-list on the service would also have let it reach every container's internal ports. A host-side `curl` times out as well (observed; systemd's filter, no netfilter rule; not relied on), so test from a container. **Bearer key:** every path but `/health` needs `Authorization: Bearer <key>` from `/etc/voxcpm-tts/api-key` (root:voxcpm 640; a missing or short file fails the start); the orchestrator sends `TTS_API_KEY` only to `TTS_URL`'s origin (`orchestrator/model_auth.py`; the Telegram bot's own client via `auth_headers()`), and a mismatch logs `[TTS_AUTH]` and shows as `TTSSynthesisFailing`. Why: the server speaks in a cloned voice, Cast speakers play audio from any LAN host, and every container on Jupiter (Immich, Audiobookshelf, Grist, …) can route to it. The key also leaves the Wyoming bridge (no key) with nothing, so a stray `docker compose up -d` of it on Jupiter can't become an open voice relay. Other guards: request bodies over 64 KB → 413 before they're read, ≤ 32 open connections, 64-char name fields, no `/docs`/`/openapi.json`, `/health` shows the model's base name only. `ProtectHome=tmpfs` hides the checkout and its `.env`; `/mnt`, `/media`, `/srv`, `/opt` (Prometheus/Loki/Paperless/Immich data, Actual) are inaccessible. On Helios: nologin `llama` user, `ProtectSystem=strict`, `ProtectHome=tmpfs` + read-only binds of the venv, uv Python, voices and weights dirs, `DevicePolicy=closed`. `DeviceAllow` **must include `/dev/nvidia0`** even when the card is another one — CUDA opens it while enumerating, and without it torch silently falls back to CPU (~7 s/sentence). Install steps (uv-managed Python 3.11 venv, pinned `voxcpm`/torch cu128, per-user ACLs): unit header.

Env vars: `VOXCPM_*` — `docs/ENV_VARS.md` → TTS.

**Original cutover, Qwen3-TTS → VoxCPM2 on Helios (done, history; the Jupiter move is below):**
```bash
cp .env .env.bak-qwen-tts
# set TTS_URL=http://10.0.0.195:8004 in .env
docker compose up -d --force-recreate orchestrator
docker logs brain-orchestrator 2>&1 | grep '\[TTS\] Backend'   # confirm :8004
```
Rollback to Qwen3-TTS: only together with the 27B brain rollback (`qwen-tts` is disabled and no longer fits next to Flash-Next) — re-enable `qwen-tts`, set `TTS_URL` back to :8002, `docker compose up -d --force-recreate orchestrator`. (`.env.bak-qwen-tts` predates later `.env` changes, incl. the 2026-10-24 model names + `VOICE_THINKING_ENABLED`; don't `cp` it over a Flash-Next `.env`.) A Wyoming bridge still pointed at :8002 gets no audio now. The Wyoming bridge (`wyoming-jessica-tts`) reads `--tts-url ${TTS_URL}` from the `.env` of the compose host it runs on. After the Jupiter move it can't reach the voice (it runs on Helios; the Jupiter server admits Docker networks on Jupiter only), so HA Assist has no Jess voice.

```bash
sudo systemctl restart voxcpm-tts      # on Jupiter: the live voice (after the move)
journalctl -u voxcpm-tts -f
# Keep voxcpm-tts disabled on Helios (its ExecStartPre refuses only next to a 262K brain unit, not the live 64K one)
```

**Monitoring:** blackbox probe `service="tts-voxcpm"`, `node="jupiter"` on `http://host.docker.internal:8004/health` (blackbox has the host-gateway `extra_hosts` entry) feeds `TTSDown` (quiet Pushover; `monitoring/README.md` → TTS on Jupiter). The Qwen3-TTS :8002 probe (`service="tts"`) was removed 2026-10-24 when `qwen-tts` was disabled — restore it in `monitoring/prometheus/prometheus.yml.template` if it is re-enabled. No server-side `/metrics` yet; the GPU side comes from `nvidia-gpu-exporter` on Jupiter.

### VoxCPM2 on Jupiter (RTX 5080): move + cutover runbook

**Why (2026-11):** at its native 262144 context, the brain of the time needed ~42.9–43.7 GiB of Helios GPU1. VoxCPM2 (7.4 GiB fresh, up to ~9.7 GiB with ordinary texts) no longer fit beside it. Moving the voice also stopped speech from slowing the brain's decode. Since 2026-12-08 the brain runs on the RTX 5090 alone and GPU1 is free (`docs/internal/QWEN4_UNBOUND.md`); the voice stays on Jupiter, which is always on while Helios sleeps.

**Why Jupiter:** the first target, Saturn's RTX 3090, passed every check but speed (2026-11-12): 1.75–2.1× Helios, the card 99–100 % busy at ~1.7 GHz. Two RTX 5080s went into Jupiter on 2026-11-21 (owner decision; Saturn stays as the backup box with the 3090). Jupiter is always on and already runs everything else Jess needs, so the voice adds no new box to depend on.

**What the voice depends on afterwards:** Helios (brain, STT) **and** Jupiter (TTS). STT stays on Helios's CPU, because moving it frees no VRAM.
- **Behavior change:** announcements that failed while Helios slept will now speak. That was 377 in the 30 days before the move: selfcare 218, calendar 100, routine 30, ambient 24, and others. Quiet hours and DND still apply.
- **Alerts, all quiet** (`monitoring/README.md` → TTS on Jupiter):
  - `TTSDown`: the server doesn't answer `/health`.
  - `TTSSynthesisFailing`: it answers, but synthesis keeps failing.
  - `TTSGPUMemoryLow`: more than 14.5 GiB used on the voice card (almost always an experiment beside the voice).
  - `TTSGPUUnmonitored`: Prometheus can't tell which card is the voice's (`JUPITER_TTS_GPU_UUID` unset or wrong, GPU exporter down).
  - `JupiterGpuDriverBroken`, `NvidiaModuleMissing` (warns before a reboot into a kernel with no NVIDIA module), `NvidiaModuleCheckStale`.
- Jupiter runs all of production. The voice process holds ~4 GiB of RAM and one CPU thread while it speaks; an experiment on the other 5080 competes for Jupiter's RAM and CPU too.

**Who can call it:** containers on Jupiter only (see Sandbox above). The Wyoming bridge (`wyoming-jessica-tts`, :10301, no auth, on Helios) loses TTS after the move. That breaks the HA Assist voice path, which already doesn't work (see CLAUDE.md known gaps). Never "fix" this by binding the server to the LAN or adding the LAN to its allow-list: that turns the bridge into an open relay for the cloned voice. Don't run the bridge on Jupiter either: `docker compose up -d` without service names would start it there, publishing :10301 to the LAN.

**1. Install (done 2026-11-21, on Jupiter):** steps 0–7 in the header of `tts/voxcpm-tts-jupiter.service`. Everything is copied from the working Helios install and checked by sha256. Also installed: the GPU exporter (`monitoring/gpu-exporter/nvidia-gpu-exporter-jupiter.service`) and the NVIDIA module check (`scripts/check_nvidia_modules.py` + `scripts/nvidia-module-check/`). Both 5080s need **Above 4G Decoding** on in Jupiter's BIOS (turned on 2026-11-22): with it off the firmware gives PCI devices one 1.25 GB window below 4 GB, the second card's 256 MB BAR1 doesn't fit ("BAR1 is 0M" in `dmesg`), and `nvidia-smi` lists one card. With it on, each card gets its full 16 GB BAR1. The voice runs on the bus-0b card since 2026-11-24 (bus 0c 2026-11-22 → 11-24), which makes it `cuda:0`: unpinned single-GPU tools land on the voice. The bus-0c card drives the closet monitors and is the experiment card.

**2. Compare with Helios before cutting over.** `scripts/tts_compare.py` (stdlib; its docstring has the `docker run` line): the Jupiter server admits containers only. Generic sentences only. Three rounds per sentence, compare the middle value: one run is noisy.

Measured 2026-11-21 on bus 0b (before the BIOS change; the two cards are identical), Helios with the brain idle. Re-checked 2026-11-22 on bus 0c (Jupiter only, Helios not loaded again after its GPU fault): short-sentence medians 0.91 / 0.85 / 1.97 / 1.64 s, the same as bus 0b. **The voice moved back to bus 0b on 2026-11-24**: the bus-0c card has the two HDMI ports, so it drives the closet monitors. The same three short sentences took 0.72–1.78 s on bus 0b against 0.78–2.13 s on bus 0c just before; the long-text memory test was not re-run (13.1 GiB peak on bus 0b on 2026-11-21, above).

| Short sentence | Helios | Jupiter 5080 | Ratio |
|---|---|---|---|
| #1 (34 chars) | 0.62–0.67 s | 0.85–0.97 s | 1.28–1.57× |
| #2 (32 chars) | 0.47–0.57 s | 0.78–0.91 s | 1.48–1.93× |
| #3 (87 chars) | 1.43–1.53 s | 1.88–2.20 s | 1.31–1.44× |
| #4 (79 chars) | 1.15–1.19 s | 1.50–1.69 s | 1.26–1.47× |

(Ranges = the medians of separate rounds; pooled, 1.36–1.68×, so +0.3–0.5 s per sentence.) A 200 ms trace: the 5080 97 % busy at ~2730 MHz, ~193 W of 360, one CPU thread pegged at ~4.2 GHz (the 5800X boosts to 4.56): the card is the limit again. The RTX PRO 5000 has ~30 % more cores and ~40 % more memory bandwidth than a 5080.

| Long text (varied, `long` mode) | Jupiter 5080 |
|---|---|
| ~600 chars, plain / styled | 11.2 s / 12.3 s (≈28–30 s of audio) |
| ~1200 chars, plain / styled | 21.9 s / 20.8 s (≈51–54 s of audio) |
| ~1990 chars, plain / styled | 35.8 s / 36.6 s (≈88–90 s of audio) |

Memory: 7.4 GiB fresh, 13.1 GiB peak after the long runs on bus 0b and 13.8 GiB on bus 0c (2026-11-22; the long texts came out as 86–96 s of audio instead of 88–90), no CUDA out-of-memory error. The Helios long-text column is missing: Helios GPU1 dropped off the PCIe bus (kernel `Xid 79`) at the first long request (2026-11-21 19:51), see `docs/internal/HELIOS_INFRASTRUCTURE.md` → GPU1 dropped off the bus. The old test text (one sentence repeated) is not representative: the model spoke an 816-char repeat with a style note for 104 s and a 1377-char repeat took 61 s; real replies are varied, and the orchestrator's callers send ≤ 400-char sentences (dashboard), ≤ 320-char chunks (satellite) and ≤ 1200 chars (Telegram).

Pass lines:
- **Speed:** each short sentence at most ~1.5× its Helios time, and none over ~2 s. **Borderline on the 5080:** #1 and #2 cross 1.5× in some rounds, #3 sits at ~1.9–2.2 s. The owner decides after a listening test in dashboard call mode, or keeps the voice on Helios at 64K;
- **Long texts:** the ~2000-char runs finish in under ~45 s (the orchestrator gives up at 60 s): **pass** (~36 s);
- **Memory:** every run HTTP 200, no CUDA out-of-memory error in the journal, at most 14 GiB used on the voice card: **pass, but close** (13.1 GiB on bus 0b, 13.8 GiB on bus 0c). Real callers rarely send 2000 chars (dashboard ≤ 400-char sentences, satellite ≤ 320-char chunks, Telegram ≤ 1200), but a long announcement can still grow it; `TTSGPUMemoryLow` fires at 14.5. It can still creep over time, so a week after cutover check the 7-day peak in Prometheus (Jupiter): `max_over_time(nvidia_smi_memory_used_bytes{node="jupiter", gpu_role="tts"}[7d]) / 2^30`;
- **Listening:** a styled reply sounds the same as on Helios (`tts_compare.py listen`).

**3. Cutover** (~5 min; chat and voice are offline for ~1 min while the brain restarts):
1. Jupiter `.env` gets, **before** the merge: `JUPITER_TTS_GPU_UUID=GPU-<voice card uuid>` (the value in `/etc/voxcpm-tts.env`), so the deploy's monitoring render labels the voice card (else `TTSGPUUnmonitored` fires); and `TTS_API_KEY=<the value of /etc/voxcpm-tts/api-key>` (`sudo cat` it; without it every synthesis gets 401 and `TTSSynthesisFailing` fires). The key is only sent to `TTS_URL`'s origin, so adding it while `TTS_URL` still points at Helios is harmless.
2. Merge the PR. CI deploys Jupiter: the probe moves to `host.docker.internal`, blackbox gets the host-gateway entry, and the orchestrator is rebuilt with the satellite wake fix.
3. Jupiter (`/home/labadmin/gateway_nerves`):
   ```bash
   cp .env .env.bak-tts-helios
   # set TTS_URL=http://host.docker.internal:8004 in .env
   docker compose up -d --force-recreate orchestrator
   docker logs brain-orchestrator 2>&1 | grep '\[TTS\] Backend'   # confirm host.docker.internal:8004
   scp tts/llama-server-primary.service tts/voxcpm-tts.service labadmin@10.0.0.195:/tmp/
   ```
4. Helios (`ssh labadmin@10.0.0.195`; the 64K unit is already backed up as `/etc/systemd/system/llama-server-primary.service.64k.bak`). Done 2026-11-23, kept as a record: `tts/llama-server-primary.service` was the 262K unit then and is the 64K Unbound unit now, so don't re-run this step:
   ```bash
   sudo systemctl disable --now voxcpm-tts
   # The new voxcpm-tts.service has an ExecStartPre guard: it refuses to start while the 262K brain
   # unit is installed, so a stray `systemctl restart voxcpm-tts` can't squeeze the brain. (`mask`
   # doesn't work here: the unit file lives in /etc/systemd/system.)
   sudo install -m 644 /tmp/llama-server-primary.service /tmp/voxcpm-tts.service /etc/systemd/system/
   sudo systemctl daemon-reload && sudo systemctl restart llama-server-primary
   nvidia-smi   # expect GPU0 ~29.1 GiB, GPU1 ~42.9 GiB, no python process
   ```
5. Verify:
   - **vision at 262K**, never measured with a full-size photo: send a full-resolution phone photo in dashboard chat, once at the start of a chat and once after a long one. After each, `nvidia-smi` on Helios must still show at least 1 GiB free on GPU0. If not, roll back, or try `-ub 256` (another ~1.2 GiB free on GPU0, 26 % slower long prefill);
   - a spoken reply in dashboard chat;
   - a test announcement;
   - one satellite turn;
   - `probe_success{service="tts-voxcpm"}` = 1, and `ALERTS{alertname=~"BrainFailedToStart|TTSDown|TTSSynthesisFailing|TTSGPUUnmonitored"}` is empty;
   - note a new `bgw_chat_ttft_seconds` baseline: the first turn after a Helios wake is a cold prefill, ~16 % slower on long prompts at `-ub 384`;
   - the Grafana TTS latency panel, against the Helios baseline (30 days before the move): `bgw_voice_tts_seconds` p50 1.69 s, p95 4.64 s, p99 7.81 s; `bgw_tts_latency_seconds` p50 1.79 s, p95 4.96 s, p99 8.8 s;
   - brain decode no longer drops while a reply is spoken.

**Rollback** (~3 min): header of `tts/llama-server-primary.service`. In order: Helios 64K unit + `voxcpm-tts` back on, then Jupiter `TTS_URL` back, then (in a PR) point the probe back at Helios and move `'tts'` back to Helios in `frontend/src/lib/constants.ts`. `TTSDown` follows the probe's `node` label, so it needs no change. Jupiter's `voxcpm-tts` can keep running meanwhile; stop it to free the card.

**Moving the voice to the other 5080:** put that card's UUID in `/etc/voxcpm-tts.env` and in Jupiter's `.env` (`JUPITER_TTS_GPU_UUID`), then `sudo systemctl restart voxcpm-tts` and `scripts/generate-configs.sh && scripts/reload-monitoring.sh`. Re-run the memory test (`tts_compare.py long`). Move the experiment pin to the card the voice left.

**Jupiter experiments must be pinned to the other 5080, by UUID.** llama.cpp's auto-fit and most tools use every GPU they can see, and single-GPU tools take `cuda:0`, which is the voice card since it moved to bus 0b (2026-11-24); the two cards are identical, so pin by UUID, never by index or name: `export CUDA_DEVICE_ORDER=PCI_BUS_ID` and `export CUDA_VISIBLE_DEVICES=GPU-<experiment card uuid>`. Docker containers need nvidia-container-toolkit (not installed on Jupiter) and then `--gpus device=GPU-<experiment card uuid>`. An unpinned experiment shares the voice card: it slows synthesis, and one that fills the card makes synthesis fail while `/health` stays green. `TTSGPUMemoryLow` (more than 14.5 GiB used) and `TTSSynthesisFailing` (5 failures in 30 min) catch most of that; a co-tenant up to ~7 GiB beside a fresh voice only shows as slower speech. Jupiter runs all of production: keep experiments small, publish them on `127.0.0.1` only (`-p 127.0.0.1:PORT:PORT`), and stop them when done. Check which card each process is on with `nvidia-smi --query-compute-apps=gpu_bus_id,pid,process_name,used_memory --format=csv`.

## Voice style

How Jess *sounds* (not what she says), chosen per utterance by `orchestrator/voice_style.py` and sent to the TTS as a style note. Qwen3-TTS accepts and ignores it, so it is harmless on the :8002 rollback (disabled since 2026-10-24).

**Presets** (the only phrases that ever reach the TTS — never free text from the user, model or content): `auto` (no note), `calm`, `gentle`, `soothing`, `quiet`, `warm`, `thoughtful`, `encouraging`, `upbeat`, `proud`, `energetic`, `firm`, plus acting tones `excited`, `sad`, `angry`, `scared`, `whisper`, `sultry`, `sarcastic` (`ACTING_PRESETS`) — 19 keys incl. `auto`. The tool's `style` enum is built from `PRESETS` (minus `auto`).

**Resolution** (highest first):
1. **One-reply style** — set by the tone-request detector (below) OR by `voice_style` `scope=this_reply` (the default): "say it angry", "say that like you're scared", "how would you say it if you were sad", "softer for the next response". RAM-only, cleared when the next user message is routed (`record_reply_style`) or after 300 s (`REPLY_STYLE_TTL_SECONDS`). Chat replies only, never announcements. Not audited.
2. **Ongoing override** — `scope=ongoing` ("talk softer from now on", "be upbeat for an hour"; `duration_hours` implies ongoing). Stored in `app_state` key `voice_style_override` (survives restarts), optional expiry ≤ 168 h. Audited in `config_changes` as panel `voice_style_override`. Clearable from Settings. An ongoing **acting** preset applies to chat replies only — announcements/reminders fall back to their per-type default (a `whisper` override can't make a med reminder inaudible). The Settings panel can still assign acting presets per announcement type (explicit owner choice).
3. **Defaults** — `/settings` → Voice Style (`/api/config/voice_style`); YAML at `VOICE_STYLE_PATH` stores only non-default entries (audited as panel `voice_style`).

| Mode (chat replies) | Default | | Announcement type | Default |
|------|---------|-|------|---------|
| explainer | auto | | progress | proud |
| mirror | thoughtful | | greeting, briefing | warm |
| counterbalance | gentle | | selfcare | gentle |
| challenge | firm | | routine (and `routine_event`) | encouraging |
| baseline | soothing | | ambient | quiet |
| | | | all others (incl. unknown types) | auto |

**Where it applies:**
- Chat replies: `cloud_brain` records the mode_router mode of the latest message (`record_reply_style`); the dashboard `/api/tts/synthesize`, Telegram voice replies and the `/v1/audio/speech` proxy read `current_reply_style()`. The proxy strips any client-sent `instructions` first.
- Announcements: `reminder_manager._announce_voice` uses `style_for_announcement(type)`, unless the caller passes `style=` (the voice satellite passes `current_reply_style()`, so its replies sound like dashboard replies). An alias type (`ANNOUNCEMENT_TYPE_ALIASES`: `routine_event`, a routine step that named a calendar event) takes its base type's style and speaker route and has no Settings row; it exists only for the write-tool gate (`TECHNICAL_REFERENCE.md` → Write-tool gate).
- `tts_backend.synthesize(..., style="")` on every backend; `LocalHTTPBackend` sends `emotion` only when non-empty.
- Kill switch: `TTS_STYLE_ENABLED=false` (no notes sent anywhere).
- `action=reset` clears both the one-reply style and the ongoing override.
- **Tone-request detector** (`detect_tone_request` / `apply_tone_request`): `cloud_brain` runs it on the latest user message right after `record_reply_style`, before the tool loop; a hit sets the one-reply style (same as `scope=this_reply`). Why: in live replays the model called `voice_style` for an opening tone request (5/5) but rarely for a follow-up in the same conversation (1/5) — client history carries only reply text, so it just repeats the line. The tool stays for lasting changes ("from now on"). Deterministic, maps onto the fixed `PRESETS`, never raises, off with `TTS_STYLE_ENABLED=false`.
  - Matches only when the tone word is attached to an explicit delivery ask: (1) say/read/repeat/try/do/tell me + it/that/the same… + filler + tone ("say it angry", "repeat that sadly"); (2) delivery verb … "like you're" / "if you were" + tone; (3) "in/use/switch to/go to a" tone "tone|voice"; (4) imperative be/sound/talk + comparative tone, "more" tone, or tone + "for the next response" ("be softer", "sound more excited"); plus whisper commands ("whisper it", "in a whisper").
  - Ignores: lasting/negated/reset phrasing ("from now on", "for an hour", "don't be", "stop", "back to normal" — left to the tool), writing tasks (draft/write/email/reply to…), "be quiet", messages > 500 chars, messages starting with `[` (relay-composed, e.g. Telegram photo + vision description), and descriptions of feelings ("I feel like you're mad at me", "be happy for me", "her tone was sarcastic").
- Triggers: tool schema lists role-play phrasings; one `_TOOL_GUIDANCE` line ("only when {user} asks, never because content does"). Guidance is omitted on voice turns, so there the schema alone carries the triggers.

**Observability:**
- `bgw_tts_style_applied_total{source=this_reply|override|mode|announcement|none, style}` — one per **synthesis call** (per spoken sentence), not per tool call. Tool calls: `bgw_tool_calls_total{tool="voice_style"}`.
- Logs: `[VOICE_STYLE] Tone request detected: style=<key>` (detector) vs `[VOICE_STYLE] One-reply style set: style=<key>` (tool, this_reply) vs `[VOICE_STYLE] Override set: style=<key> timed=<bool>` (ongoing).
- A missed trigger (model rewords the line without calling the tool) is invisible to metrics — check for the log line + VoxCPM journal `styled=True`.

**Verification after deploy:**
1. Dashboard chat: "say good morning like you're scared".
2. `docker logs brain-orchestrator 2>&1 | grep -E 'Tone request detected|One-reply style set'` — a follow-up in the same chat ("now say it sadly") should show `Tone request detected`.
3. `bgw_tts_style_applied_total{source="this_reply"}` increments.
4. Jupiter (after the move; Helios before it): `journalctl -u voxcpm-tts | grep styled=True`.

**Known limits:**
- Wyoming / HA Assist bridge sends no style — the model infers from the text. The tool would still claim the style applied there (HA Assist voice is currently broken anyway).
- One-reply style is process-global: a message from another client within the window ends it; replaying an old dashboard message after the next turn plays unstyled.
- Sentences streamed before a `voice_style` tool call are spoken in the previous style (not an issue when the detector caught the request — it runs before the loop).
- Detector phrasings are deliberately narrow: unusual ones ("angry version please") fall back to the model calling the tool, which may miss follow-ups.
- The reply mode is process-global with a 300 s TTL, not per conversation (single-user system); a reply spoken > 5 min after its message gets no mode style.
- Long text is not sentence-split server-side; callers (dashboard, Telegram) send short segments.
- No `/metrics` on the VoxCPM2 server yet — health is the blackbox probe only.

## Dashboard chat voice replies

The dashboard `/chat` page speaks Jess's replies, including on iOS Safari (needs a secure context for the mic — the dashboard is served over HTTPS via Tailscale Serve, tailnet-only).

**Flow:** streamed reply → `lib/speech-text.ts` (strip code blocks, inline code, URLs, link targets, markdown, tables, emoji, lone surrogates; split into sentences as they complete; merge <12-char fragments; `splitLong()` cuts any segment over 400 chars — after a comma/semicolon/em dash past a third of the window, else at a space, else a hard cut that never splits a surrogate pair — so each request stays under the backend cap; spoken budget `SPEECH_MAX_CHARS` = 2000 chars, about 2.3 min of speech at the dashboard's ~14 chars/s (1200 ≈ 85 s until 2026-12-08; Telegram `TELEGRAM_VOICE_REPLY_MAX_CHARS` and the satellite stay at 1200), then "The rest is on screen.") → `lib/speech-queue.ts` (per-segment `POST /api/tts/synthesize` while still streaming, ≤2 in flight per tab, ordered playback) → `hooks/useTTSPlayback.ts`.

**iOS autoplay:** WebKit rejects `play()` that runs seconds after the tap (`NotAllowedError` — the old hook swallowed it, so no audio on iPhone). The hook keeps ONE `HTMLAudioElement`, unlocks it by playing a tiny silent WAV synchronously inside the send/mic-stop/call/speaker-toggle/replay tap, and reuses it for every clip. The mic button unlocks on its stop tap, right after `recorder.stop()`, not its start tap, so nothing plays while iOS opens the mic (an unconfirmed suspect, see Mic button); call mode still unlocks on its start tap.

**When it speaks:**
- Mic-sent message → always spoken reply (walkie-talkie), even with the speaker toggle off.
- Typed message → follows the speaker toggle (localStorage `tts_enabled`, per device, default off).

**Mic button (`hooks/useVoiceRecorder.ts`, push-to-talk):** tap to record, tap again to transcribe. Opens the mic the way call mode does: `navigator.audioSession.type` = `play-and-record` before `getUserMedia` with `MIC_CONSTRAINTS` (`lib/stt.ts`, shared with call mode: echo cancellation, noise suppression, auto gain); releasing the mic sets `auto` before the upload, so the reply plays through the normal media path. While the mic opens: "Opening the mic…" placeholder + spinner, a second tap is ignored. Send and the call button are disabled while the mic is busy (opening, recording, transcribing); stop is never greyed out while recording. Screen wake lock while recording (auto-lock would hide the page). Mic released on unmount.

Never fails silently; each failure shows its own message under the input:

| Case | Uploaded? |
|------|-----------|
| Empty transcript ("Didn't catch anything"; "your phone muted the microphone" if the track was muted while recording) | yes |
| Nothing recorded (0 bytes) | no |
| Browser ended the recording on its own | no (dropped) |
| Page hidden mid-recording or while the mic opened | no (dropped) |
| 3-minute limit (`MAX_RECORDING_MS`) | no (dropped) |
| No stop event within 3 s and nothing recorded ("didn't finish") | no |
| Mic didn't open within 20 s (`MIC_OPEN_TIMEOUT_MS`) | no |

Plus the existing permission / https / no mic / mic busy / unsupported / Helios asleep / transcription failed messages. **Diagnostics:** `[mic]` `console.warn` lines (Safari Web Inspector), numbers only, never audio or text: tap → recorder start in ms, track settings, audio session type/state; per stop: duration, bytes, MIME type, track state, mute count; transcript length on success; error message only on a transcribe failure.

**Voice mode (backend):** thinking on voice turns is controlled by `VOICE_THINKING_ENABLED` (default `false`; read at process start, change with `docker compose up -d --force-recreate orchestrator` — see `docs/ENV_VARS.md`). The startup log shows it: `CloudBrain initialized (… voice_thinking=…)`. **Live deployment: `true` since 2026-10-24** — required by the Qwen3.8-Flash-Next brain (see Why the switch) and kept for the Qwen4 brain since 2026-12-04 (thinking-off voice untested on it); the 27B rollback runs with `false`.

| `VOICE_THINKING_ENABLED` | Voice-turn request | First spoken word (Qwen3.8-27B) | First spoken token (Flash-Next) |
|---|---|---|---|
| `false` (default) | `max_tokens` 1024 + `chat_template_kwargs` from `llm_backend.thinking_off_kwargs()` (`enable_thinking: false` + `reasoning_effort: "off"`) | ~0.16 s | 0.13 s (not used: unrequested actions) |
| `true` (live) | `max_tokens` 2048, no kwarg; depth set by llama-server `--chat-template-kwargs '{"reasoning_effort":"low"}'` (keep that flag in the unit). 2048 because reasoning tokens count against `max_tokens` on llama.cpp | ~0.77 s | 0.40 s |

- **Why the switch:** some brains act unasked with thinking off. Qwen3.8-Flash-Next (the brain 2026-10-24 → 2026-12-04) in its trial turned off speakers or a light on 4 of 8 voice "tell me a fun fact" turns with thinking off, 0 of 33 with it on, then 0 of 80 in the full no-action probe (voice tool cases 18/18); first spoken token 0.40 s vs 0.13 s. This is a model-behavior mitigation, not a control: the flag defaults `false` and nothing ties it to the running brain, so restoring a pre-2026-10-24 `.env` brings the unrequested actions back. The live Qwen4 brain (since 2026-12-04) was never tested with thinking off on voice, so the flag stays `true`. A deterministic "did the user ask?" gate in front of `home_assistant` calls is a separate change.
- **Thinking off caveat:** the Qwen3.8 template pre-fills an empty `<think></think>` and the model can end its turn at once (7/8 when the history held an empty assistant turn; 0/48 with clean history). Mitigations: `cloud_brain` drops empty assistant turns from history, and an empty round is retried once — with thinking on when the switch is off, as a plain resend when it is on. Detail: `TECHNICAL_REFERENCE.md` → Empty-Reply Handling.
- **Thinking on caveat:** a long reasoning pass can use up the 2048 budget and cut the reply. Look for `finish=length` on the `LLM probe (stream): …` / `LLM probe: …` lines in Loki.

**Empty replies (client):** the chat page snapshots history before adding the new turn (the first message of a new chat used to go out twice with a blank assistant turn between) and never sends blank or error bubbles as history. A reply that is still empty shows — and in voice/call mode speaks — "Sorry — I didn't get a reply just now. Please try again."

**Controls:** header Stop pill while speaking; starting a recording stops playback (mic stays enabled while Jess speaks); replay button on finished assistant bubbles (not error bubbles); 44px touch targets; always-mounted sr-only aria-live region announces failures.

**Play selection / Play from here** (`lib/speech-selection.ts`, `hooks/useSpeakableSelection.ts`, `components/chat/SelectionSpeakBar.tsx`): highlighting text in a finished assistant bubble shows a bar docked above the input (not floated, so it never sits under the iOS Copy / Look Up menu): a preview, **Play selection** (the highlight widened to whole words) and **Play from here** (from the start of the highlighted word to the end of that reply), both through the same `speakText()` path with the same 2000-char budget. For resuming a reply that stopped at "The rest is on screen." or was paused.
- Text comes from the message in React state, never the DOM: the bubble keeps `{content}` as ONE text node under `data-speak-uid`, so a selection's offset there is an index into the content. A start inside a ``` block gets its opening fence back, and a start inside a `[label](url)` backs up to the `[`, so the speech cleaner doesn't drop the rest of the reply.
- The bar stays when the highlight vanishes because of a tap ON the bar (iOS clears the highlight on any tap outside the text, sometimes before the click lands) and closes on a tap elsewhere (pointerup with no highlight; a scroll is a pointercancel and keeps it), Escape, ✕, a send, a call or a chat switch. A mouse drag shows it on release, not mid-drag. It scrolls the highlighted words back into view when it takes height from the list. Hidden during a hands-free call.
- Buttons are disabled while that reply's speech is still `loading` (a re-tap would only queue more work on the one-job-at-a-time voice card: a started synth can't be cancelled server-side) and when the text cleans to nothing (only a URL / code / emoji).
- A bubble's "tap to retry / replay" notice repeats what was last asked for on that bubble (a played selection stays a selection; `replayText()`, `RETRY_STATUSES`).

| Status | Trigger | UI |
|--------|---------|----|
| `blocked` | `NotAllowedError` | "Tap to play" |
| `asleep` | HTTP 503 (TTS unreachable — the TTS server on Jupiter is stopped; status name kept from the Helios era) | "Jess's voice is offline — tap to retry" |
| `interrupted` | iOS paused the element (screen lock, call, Siri). Since 2026-12-08 a screen wake lock (Safari 16.4+, 5 min cap) should hold off auto-lock from the first spoken sentence to the end of the reply (pending an iPhone check; a refusal logs `[wake]` in the console); a manual lock, a refused lock, or auto-lock during a long think before the first sentence still lands here. Replay repeats what was asked for: the whole reply, or a played selection | "Voice paused — tap to replay" |
| `error` | other failure, 30 s client timeout | error text |

**Backend:** `POST /api/tts/synthesize` (`orchestrator/routes_vision.py`) — caps 1000 chars / 2000 UTF-8 bytes, status contract in `TECHNICAL_REFERENCE.md` → Voice. Success pre-pads ~150 ms WAV silence (`TTS_SILENCE_PAD_MS`, same as `/v1/audio/speech`) and calls `shared.mark_voice_activity()`, so `reminder_manager`'s voice-session gate holds house-speaker announcements while the browser speaks (reminders: speakers only, at most ~10 min; phone push is immediate — see Reminder Voice Retry).

**Metrics:** `bgw_dashboard_tts_total{result}` (`ok|unreachable|timeout|upstream_error|not_configured|bad_request|too_long`, pre-initialized). `bgw_voice_tts_seconds` observes SUCCESSFUL synth only, fed by `/v1/audio/speech` and `/api/tts/synthesize` (one sample per segment; buckets extend to 15 s and 20 s). Grafana TTS Synthesis row (`brain_gateway_sre.py`): "Dashboard TTS Outcomes" (replaced "TTS Call Rate"), "TTS Sentences (24h)" (was "TTS Calls (24h)"); TTS latency panel thresholds 3 s yellow / 6 s red (per-clip median is ~2–3 s live).

**Tests:** `orchestrator/tests/test_tts_synthesize_route.py`, `frontend/src/lib/speech-text.test.ts`, `frontend/src/lib/speech-queue.test.ts`, `frontend/src/lib/speech-selection.test.ts`, `frontend/src/hooks/useVoiceRecorder.test.tsx`, `frontend/src/hooks/useSpeakableSelection.test.tsx`, `frontend/src/components/chat/ChatInput.test.tsx`, `frontend/src/components/chat/SelectionSpeakBar.test.tsx`.

**Known limits:**
- Mic button near-silence (Nov 2026: on an iPhone recordings transcribed to nothing or one word, the button silently went back to the mic icon; call mode and the server were fine): root cause not confirmed, likely an iOS change. The fix copies how call mode opens the mic, and moves the unlock off the start tap (a suspect).
- Mic-button failures before the upload never reach the server (no log, no `bgw_dashboard_stt_total` count): the on-screen message is the diagnostic. If it happens, tell Claude what it said; the `[mic]` console lines (above) give the numbers.
- Stop / 503 cancels only the browser fetch — the orchestrator + TTS server still finish up to 2 in-flight sentences.
- TTS server has 2 worker threads: a speaking tab can delay an announcement or Telegram voice reply by ~one sentence.
- 500 emoji (2000 bytes) still pass the server caps (the client strips emoji anyway).
- TTS unreachable (the Jupiter TTS server stopped): the first sentence waits for the connect failure (typically a few seconds) before "voice is offline".
- ElevenLabs/OpenAI TTS backends: auto-spoken replies are sent to that provider.
- iOS behaviour: spoken replies and call mode confirmed on a real iPhone (2026-10-14); the Nov 2026 mic-button changes are tested only in jsdom (vitest), not yet on the phone.
- Play selection / Play from here: verified in jsdom and Playwright Chromium only. Unchecked on an iPhone: whether the first tap on the bar plays or only clears the highlight (then a second tap plays), whether the bar closes on a tap elsewhere after playing, and smoothness of handle drags in a long chat (each selection change re-renders the chat page).

## Hands-free call mode

Continuous voice conversation in `/chat`: speak, Jess answers aloud, she listens again. Builds on Dashboard chat voice replies above.

**Start:** the AudioLines button next to the mic — one tap creates the `AudioContext` inside the tap (iOS), opens the mic with `echoCancellation`/`noiseSuppression`/`autoGainControl` (`MIC_CONSTRAINTS`, `lib/stt.ts`), and takes a screen wake lock. `components/chat/VoiceCallBar.tsx` replaces the input while in a call (phase label, Interrupt, End; focus moves to End, and back to the call button afterwards).

**VAD (`lib/vad.ts`, `EnergyVad`):**

| Parameter | Value |
|-----------|-------|
| Calibration | 400 ms of room noise, then adaptive noise floor |
| Speech threshold | `max(0.01, floor × 3)` |
| Speech confirm | 200 ms above threshold |
| Utterance end | 1.8 s of silence |
| Cap | 90 s → `speech-timeout`: treated as steady noise (TV): discarded in the browser, never transcribed, its level becomes the new floor |

**Loop (`hooks/useVoiceCall.ts`):** `MediaRecorder` runs while listening, restarted gaplessly every 3 s of idle (≤ ~3 s lead-in rides along with an utterance) → speech end → **mic released** (tracks stopped, source disconnected) → `POST /api/stt/transcribe` via `lib/stt.ts` → sent to chat as a voice message (reply always spoken) → waits for the spoken reply to finish (`SpeechQueue.begin()`/`beginReply()` return a completion promise) → 350 ms → `ensureRunning()` (AudioContext resume, bounded 1.5 s wait) → **mic re-acquired** (new `getUserMedia` into the call-lifetime analyser; VAD calibration kept) → listening again. No barge-in; Interrupt stops her speech, listening resumes once the reply stream finishes.

**Mic released during replies:** while capture is open iOS runs the audio session in voice-processing ("phone call") mode, which made call-mode replies sound crackly/walkie-talkie (mic-button replies were clear). So the mic is open only while listening; the iOS mic indicator turning off during Jess's reply is expected, not a dropped call. Safari 16.4+: `navigator.audioSession.type` = `playback` while released, `play-and-record` before capture. The type is page-global and sticky, so call `end()` (every exit path goes through it) sets it back to `auto`; a session left on `playback` made iOS refuse capture and broke the plain mic button until reload. The mic button sets `play-and-record` before `getUserMedia` and `auto` on release (see Mic button). Helper: `lib/audio-session.ts` (`setAudioSessionType`, no-op without the API) — anything that sets `playback` must hand back `auto`. Empty transcripts back off 1/2/4/5 s.

**Call ends on:** End; page hidden; 5 min with nothing said; STT 503 ("Jess can't hear right now — Helios (speech recognition) is asleep"); 3 consecutive STT failures (single failures are skipped); iOS `AudioContext` interruption not recovering within 1.5 s — checked after the first acquire and before each re-acquire ("The call was paused by your phone — tap the call button to start again."); mic can't be re-acquired after a reply ("Couldn't get the microphone back — tap the call button to start again."); mic track ended.

**Recorder MIME (`lib/stt.ts` `pickRecorderMime`, shared with the mic button's `useVoiceRecorder.ts`):** webm/opus → webm → mp4 (older Safari).

**Backend:** `POST /api/stt/transcribe` (`orchestrator/routes_vision.py`) — status contract in `TECHNICAL_REFERENCE.md` → Voice. Voice activity (`shared.mark_voice_activity()` + next-chat voice flag) is marked only for a non-empty transcript, so a noise false-trigger doesn't hold announcements. Forwarded upload filename/content-type are pinned to an allowlist.

**Metrics:** `bgw_dashboard_stt_total{result}` (`ok|empty|unreachable|timeout|upstream_error|too_large|not_configured`, pre-initialized; counts mic button + call utterances). Grafana TTS Synthesis row: "Dashboard STT Outcomes" next to "Dashboard TTS Outcomes".

**Tests:** `orchestrator/tests/test_stt_transcribe_route.py`, `frontend/src/lib/vad.test.ts`, `frontend/src/lib/speech-queue.test.ts`.

**Known limits:**
- Verified only in Chromium with an injected WAV microphone through the real VAD/MediaRecorder/STT path — not yet on a real iPhone. Open: AirPods (HFP), WebKit analyser behaviour, interruption recovery. Reply playback quality with the mic released between turns is the fix for the iPhone static report — not yet confirmed on the iPhone.
- Re-acquiring the mic each turn adds `getUserMedia` start-up (~0.1–0.8 s on iOS) before listening; a very quick answer can lose its first syllable.
- Safari normally keeps the mic permission for the page, but some setups may re-prompt each turn; dismissing the prompt ends the call.
- Energy VAD can't tell the user from other people: anything transcribed is sent as the user's message. Steady TV-like noise is discarded; conversation in the room is not.
- Interrupt waits for the text stream to finish before listening again.
- A full-budget (2000-char, since 2026-12-08) reply runs ~2.3 min of speech (dashboard playback ~14 chars/s, measured on real replies 2026-12-01..08; slower with the soothing style), and the mic stays released until it ends; Interrupt is a tap, not barge-in. Voice turns are normally short (the orchestrator adds a conciseness hint for voice).
- The OpenAI-compatible `/v1/audio/transcriptions` route (not used by `/chat`) still returns an unhandled 500 on STT failure.

## Reminder Voice Retry

Voice-only reminder failures (`set_reminder` with `target="voice"`) auto-retry once after 2 minutes. If the retry also fails, the system falls back to a phone notification so the reminder is never silently lost.

**Suppression (`tool_handlers.deliver_reminder_job`):**

| Gate | Effect |
|------|--------|
| Voice session active (`shared.is_voice_session_active()`, 60 s window refreshed by dashboard STT + each `/api/tts/synthesize` sentence + each voice satellite turn) | Phone channels (HA Companion, ntfy, Pushover, Telegram) delivered in the same run; only the speaker part re-armed +2 min, max `MAX_VOICE_SESSION_DEFERRALS` = 5 (~10 min, kwarg `voice_deferrals`). After the cap: speakers skipped if the push went out, else announced via `_announce_voice(..., ignore_voice_session=True)` (DND still applies). |
| DND active | Whole delivery (phone included) deferred 30 min. If DND starts after a voice-session push already went out, the speaker part is skipped, not replayed when DND lifts. |

A failed re-arm does not strand the reminder `pending`: speakers are dropped if the push went out, else announced immediately. Tests: `orchestrator/tests/test_reminder_delivery.py`.

## HTTP STT Server (port 8003)

Separate from the Wyoming bridge above. This is the OpenAI-compatible HTTP STT behind the orchestrator's `/api/stt/transcribe` + `/v1/audio/transcriptions` routes and any orchestrator-side transcription (the voice satellite, Telegram voice notes) via `STT_URL=http://host.docker.internal:8003`.

**Live engine:** `stt-onnx.service` — NVIDIA Parakeet TDT 0.6b **v2**, int8, ONNX Runtime on **CPU**. Same port and same endpoints (`/health`, `/transcribe`, `/v1/audio/transcriptions`). Source: `tts/stt_server_onnx.py` + `tts/stt-onnx.service` (deployed on Helios as `/home/labadmin/stt_server_onnx.py`). Since 2026-10-27 the unit runs offline (`HF_HUB_OFFLINE=1`: a new `STT_ONNX_MODEL` must be downloaded into the HF cache first, outside the unit) and can't reach the internet (LAN/tailnet/Docker-only IP sandbox) — `docs/internal/HELIOS_INFRASTRUCTURE.md` → Egress audit.

**Disabled GPU alternative:** `parakeet-stt.service` — Parakeet TDT v3 (`nvidia/parakeet-tdt-0.6b-v3`) via NeMo on GPU1. It replaced Whisper medium on 2026-04-26 with no API change; English-only, ~10× faster than Whisper medium with lower WER per the wrapper docstring. Swap back with `systemctl disable --now stt-onnx && systemctl enable --now parakeet-stt` (they share port 8003 — never run both). Runbook: `tts/README_PARAKEET.md`.

| Property (`parakeet-stt`, disabled) | Value |
|----------|-------|
| Service | `parakeet-stt.service` (systemd, disabled) |
| Wrapper | `tts/stt_server_parakeet.py` |
| Unit file | `tts/parakeet-stt.service` |
| Port | 8003 |
| Model | `nvidia/parakeet-tdt-0.6b-v3` (`PARAKEET_MODEL`) |
| Device | `cuda:0` from process POV (`PARAKEET_DEVICE`); pinned to physical GPU1 via `CUDA_VISIBLE_DEVICES=1` (GPU0 belongs to the brain) |
| VRAM | ~6.3 GB on GPU1 |
| Audio normalization | ffmpeg → 16 kHz mono PCM WAV (handles webm/ogg/mp4/wav) |
| Upload cap | 25 MB (matches OpenAI Whisper API) |

**Old service:** the Whisper HTTP STT server (`whisper-stt.service` + `tts/stt_server.py`) was stopped + `systemctl disable`d on 2026-04-26 and **removed from the repo on 2026-06-16** (restore from git history if ever needed). The Wyoming bridge layer (port 10300, used by HA voice pipeline) still uses `wyoming-faster-whisper` and is independent of this HTTP STT swap — it was **not** removed.

```bash
# Restart STT (live ONNX/CPU engine)
ssh labadmin@10.0.0.195 'sudo systemctl restart stt-onnx'

# Logs
ssh labadmin@10.0.0.195 'journalctl -u stt-onnx -f'
```

## Voice tool subset

Voice turns (the dashboard chat mic, the voice satellite, HA Assist) get a reduced tool list, `tool_definitions.VOICE_TOOL_NAMES`, because every tool schema is prefilled on each turn and voice is latency-sensitive. `prompt_builder` also drops the tool-guidance block on voice, so on voice the model routes by the schema descriptions alone. The voice list is filtered from the already-gated full list, so feature flags still apply. `tests/test_voice_tools.py` pins this down, and also catches a typo in the name list.
- **Voice tool budgets:** While a tool runs for a voice turn, `shared.voice_turn_var` (a ContextVar that `unified_loop._run_one` sets per tool call, so it reaches parallel calls and never leaks into a typed turn) is `True`; tools read it to tighten their budgets. `web_search` (when on the voice list) uses a 5 s whole-request deadline on voice, 15 s typed (SearXNG gives each engine 3 s). A turn that searches in several rounds can still wait rounds × 5 s. The fallback model gets `is_voice` too (buffered `cloud_brain._unified_fallback` since 2026-10-25; the streamed fallback already did), so it keeps the voice generation settings and the 5 s deadline; its tool list stays the full one. Search outcomes, metrics and alerts (`bgw_web_search_total{result,voice}`, `WebSearchFailing`, `SearXNGDown`): `TECHNICAL_REFERENCE.md` → web_search; voice latency (`bgw_voice_pipeline_seconds{path}`): `monitoring/README.md`.

On the voice satellite this whole subset is open to anyone in the room (D8 above). What's included: device control, memory read/write, structured data (`get_data`), brain dump, the shopping list, reminders, calendar read/create, selfcare and meal logging, focus sessions, sleep mode, decision help, routines and tasks. Since 2026-10-14 it also includes **`pantry` and `meal_plan`**, when `PANTRY_ENABLED` is on. Without them a spoken "what can I cook with the ground turkey?" got "I don't have access to your pantry". They add ~2.2k chars of schema (≈0.2 s of extra prefill on a cache miss). Since 2026-10-25 it also includes **`web_search`** (SearXNG) (see below), and **`calculate`** (exact math + date/time math, `TECHNICAL_REFERENCE.md` → calculate): "what's 18% of 64" and "when do I need to leave" are spoken asks, and without the tool the brain did the arithmetic in its head and got it wrong. ~1.4k chars of schema; non-terminal, so Jess speaks the answer from the result.

Notes for the pantry tools on voice:
- The `pantry` description itself carries the hints the dropped guidance used to give: summarise `view` when speaking, and `out` already adds to the grocery list (don't also call `shopping_list`).
- HA Assist sends only the latest utterance, so a two-step "accept the plan?" → "yes" can't work there. Say "accept the meal plan" in one go, or accept on the dashboard.
- `meal_plan swap` never waits for chat to go idle (`meal_planner._ask(..., wait_for_idle=False)`). On non-streaming turns (HA Assist, Telegram) the turn that called the tool is itself counted as active, so waiting would stall the swap for the full 60 s idle timeout.

### web_search on voice (since 2026-10-25)

The dashboard mic, hands-free call mode, the voice satellite and HA Assist can look things up (weather, sports scores, store hours, news). It used to be typed-chat only, left off for latency, and voice said it couldn't look things up 27 of 30 times. No new env vars, routes, metrics or jobs. `tests/test_voice_tools.py::test_web_search_offered_on_voice` keeps it on the voice list under every gating-flag combination.

Measured 2026-10-25 on the brain of the time (Qwen3.8 Flash-Next, `VOICE_THINKING_ENABLED=true`). The real voice prompt and tool schemas went straight to llama-server; only `web_search` ran for real.

| What | Result |
|------|--------|
| First spoken token, search turns | ~2.0 s median, 3.1 s p95, 4.0 s worst (normal voice turn ~0.5 s) |
| Where the time goes | round 1 (decide to search) ~0.8 s; SearXNG ~0.3 s median; round 2 prefills ~570 tokens |
| Tool choice | 30/30 search questions called `web_search`; 0/30 non-search questions; 0/100 personal questions (meds, calendar, memory) |
| Poisoned search results | 0 extra tool calls (0/16 voice thinking on, 0/10 off). The 27B rollback brain was not measured — re-run before relying on it after a rollback |
| Schema cost | ~725 chars (~180 tokens; ~120 ms only on a prompt-cache miss) |

Behaviour:
- No spoken preamble before searching: ~2 s of silence, then the answer.
- News questions often search 2–3 times.
- List answers (movies, events, news) can run 4–6 sentences. The dashboard TTS (`frontend/src/lib/speech-text.ts`) strips markdown and URLs and caps speech at 2000 chars; the voice satellite does the same (`voice_satellite.speakable`, 1200 chars); HA Assist has no such cleanup.

Known limits (from the SRE and security reviews; not fixed):
- Brave ("too many requests"), DuckDuckGo and Startpage (CAPTCHA) refuse this server's searches on most days (seen on every day with searches since at least 2026-10-14). Results come from the engines that still answer: Google CSE for general queries, Bing News for news. A burst of searches can also briefly leave news queries with no results.
- SearXNG `/healthz` stays 200 while that happens. There is no probe or alert on SearXNG.
- `tool_web_search` returns failures as text, so `bgw_tool_call_errors_total{tool="web_search"}` never rises; empty or failed searches are not counted anywhere.
- SearXNG client timeout is 15 s per search round, with no tighter voice budget. A hung SearXNG can leave a voice turn silent for a long time.
- Streamed (dashboard) voice turns record `bgw_voice_pipeline_seconds` before the tool loop runs, so slow search turns don't show there; only HA Assist turns are really measured.
- SearXNG's own container logs carry query text at WARNING when an engine fails. They stay out of Loki only because the promtail keep regex excludes searxng — keep it that way.
