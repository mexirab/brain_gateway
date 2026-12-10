# Google Integrations

## Google Calendar

Google Calendar via OAuth2 — one of the sources merged by `orchestrator/calendar_sources.py` (with self-hosted CalDAV and the work-calendar push; see `docs/CALENDAR.md`). Read while `CALENDAR_GOOGLE_ENABLED=true`; written by `create_calendar_event` only when CalDAV is off. `GoogleCalendarClient.list_window` pages through results. With `CALENDAR_GOOGLE_ENABLED=false` the Google Calendar client is never built, so startup doesn't touch the Google token.

**Status:** Fully deployed and configured on Jupiter. OAuth2 token generated and mounted.

**Setup (one-time on dev machine):**
1. Google Cloud Console -> create project -> enable Calendar API + Gmail API -> create OAuth2 Desktop credentials
2. Add your Google account as a test user (OAuth consent screen -> Test users)
3. Download `credentials.json` -> `credentials/google_credentials.json`
4. Run consent flow:
   ```bash
   python3 -m venv /tmp/google-auth-venv
   /tmp/google-auth-venv/bin/pip install google-auth google-auth-oauthlib
   /tmp/google-auth-venv/bin/python orchestrator/google_setup.py \
     --credentials credentials/google_credentials.json \
     --token-output credentials/google_token.json
   ```
5. Copy credentials to Helios:
   ```bash
   scp credentials/google_credentials.json labadmin@10.0.0.195:/opt/gateway_mvp/credentials/
   scp credentials/google_token.json labadmin@10.0.0.195:/opt/gateway_mvp/credentials/
   ```
6. Restart orchestrator: `docker compose restart orchestrator`

**Proactive features (APScheduler):**
- Calendar polling: every 5 min, announces events from all merged sources starting within 2 hours via TTS (travel-time awareness for physical locations; not for work Exchange events). Announced state is keyed on `alert_key(ev)` (title + start), so an event in two sources is announced once
- Tiered countdown alerts: configurable tier thresholds (default: 60/30/15/5 min before event). Selects the closest un-announced tier (smallest-to-largest), and auto-marks larger tiers as notified on catch-up so you never hear a stale "in about an hour" when an event is 28 min away. Custom tier values get generic message templates automatically.
- Morning briefing: 7:00 AM on bedroom pair, announces today's events + pending reminders via TTS
  - **Routine gate:** if a guided routine is active (not paused, < 3h old) or a routine trigger fires within 120s (checked after a 1s yield, to catch the same-slot 07:00 case), the spoken briefing is skipped and its text is posted as a dashboard inbox card (`morning_briefing`) and mirrored to Telegram (if on) instead; the parked item stays parked. With the default 07:00 morning routine this means the briefing reaches the user only via the inbox/Telegram daily — see `jess-features/F-006-routine-scaffolding.md` → Routine vs morning briefing.
  - Metric: `bgw_morning_briefing_outcome_total{outcome=spoken|skipped_routine|suppressed|failed}` (pre-seeded at 0)
- Evening briefing (default 21:30): during an active routine the speech is skipped and the digest goes to the inbox card + Telegram; under DND it parks silently, no card. Full rules (parked item, meds check, heartbeats) and the sleep wind-down ladder: `jess-features/F-006-routine-scaffolding.md` → Evening shutdown ritual / Sleep wind-down ladder
  - Metric: `bgw_evening_briefing_outcome_total{outcome=spoken|skipped_routine|skipped_dnd|suppressed|failed|error}` (pre-seeded at 0; `error` = job crashed; no Grafana panel or alert for either briefing counter)

**Config (env vars):**
- `CALENDAR_POLL_INTERVAL` — minutes between polls (default: 5, defensive parsing with fallback)
- `CALENDAR_TIERED_ALERTS` — enable tiered countdown alerts (default: true)
- `CALENDAR_ALERT_TIERS` — comma-separated tier thresholds in minutes (default: 60,30,15,5, defensive parsing with fallback)
- `MORNING_BRIEFING_TIME` — HH:MM 24h format (default: 07:00)
- `MORNING_BRIEFING_ENABLED` — true/false (default: true)
- `MORNING_BRIEFING_SPEAKER` — HA media_player entity (default: media_player.bedroom_pair)

**Key files:** `orchestrator/google_calendar.py`, `orchestrator/google_auth.py`, `orchestrator/google_setup.py`

**OAuth token (Calendar and Gmail, `google_auth.py`):** building a client only reads `google_token.json` from disk. An expired token is refreshed at the first Google call, in a worker thread the event loop waits on for at most 15 s (`REFRESH_TIMEOUT_SECONDS`), one refresh at a time per client. Never call `creds.refresh()` on the event loop: on 2026-12-04 a blocking refresh at startup froze the orchestrator for 14 s while DNS stalled. A refresh that times out or is refused raises `GoogleTokenError` (fixed text, exception type only), so a dead token shows up as a failure ("couldn't reach your Google calendar", `Gmail error: [google] token refresh …`), never as "not configured" or an empty day. The file is rewritten (atomically, 0600) only if Google hands back a new refresh token; the weekly host cron `scripts/refresh_google_token.py` keeps the refresh token in use. Logs: INFO `[GOOGLE_AUTH] Token refreshed successfully in <s>`, WARNING `[GOOGLE_AUTH] Token refresh failed after <s>: <Type>` / `Token refresh timed out after 15s`. After re-running `google_setup.py`, restart the orchestrator: running clients keep the credentials they loaded.

## Gmail

Read-only Gmail access via OAuth2 (`gmail.readonly`: nothing can send, delete, label or mark mail read). Tools: `check_email`, `search_email`, `read_email`.

**Setup (after Calendar is already configured):**
1. Google Cloud Console -> enable **Gmail API** (same project as Calendar)
2. Delete existing `credentials/google_token.json`
3. Re-run consent flow (step 4 above) — will now request Calendar + Gmail permissions
4. Copy new token to Jupiter (step 5 above)
5. Restart orchestrator: `docker compose up -d --build orchestrator`

**Tools:**
- `check_email` — check inbox for recent/unread emails. Optional query, unread_only filter
- `search_email` — search with Gmail query syntax (`from:`, `subject:`, `has:attachment`, `newer_than:`, etc.)
- `read_email` — open one email from those results by its `[id: …]` and read the full text, 6000 characters per call (the model pages with `offset`). Read-only: it stays unread

Both list tools show subject, sender, date and Gmail's preview, never the body (they fetch `format=metadata`): at most 15 emails per call and ~6500 characters of entries, the rest summarized as "N more not shown". Emails Gmail listed but couldn't load are named ("N more couldn't be loaded"), and if none loaded the tool reports an error, never an empty inbox. Schemas and limits: `TECHNICAL_REFERENCE.md` → Tool Schemas → check_email / search_email / read_email.

**Body text (`google_gmail._extract_body`):** walks the MIME tree, skips attachments, takes text/plain unless it is a short stub and the HTML says more, else the HTML converted to visible text (no CSS/scripts, one line per block), else any other inline text/* part. Decoded with the part's charset (`us-ascii` is read as utf-8, which it often really is; a sender-chosen charset that is slow or not a text codec falls back to utf-8). Kept up to 50,000 characters; a longer email is flagged (`EmailMessage.body_truncated`) and `read_email` tells Jess the rest is only in Gmail. The email-to-calendar job (`EMAIL_TO_CALENDAR_ENABLED`, dormant by default) uses the same extraction, first 1500 characters.

**Hostile mail:** every subject, sender and body is written by whoever sent it, and the parsing runs on the orchestrator's event loop. So raw parts are cut at ~2 MB before decoding and decoded text at 500 KB before the HTML parser, and every pass is linear: a crafted email costs well under a second (regression tests in `orchestrator/tests/test_google_gmail.py`). `read_email` frames the body between `BEGIN EMAIL <random tag>` / `END EMAIL <tag>` and boundary-escapes it; metadata is one line, 200 characters max.

**Known limits:**
- Text hidden with CSS (`display:none`) is still extracted, so Jess can read lines the user never sees.
- Only `home_assistant` calls are gated in code after an email is read (`ha_intent`). Other state-changing tools (`update_memory`, `set_reminder`, `brain_dump`, `create_calendar_event`, `shopping_list`) rely on the prompt's EXTERNAL CONTENT rule, a soft control: a crafted email can try to make Jess save a memory or set a reminder. Full bodies give it more room than the old previews did.
- `<pre>` blocks in HTML-only mail lose their line breaks.

**Key files:** `orchestrator/google_gmail.py`, handlers in `orchestrator/tool_handlers.py` (`tool_check_email`, `tool_search_email`, `tool_read_email`)

**OAuth2 scopes (all three in google_auth.py):**
- `calendar.readonly` — read calendar events
- `calendar.events` — create/modify calendar events
- `gmail.readonly` — read email messages

## Phone Calendar Sync (work calendar push)

The iPhone Shortcut posts the **work (Exchange) calendar** to `/api/calendar/sync` as a full snapshot with `"source": "exchange"`. `calendar_sources` merges it (read-only) with CalDAV and Google for every caller — `check_calendar`, briefings, wind-down, ambient, `poll_calendar`, the dashboard. Shortcut build steps, merge/dedup rules, staleness (`PHONE_CALENDAR_MAX_AGE_HOURS`, 26 h) and failure reporting: `docs/CALENDAR.md`. Request/response shapes and limits: `TECHNICAL_REFERENCE.md` → Calendar & Email.

**Legacy push retired:** the old all-calendars Shortcut (no `source` key) is still accepted but stored as `phone` and ignored — no events, no "couldn't reach" caveat, no stale alert.

**Persistence:** the last snapshot is saved to `/app/data/phone_calendar.json` and loaded at startup.

**iOS date format handling:** iPhone Shortcuts sends dates like `"Mar 4, 2026 at 10:00 AM"` with narrow no-break space (`\u202f`). `calendar_sources.parse_phone_datetime()` normalizes Unicode spaces and handles multiple date formats.

**Known quirk:** iOS Shortcuts serialization adds trailing spaces to dict keys (`"calendar "` vs `"calendar"`). Code handles both.

## Travel-Time Calendar Alerts

Calendar polling checks events with physical locations against Google Maps Directions API for real-time traffic. Announces "leave in X minutes" alerts instead of just "event in X minutes".

**How it works:**
1. Event within 2 hours with a physical location (not virtual meetings; never for work Exchange events, whose locations come from external invites — applies to the poller and the evening briefing)
2. Maps API returns drive time with traffic from home address
3. `leave_by = event.start - travel_time - buffer`
4. Announces "You need to leave in X minutes for Event. It's a Y minute drive."
5. If leave_by already passed: "You should leave now for Event."

**Config (env vars):**
- `GOOGLE_MAPS_API_KEY` — Google Maps Directions API key
- `TRAVEL_TIME_BUFFER` — extra minutes buffer (default: 10)
- Home address hardcoded in `shared.py` as `HOME_ADDRESS`

**Virtual meeting detection:** `travel_time.is_virtual_location()` skips Maps for links (`http`, `www`) and meeting names (Zoom, Teams/Microsoft Teams, Google Meet, Webex, GoTo Meeting, Amazon Chime, BlueJeans, Whereby). Maps errors log only the exception type.

**Spoken location:** `travel_time.spoken_location()` gates every calendar TTS line (countdowns, 5-min prep hint, leave-now/soon). Virtual or >100-char locations are not read out; the drive line becomes "It's a N minute drive."

**Key files:** `orchestrator/travel_time.py`, `orchestrator/background_jobs.py`
