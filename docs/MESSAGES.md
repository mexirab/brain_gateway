# Messages on the Light Phone

The Light Phone's Messages screen shows recent conversations from iMessage (and later Signal and WhatsApp) and answers them, by typing or by voice. Jupiter collects them into one local store; the phone reads it through the Light bridge (`/light/v1/messages/*`, docs/LIGHT_PHONE.md).

Default off: `MESSAGES_ENABLED=false`, `IMESSAGE_ENABLED=false`.

| Source | How Jupiter reaches it | Status |
|---|---|---|
| iMessage | BlueBubbles Server on an always-on Mac (LAN), polled every 30 s | Built (slice 1) |
| Signal | `signal-cli-rest-api` on Jupiter, linked to the iPhone at home | Planned |
| WhatsApp | whatsmeow REST bridge on Jupiter, linked to the iPhone at home | Planned |

Triage by the local brain, digests and message banners are planned (slice 3). Until then, the phone shows an unread count (`messages_unread` in `/status` and `/sync`) and no banner for messages.

## What is stored, and for how long

- **One SQLite file of its own:** `MESSAGES_DB_PATH` (default `/app/data/messages/messages.db`, host `data/app/messages/`). Directory 0700, files 0600.
- **Encrypted at rest:** contact names, chat ids, senders and message text are encrypted with a key of their own (`messages.key` in the same directory, made on first start). Ids, times, flags and counts stay plain so lists and counts work.
- **Opaque ids:** a thread's id is a hash of its chat id, so no phone number appears in a URL, a metric or a log line.
- **Short-lived:** message text older than `MESSAGES_KEEP_DAYS` (default 14) is deleted nightly at 03:30; a thread with no message for 90 days goes too.
- **Never backed up:** `scripts/backup_state.py` skips `data/app/messages/`. The store is a cache: the full history stays on the iPhone and the Mac. Losing it, or its key, loses only that cache: delete the directory and restart, and the first poll backfills again.
- **Not stored at all:** attachments (shown as `[attachment]`), tapbacks, group events (renamed, added, left).
- **Never in logs:** logs carry thread / message id prefixes, counts and error codes. Never names, addresses or text.
- **No model sees messages** in this slice, and no LLM tool can send one: only an explicit reply from an approved phone sends.

## iMessage: set up the Mac

BlueBubbles Server runs on a Mac that stays on, signed in to your Apple ID in Messages. It uses AppleScript to send, so **leave its Private API off**: no SIP changes.

1. **Messages:** sign in to your Apple ID in Messages and check that it sends and receives.
2. **BlueBubbles Server:** install the signed release from its GitHub releases page. On first start it asks for permissions; grant both:
   - **Full Disk Access** (it reads the Messages database);
   - **Automation → Messages** and **Accessibility** (AppleScript sends).
3. **BlueBubbles settings:**
   - **Server password:** a long random one, ≥ 24 characters (`python3 -c "import secrets; print(secrets.token_urlsafe(24))"`). It goes to Jupiter as `BLUEBUBBLES_PASSWORD`.
   - **Proxy service:** none / LAN only. **Not** Cloudflare or ngrok: those put the server on the internet.
   - **Private API:** off. **Google / Firebase:** skip (that's for BlueBubbles' own phone apps).
   - **Start on login:** on.
4. **macOS so it keeps running:**
   - log in automatically after a restart (Users & Groups);
   - never sleep (Energy: prevent automatic sleeping; start up automatically after a power failure);
   - a fixed address: a DHCP reservation on the router.
5. **Check from Jupiter** (the password stays in your shell, never in a file you share):
   ```
   curl -s "http://<mac IP>:1234/api/v1/ping?guid=$BLUEBUBBLES_PASSWORD"
   ```
   It should answer `{"status":200,"message":"Ping received!","data":"pong"}`.

## Turn it on (Jupiter)

1. In `.env`:
   ```
   MESSAGES_ENABLED=true
   IMESSAGE_ENABLED=true
   BLUEBUBBLES_URL=http://<mac IP>:1234
   BLUEBUBBLES_PASSWORD=<the server password>
   ```
   - `BLUEBUBBLES_URL` must be `http(s)://<private IP>:<port>`: an IP address on the LAN or the tailnet, never a hostname, no user or path. BlueBubbles takes its password as a URL parameter, so this keeps it from going anywhere else.
   - The password must be ≥ 16 characters and not equal any other secret.
   - Otherwise iMessage stays off with one `[CONFIG]` ERROR line naming the reason.
2. `docker compose up -d --force-recreate orchestrator` (the orchestrator reads `.env` once at start).
3. Check:
   ```
   curl -s -H "Authorization: Bearer $API_TOKEN" localhost:8888/api/messages/status
   ```
   - `sources.imessage.up` should be `true` within a minute;
   - `counts.imessage` shows threads and messages (the first poll reads the last `IMESSAGE_BACKFILL_HOURS`, default 48, and marks them read).
4. Send yourself an iMessage from another device: it reaches the store within ~30 s, and `unread` goes up.
5. From the phone side (cellular): `GET https://<jupiter>:10000/light/v1/messages/threads` with LIGHT_TOKEN and the device header answers the thread list. The phone app shows it once its Messages screen ships (jess-light 1.3).

## How it works

- **Poll** (`jobs_messages.poll_messages`, every `MESSAGES_POLL_SECONDS`): asks BlueBubbles for messages after the last row id seen (chat.db's row id only grows), 100 a page. One run is cut off at the poll interval, so a hung Mac can't pile runs up.
- **Why polling, not BlueBubbles webhooks:** its webhooks carry no signature, so an inbound endpoint would take anyone on the network at their word. Polling needs no port on Jupiter.
- **Names:** from the Mac's Contacts (BlueBubbles' contact lookup), cached for a day. A number not in Contacts shows as the number; a contact added later renames the thread within a day.
- **Replies** (`POST /light/v1/messages/threads/{id}/reply`): only to a thread that already exists. The phone's `client_msg_id` makes a retry safe: Jupiter never sends the same reply twice.
  - The reply shows `sending`, then `sent` or `failed` ("tap to retry" sends it again).
  - If BlueBubbles doesn't answer in 45 s, the reply stays `sending`: it may have gone out, and the next poll confirms it when its copy appears. After 15 min without a copy it shows `failed`.
- **Read:** opening a thread marks it read in Jess's store only. Marking an iMessage chat read on the Mac needs BlueBubbles' Private API. A message you send from the Mac or the iPhone also counts as reading that thread.
- **Every chat stays browsable:** the thread list is every thread by recent activity, with its unread count, muted ones included. Muting and (later) triage only decide what notifies and what goes into a digest; they never hide a chat.
- **Mute** (`POST /light/v1/messages/threads/{id}/mute`): the exclusion list, set from the phone. A muted thread stays in the list and readable, flagged, but isn't counted in Home's unread total (and later is never triaged, digested or bannered).

API shapes: `TECHNICAL_REFERENCE.md` → Light Phone API → Messages.

## What breaks, and how you notice

| What | Effect | Signal |
|---|---|---|
| The Mac sleeps, shuts down or loses the network | No new iMessages; replies fail | `MessagesSourceDown` after 30 min (quiet Pushover); `[MESSAGES] imessage not reachable (unreachable)` once in the logs; `/api/messages/status` |
| Messages signs out (Apple asks to re-verify the Apple ID) | BlueBubbles answers, but nothing new arrives and sends fail | Replies show `failed`; check Messages on the Mac |
| A macOS update resets Full Disk Access / Automation | Polls fail or sends fail | `MessagesSourceDown` (polls), `failed` replies (sends). Re-grant the permissions |
| The BlueBubbles password changed | Every poll answers 401 | `MessagesSourceDown`, code `bad_password`: update `BLUEBUBBLES_PASSWORD` and recreate |
| SMS (green bubbles) | Reach the Mac only while the iPhone is on and forwards texts to it | — |

## Known limits

- **SMS to the number now in the Light Phone** reach the Light Phone natively, not this store. iMessages to that number reach the Mac only while the number is still registered with iMessage.
- **Read state doesn't sync back** to the Mac or the iPhone (no Private API).
- **No attachments, no new conversations** from the phone: replies go only to existing threads.
- **No banners for messages yet**: the phone polls every 15 minutes (no push) and shows the unread count. Message banners come with triage (slice 3).
- **Contact names** depend on BlueBubbles' contact lookup reading the Mac's Contacts. Without that permission, threads show numbers and addresses.
- **Over 1000 new messages between two polls** (30 s): the rest arrive on the next poll, but a message whose row id is lower than one already read can be skipped. Not expected in practice.
