# Messages on the Light Phone

The **Comms** app on the Light Phone (jess-light `comms/`, its own tool next to Jess) shows recent conversations from iMessage (and later Signal and WhatsApp) and answers them by typing. Jess's Home shows how many are unread. Jupiter collects them into one local store; the phone reads it through the Light bridge (`/light/v1/messages/*`, docs/LIGHT_PHONE.md).

Default off: `MESSAGES_ENABLED=false`, `IMESSAGE_ENABLED=false`.

| Source | How Jupiter reaches it | Status |
|---|---|---|
| iMessage | BlueBubbles Server on an always-on Mac (LAN), polled every 30 s | Built (slice 1) |
| Signal | `signal-cli-rest-api` on Jupiter, linked to the iPhone at home | Planned |
| WhatsApp | whatsmeow REST bridge on Jupiter, linked to the iPhone at home | Planned |

Triage by the local brain and digests are planned (slice 3). Until then, the phone shows an unread count (`messages_unread` in `/status` and `/sync`) and, from Jess 1.5.2, a count-only notification ("2 new messages", never who) that buzzes when the count rises (**Waking the phone**, below).

## What is stored, and for how long

- **One SQLite file of its own:** `MESSAGES_DB_PATH` (default `/app/data/messages/messages.db`, host `data/app/messages/`). Directory 0700, files 0600.
- **Encrypted at rest:** contact names, chat ids, senders and message text are encrypted with a key of their own (`messages.key` in the same directory, made on first start, written atomically). Ids, times, direction, flags and counts stay plain so lists and counts work.
  - What that protects: a stray copy of `messages.db` without the key, a `grep` over the data volume, and leftovers in freed pages (deleting the key makes them all unreadable at once).
  - What it doesn't: anyone who can read `data/app/messages/` (root or uid 1000 on Jupiter, the orchestrator itself) can decrypt. The key doesn't rotate.
- **Opaque ids:** a thread's id is a keyed hash (HMAC, key derived from `messages.key`) of its chat id. A plain hash of `iMessage;-;+1…` could be reversed by trying every phone number; this one can't without the key. So no phone number can be recovered from a URL, a metric or a log line.
- **Outside text:** names and messages come from other people. Control and bidi-override characters are stripped on the way in, so a name can't disguise itself as another.
- **Short-lived:** message text older than `MESSAGES_KEEP_DAYS` (default 14) is deleted at every start and nightly at 03:30, and the WAL file is truncated after it; a thread with no message for 90 days goes too. This runs whenever a store is on disk, even with messages or the Light bridge switched off. `MessagesPruneStale` fires if it stops happening.
- **Never backed up:** `scripts/backup_state.py` skips `data/app/messages/` (the store must sit in a directory named `messages`; config refuses any other path). The store is a cache: the full history stays on the iPhone and the Mac.
- **Losing the key:** a new key is made and the old rows are wiped (their ids and ciphertext belong to the old key); the next poll backfills. To start over, remove `data/app/messages/` as a whole and restart. Never delete the key alone.
- **Not quite only a cache:** the store also holds your mutes and the record of conversations you removed from the Light (no content, gone after `MESSAGES_KEEP_DAYS` + 1 day). A new key or a removed store forgets both (a removed conversation can come back with the last 48 h of the backfill) (Jess's Home count jumps) and gives every conversation a new id, so replies still waiting on the phone come back there as "Not sent: that conversation is gone" (tap to edit and send again). A thread pruned after 90 days idle loses its mute too.
- **On the phone (Comms):** replies waiting for signal, notes about replies Jupiter refused (with your text, kept 14 days) and a map of sent replies' ids, in the app's private storage, wiped with its pairing. Conversations and other people's text stay in memory while the screen is open. A reply that waited 24 h isn't sent on its own: it becomes a note to send by hand.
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
   - **Server password:** a long random one, ≥ 24 characters of letters, digits, `.`, `_`, `~` and `-` only (`python3 -c "import secrets; print(secrets.token_urlsafe(24))"` fits). It goes to Jupiter as `BLUEBUBBLES_PASSWORD`. Those characters need no URL encoding, so the log scrub recognises the password exactly as it is sent.
   - **Proxy service:** none / LAN only. **Not** Cloudflare or ngrok: those put the server on the internet.
   - **Private API:** off. **Google / Firebase:** skip (that's for BlueBubbles' own phone apps).
   - **Start on login:** on.
4. **macOS so it keeps running:**
   - log in automatically after a restart (Users & Groups);
   - never sleep (Energy: prevent automatic sleeping; start up automatically after a power failure);
   - a fixed address: a DHCP reservation on the router, or better, its **tailnet address** (100.x) if the Mac is on Tailscale: BlueBubbles is plain http, so on the LAN its password and every message cross the network in clear text, while the tailnet encrypts them. Check that the orchestrator container reaches it first (`docker exec brain-orchestrator python -c "import urllib.request as u; u.urlopen('http://<100.x>:1234/api/v1/ping', timeout=5)"` should fail with `HTTP Error 401`: reached, no password sent; a timeout means the container can't reach it).
5. **Check from Jupiter**, once the password is in `.env` (step 1 below); this reads it from there, so it never lands in your shell history or `ps`:
   ```
   curl -s -G --data-urlencode "guid@<(grep '^BLUEBUBBLES_PASSWORD=' .env | cut -d= -f2- | tr -d '\n')" http://<mac IP>:1234/api/v1/ping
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
   - `BLUEBUBBLES_URL` must be `http(s)://<IP>:<port>` with an IP in 10/8, 172.16/12, 192.168/16, the tailnet's 100.64/10 or IPv6 ULA: never a hostname, no user or path. BlueBubbles takes its password as a URL parameter, so this keeps it from going anywhere else.
   - The password must be ≥ 16 characters of `A-Z a-z 0-9 . _ ~ -` and not equal any other secret.
   - Otherwise iMessage stays off with one `[CONFIG]` ERROR line naming the reason, and `MessagesConfigInvalid` fires.
2. `docker compose up -d --force-recreate orchestrator` (the orchestrator reads `.env` once at start).
3. Check:
   ```
   curl -s -H @<(printf 'Authorization: Bearer %s\n' "$(grep '^API_TOKEN=' .env | cut -d= -f2-)") localhost:8888/api/messages/status
   ```
   - `sources.imessage.up` should be `true` within a minute;
   - `counts.imessage` shows threads and messages (the first poll reads the newest messages of the last `IMESSAGE_BACKFILL_HOURS`, default 48, at most 500, and marks them read).
4. Send yourself an iMessage from another device: it reaches the store within ~30 s, `unread` goes up, the poll logs `[MESSAGES] imessage: 1 new (1 incoming, 1 unread), …`, and `bgw_light_push_total{reason="messages"}` goes up by 1 (`no_devices` while LightOS gives the app no push endpoint, `ok` once it does).
5. From the phone side (cellular): `GET https://<jupiter>:10000/light/v1/messages/threads` with LIGHT_TOKEN and the device header answers the thread list. The Comms app shows the same list (Comms 1.0.0).
6. **The Comms app**, once a deploy that knows the app name `comms` (`light_push.TOOLS`) is live: `docker exec brain-orchestrator python3 -c "from orchestrator import light_push; print('comms' in light_push.TOOLS)"` prints `True`.
   - Sideload Comms, run `python3 scripts/light_pair.py …` once and scan its code with Comms (docs/LIGHT_PHONE.md → Setup). A pairing window never approves Comms (like Budget): the script prints the waiting device and the `light_pair.py --approve <id>` to run; check the id matches the app. `light_pair.py --list` then shows `tool=comms`. Paired against an older deploy, the app only says "Jupiter didn't understand that." and Jupiter logs `[LIGHT] Device <id8> refused: bad_tool`: deploy, then run `light_pair.py` again.
   - Send a first reply to a conversation you control: `docker logs brain-orchestrator --since 5m 2>&1 | grep '\[MESSAGES\] Reply'` shows `via imessage: sent`, and `sum by (result) (bgw_messages_sent_total)` shows `sent`, then `confirmed` within ~30 s. `send_failed` = BlueBubbles needs Automation → Messages on the Mac.

## How it works

- **Poll** (`jobs_messages.poll_messages`, every `MESSAGES_POLL_SECONDS`): BlueBubbles always sorts its answers by date, while only chat.db's row id grows with arrival. So Jupiter asks for complete row-id windows (`ROWID > a AND ROWID <= a + 100`) and moves its cursor to the highest row id stored. A message that arrives late with an old date (a Mac catching up on a backlog) is never skipped, and a gap of deleted messages is stepped over.
  - Each window is stored and the cursor saved before the next one. A run starts no new window after its soft deadline (60 % of its budget; the hard limit is 80 % of the interval), so a slow Mac or a backlog catches up over several polls without losing what was done.
  - Jupiter refuses an answer with rows outside the window it asked for (`bad_response`): a BlueBubbles that ignored the filter would otherwise pour old history into the store.
  - History that arrives late (a Mac still syncing iCloud): messages older than `MESSAGES_KEEP_DAYS` aren't stored at all, and ones dated before both the backfill window and the last time a poll stored something are stored as read (never at the cost of an older message still unread). So Home doesn't show hundreds of old "new" messages, while a backlog after the Mac was down overnight still shows as new.
  - Photos and other attachments show as `[attachment]`; nothing is downloaded.
- **Waking the phone** (`jobs_messages._wake_for_messages`): a poll that stores a message raising the unread count (from someone else, in a thread you haven't muted, dated after what you've read: `unread` in the poll's INFO line) asks for one push wake of the Jess app (`light_push.fire_wake("messages", jess_only=True)`, an empty POST: docs/LIGHT_PHONE.md → Push). Never for a muted thread, your own messages, the phone's reply echoes, late history stored read or a backfill. At most one wake per 2 min (`MESSAGE_WAKE_MIN_SECONDS`), then one trailing wake for what came in meanwhile, so a busy group chat doesn't buzz the phone every 30 s. None while Jess is muted (Do Not Disturb: sleep mode or a timed mute).
  - **Today it reaches nothing:** LightOS gives sideloaded apps no push endpoint, so every wake counts `bgw_light_push_total{reason="messages",result="no_devices"}` and the count arrives at Jess's 15-minute check-in. It needs no change on Jupiter the day an endpoint appears, but `LIGHT_PUSH_ALLOWED_HOSTS` must name Light's push host (docs/LIGHT_PHONE.md → Push).
  - **On the phone** (Jess 1.5.2, jess-light `Notice.kt`): Jess's one notification is Jupiter's banner plus "N new messages". Every post buzzes (LightOS gives a tool no silent post), so it is posted only for news: a new banner, or a count above what the last post covered. A lower count (you read some in Comms) never buzzes: without a card the notification just clears; with one it stays as posted, so a reminder never disappears because you read a message. While Jess is muted (`dnd: true` in `/sync`, sent to the Jess app only) a rise is taken as seen: no buzz then, and none for it afterwards; Home still shows the count. The first check-in after installing 1.5.2 takes the waiting count as seen.
- **Why polling, not BlueBubbles webhooks:** its webhooks carry no signature, so an inbound endpoint would take anyone on the network at their word. Polling needs no port on Jupiter.
- **Names:** from the Mac's Contacts (BlueBubbles' contact lookup), cached for a day. A number not in Contacts shows as the number; a contact added later renames the thread within a day.
- **Replies** (`POST /light/v1/messages/threads/{id}/reply`): only to a thread that already exists. The phone's `client_msg_id` makes a retry safe: a `client_msg_id` Jupiter already has is answered from that reply as it stands, and nothing is sent. So the phone's outbox can replay a queued reply as often as it likes.
  - The reply shows `sending`, then `sent` or `failed`. "Send again" on a failed reply sends `resend: true` with the same `client_msg_id`: only then does Jupiter send it again, with the text it stored the first time. The phone reads each of its replies' `client_msg_id` back from the thread, so it can resend under the right id.
  - `failed` only when it certainly didn't go out (the Mac unreachable, refused, a send error). If the answer was lost (no answer in 45 s, a dropped connection, a server error while Messages was sending), the reply stays `sending`: it may have gone out, and the next poll confirms it when its copy appears. After 15 min without a copy it shows `failed`, and only "send again" sends it. Known limit: a "send again" whose own answer was lost is replayed by the outbox with `resend: true`; if that send also ended unclear and no copy came back within 15 min, the replay sends it once more (fix: a per-tap id from the phone).
  - At most 2 replies in flight and 10 a minute per phone.
- **Read:** opening a thread marks it read in Jess's store only. Marking an iMessage chat read on the Mac needs BlueBubbles' Private API. A message you send from the Mac or the iPhone also counts as reading that thread. A reply from the Light reads up to the newest message the phone could have shown, so a message from the other side still on its way in stays unread.
- **Only you hide a chat:** the thread list is every thread by recent activity, with its unread count, muted ones included. Muting and (later) triage only decide what notifies and what goes into a digest; they never hide a chat. Only "Remove from Light" (below) takes one off the list.
- **Mute** (`POST /light/v1/messages/threads/{id}/mute`): the exclusion list, set from the phone. A muted thread stays in the list and readable, flagged, but isn't counted in Home's unread total (and later is never triaged, digested or bannered).
- **Remove from Light** (`POST /light/v1/messages/threads/{id}/remove`, Comms 1.1.0; owner's choice 2026-12-12: whole conversations only, and they come back when that person writes again): Jupiter deletes its copy of the conversation and its messages (overwritten on disk, then the WAL is truncated; if the database is busy at that moment a WARNING `[MESSAGES] WAL not truncated after a removal` says so and the nightly prune does it). The iPhone and the Mac keep everything: BlueBubbles is never asked to delete anything.
  - **What comes back:** a newer message from that person re-creates the conversation with only that message, unread, and muted if it was muted. A message they sent before you removed it but that reached Jupiter after (the poll runs every 30 s) counts as newer, as long as it is dated after the newest one Jupiter had: the phone never showed it. What you removed stays out: a small record per removal (the opaque id, two times and the mute, no names or text, kept `MESSAGES_KEEP_DAYS` + 1 day) drops copies of messages dated up to the newest one Jupiter had (a re-backfill after the Mac is replaced, history arriving late), and your own messages dated up to 2 min after the removal (the copy of a reply you sent just before; a message you send from the iPhone in those 2 min stays off the Light too). A message you send later from the iPhone or the Mac brings it back too, read. INFO `[MESSAGES] imessage: <n> removed conversations came back` says when.
  - **Replies removed with it are never sent again:** their `client_msg_id`s (the phone's random ids, no text) are kept as long as the record. The phone drops its waiting replies for that conversation; if one still comes later (an older app), Jupiter answers 404 `not_found` and sends nothing, even once the conversation is back.
  - **A reply still on its way:** while a reply made in the last minute is still `sending`, Jupiter answers 409 `reply_sending` and deletes nothing, so you see whether it went first. One past that minute (its outcome unclear for up to 15 min) doesn't hold the removal up.
  - **On the phone:** two taps (the first says what the second does). Comms then drops that conversation's replies still waiting for signal and its refusal notes, and goes back to the list. A second remove of a conversation already gone answers 404 `not_found`.

API shapes: `TECHNICAL_REFERENCE.md` → Light Phone API → Messages.

## What breaks, and how you notice

| What | Effect | Signal |
|---|---|---|
| The Mac sleeps, shuts down or loses the network | No new iMessages; replies fail | `MessagesSourceDown` after 30 min (quiet Pushover); `[MESSAGES] imessage not reachable (unreachable)` once in the logs; `/api/messages/status` |
| Messages signs out (Apple asks to re-verify the Apple ID) | BlueBubbles answers, but nothing new arrives and sends fail | `MessagesSendFailing` once a reply fails and none goes out in 6 h; replies show `failed`. Check Messages on the Mac |
| A macOS update resets Full Disk Access / Automation | Polls fail or sends fail | `MessagesSourceDown` (polls, often `http_5xx`), `MessagesSendFailing` (sends). Re-grant the permissions |
| BlueBubbles loses the Contacts permission | Threads show numbers instead of names | One WARNING `[MESSAGES] iMessage contact lookup failed`; `bgw_messages_contact_lookups_total{result="error"}` |
| The BlueBubbles password changed | Every poll answers 401 | `MessagesSourceDown`, reason `bad_password`: update `BLUEBUBBLES_PASSWORD` and recreate |
| A setting refused, the store won't open, or the Light bridge is off | Messages off | `MessagesConfigInvalid`; `[CONFIG]` / `[MESSAGES]` ERROR names it |
| The Mac's IP changed | Polls fail (`unreachable`) | `MessagesSourceDown`; give the Mac a DHCP reservation or use its tailnet address |
| The Mac or its Messages database is replaced | Its row ids start again below Jupiter's cursor | Detected within ~25 min (a message dated 15+ min after the cursor last moved, below it, never seen before; a Send Later or fast-clock message dated ahead doesn't count): one ERROR `cursor … is past the Mac's newest row`, then a fresh 48 h backfill in which what arrived since the swap stays unread (`bgw_messages_skipped_total{reason="cursor_reset"}`) |
| SMS (green bubbles) | Reach the Mac only while the iPhone is on and forwards texts to it | — |
| The phone didn't buzz for a new message | Today expected until the check-in (no push endpoint); otherwise see the runbook | monitoring/README.md → Messages on the Light Phone → "The phone didn't buzz" |

## Known limits

- **SMS to the number now in the Light Phone** reach the Light Phone natively, not this store. iMessages to that number reach the Mac only while the number is still registered with iMessage.
- **Read state doesn't sync back** to the Mac or the iPhone (no Private API).
- **No attachments, no new conversations** from the phone: replies go only to existing threads.
- **A group's name is whatever its members set**, so Comms marks groups ("Book club (group)") everywhere you'd reply: one named like a contact can't pass for that contact.
- **Only the Comms app's pairing reads and replies** (403 `tool_not_allowed` for any other; the unread count stays open). A Comms pairing from a stolen phone still can, until you remove it (above).
- **No voice replies yet.** The phone's voice path always runs a Jess chat turn (the brain would see the reply), and there is no transcribe-only route.
- **New-message notifications arrive at Jess's 15-minute check-in**, not within seconds: Jupiter asks for a wake on every new unread message, but LightOS gives sideloaded apps no push endpoint yet. They count only ("2 new messages"): never who, never the text. A message that arrives while Jess is muted never buzzes, even after.
- **A run that stores messages and then fails** (a timeout or a BlueBubbles error in a later window) wakes nobody for them; they wait for the check-in.
- **Contact names** depend on BlueBubbles' contact lookup reading the Mac's Contacts. Without that permission, threads show numbers and addresses.
- **Plain http on the LAN** unless `BLUEBUBBLES_URL` is the Mac's tailnet address: BlueBubbles has one password for its whole API (read and send), and it crosses the network every 30 s.
- **A lost phone** with its LIGHT_TOKEN can read 14 days of messages (2FA codes forwarded to the Mac included) and send as you until it's removed: `scripts/light_pair.py --remove <id8>` first (docs/LIGHT_PHONE.md → Rotating the token / losing the phone).
- **Removing is the Light's copy only**, by design: nothing is deleted on the iPhone or the Mac. For about 15 days after a removal the store keeps its record: the conversation's opaque id, two times and the mute (and the removed replies' random phone ids). With the key, someone who tries every phone number could tell that a conversation with that number was removed, and when (less than the store itself shows them); `rm -r data/app/messages/` is the full wipe. A message from the other side delivered to the Mac late, dated before the newest one Jupiter had when you removed the conversation, stays off the Light (the iPhone has it). After a new store key (the key file lost, or `data/app/messages/` removed) the 48 h backfill can bring a removed conversation back with its last 48 h: the removal records went with the old key. A removal is a whole conversation; single messages can't be removed.
- **Edits and unsends** made after a message was stored aren't picked up (the store keeps what arrived first).
- **Messages with no chat** in BlueBubbles' answer (orphans in chat.db) are stepped over. If Messages ever wrote a message's chat link after the message itself and a poll fell in between, that message would be passed for good; Messages is believed to write both at once.
- **AppleScript escaping** of a reply's text is BlueBubbles' own; Jupiter only removes control characters. Only an approved phone can send.

## Turning it off

Set `MESSAGES_ENABLED=false` and recreate the orchestrator. The store stays on disk and keeps being pruned (a startup WARNING says so) until you remove it: `docker compose stop orchestrator`, `rm -r data/app/messages/`, `docker compose up -d orchestrator`. Removing the directory is also how to wipe everything Jess holds of your conversations (mutes included; see "Not quite only a cache" above).
