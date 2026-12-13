# Messages on the Light Phone

The **Comms** app on the Light Phone (jess-light `comms/`, its own tool next to Jess) shows recent conversations from iMessage, Signal and WhatsApp and answers them by typing. Jess's Home shows how many are unread. Jupiter collects them into one local store; the phone reads it through the Light bridge (`/light/v1/messages/*`, docs/LIGHT_PHONE.md).

Default off: `MESSAGES_ENABLED=false`, `IMESSAGE_ENABLED=false`, `SIGNAL_ENABLED=false`, `WHATSAPP_ENABLED=false` (and the `signal-api` / `whatsapp-api` containers only run with the compose profiles `signal` / `whatsapp`).

| Source | How Jupiter reaches it | Status |
|---|---|---|
| iMessage | BlueBubbles Server on an always-on Mac (LAN), polled every 30 s | Built (slice 1) |
| Signal | `signal-cli-rest-api` (container `signal-api`) on Jupiter, linked to the iPhone at home as a secondary device; one websocket kept open | Built |
| WhatsApp | GOWA (whatsmeow REST bridge, container `whatsapp-api`) on Jupiter, linked to the iPhone at home as a secondary device; it pushes events to a signed webhook | Built |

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
- **Not quite only a cache:** the store also holds your mutes and the record of conversations you removed from the Light (no content, gone after `MESSAGES_KEEP_DAYS` + 1 day), and for WhatsApp the end of a temporary ban (so a restart can't send replies during one), GOWA's last delivery count and the "delivered through" mark catch-up starts from (removing the store forgets these too: not during a ban). A new key or a removed store forgets mutes and removals (a removed conversation can come back with the last 48 h of the backfill) (Jess's Home count jumps) and gives every conversation a new id, so replies still waiting on the phone come back there as "Not sent: that conversation is gone" (tap to edit and send again). A thread pruned after 90 days idle loses its mute too.
- **On the phone (Comms):** replies waiting for signal, notes about replies Jupiter refused (with your text, kept 14 days) and a map of sent replies' ids, in the app's private storage, wiped with its pairing. Conversations and other people's text stay in memory while the screen is open. A reply that waited 24 h isn't sent on its own: it becomes a note to send by hand.
- **Disappearing messages (Signal):** Jupiter deletes its copy when Signal would (owner's choice 2026-12-12). Someone else's message starts its timer once you've read it (opened on the Light, answered, or read on the iPhone); yours start when sent, a reply from the Light included. They go within 30 s of the timer running out (`bgw_messages_expired_total`), and never outlive `MESSAGES_KEEP_DAYS` anyway. A message deleted for everyone by its sender goes at once; an edited one is replaced.
- **Signal's account** (its identity keys, which can send as you, and the contact list) lives in the `signal-api` container's own volume `signal-cli-data`, outside `data/`. Never backed up, on purpose: an old copy of Signal's session state breaks sessions, and losing it only means linking again (below). The orchestrator doesn't mount it.
- **WhatsApp's session** (identity keys that can send as you) lives in the `whatsapp-api` container's own volume `whatsapp-data`, outside `data/`, never backed up (an old copy of a WhatsApp session breaks it; losing it only means linking again). The orchestrator doesn't mount it.
- **GOWA's own chat history:** the bridge always keeps a plaintext copy of what it receives (its history sync included) and offers no switch or retention for it. Here it lives in RAM only (a 256 MB tmpfs in the container): never on disk, gone whenever `whatsapp-api` restarts. Jupiter reads it back only to fill a gap (**How it works** → WhatsApp catch-up).
- **Disappearing messages (WhatsApp):** as for Signal: each message carries its timer, Jupiter deletes its copy on time, someone else's starts once you've read it.
- **Not stored at all:** attachments (shown as `[attachment]`; Signal's are never even downloaded), tapbacks and reactions, group events (renamed, added, left), Signal stories, calls and typing.
- **Never in logs:** logs carry thread / message id prefixes, counts and error codes. Never names, addresses or text, nor WhatsApp JIDs (`redaction` scrubs them as a backstop; an accepted webhook delivery leaves no access-log line at all), nor the Signal account's number (it is in every Signal API path: `redaction` scrubs it as a backstop). `signal-api`'s own container log holds that number, and `whatsapp-api`'s holds JIDs and push names: both stay on Jupiter, promtail never ships them to Loki (only `brain-*` containers go there).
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

## iMessage: turn it on (Jupiter)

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

## Signal: set up Jupiter

Signal runs in its own container, `signal-api` (signal-cli-rest-api, pinned in `docker-compose.yml`), linked to the Signal account on the iPhone at home as a **secondary device**, like Signal Desktop. The iPhone stays the primary: keep it on Wi-Fi and signed in to Signal. Do these in order; each step says how to check it.

1. **Start the container.** On Jupiter, in `/home/labadmin/gateway_nerves`, add `signal` to `COMPOSE_PROFILES` in `.env` (comma-separated, e.g. `COMPOSE_PROFILES=advanced,light,signal`: check what is there first with `grep '^COMPOSE_PROFILES=' .env`), then:
   ```
   docker compose up -d signal-api
   docker inspect -f '{{.State.Health.Status}} read_only={{.HostConfig.ReadonlyRootfs}}' signal-api
   ```
   Within a minute it says `healthy read_only=true`. `restarting` or `unhealthy` instead: `docker logs --tail 20 signal-api` on Jupiter says why (once linked, that log holds your number: don't paste it anywhere public). It publishes no port: the API has no password, so only the orchestrator (on `signal-net`) reaches it. CI keeps it up to date from then on (a merge that changes `docker-compose.yml` runs `docker compose up -d signal-api`).
2. **Link it to the iPhone. The QR code is a secret** (whoever scans it first links Jupiter to *their* account): open it yourself, in your own terminal, and delete it after. On your Mac:
   ```
   mkdir -m 700 -p ~/signal-link && ssh labadmin@jupiter-amds "cd /home/labadmin/gateway_nerves && docker compose exec -T signal-api curl -sf 'http://127.0.0.1:8080/v1/qrcodelink?device_name=Jess%20on%20Jupiter'" > ~/signal-link/qr.png && open ~/signal-link/qr.png
   ```
   On the iPhone: Signal → Settings → Linked devices → **Link new device** (+), scan the code, confirm. If Signal offers to transfer your message history, choose not to (signal-cli can't take it). Each run makes a new code; one not scanned within a minute or two expires: run it again. Then:
   ```
   rm -r ~/signal-link
   ssh labadmin@jupiter-amds "cd /home/labadmin/gateway_nerves && docker compose restart signal-api && sleep 20 && docker compose exec -T signal-api curl -s http://127.0.0.1:8080/v1/accounts"
   ```
   The last line lists your number: Jupiter is linked. The iPhone's Linked devices shows "Jess on Jupiter".
3. **Switch Signal on in Jess.** In `.env` (messages are already on for iMessage):
   ```
   SIGNAL_ENABLED=true
   SIGNAL_NUMBER=+1XXXXXXXXXX
   ```
   - `SIGNAL_NUMBER` is the iPhone's Signal number in E.164 form (`+`, country code, number; no spaces). Leave `SIGNAL_API_URL` out: compose sets it to `signal-api`'s fixed address on `signal-net` (`10.213.252.2`, `SIGNAL_API_ADDRESS`). Jess calls it by that IP, never by name, so nothing else answering to "signal-api" on the network can stand in.
   - Then `docker compose up -d --force-recreate orchestrator`.
   - A refused setting turns Signal off with one `[CONFIG]` ERROR line naming the reason, and `MessagesConfigInvalid` fires.
4. **Check.** `curl -s -H @<(printf 'Authorization: Bearer %s\n' "$(grep '^API_TOKEN=' .env | cut -d= -f2-)") localhost:8888/api/messages/status`: `sources.signal.up` turns `true` within a minute. What arrived between linking and now is stored as read (`[MESSAGES] signal: first start, N recent messages stored as read`). Then one check, so Jess can later tell when Signal stops talking to this device (`check_failed`), from your Mac:
   ```
   ssh labadmin@jupiter-amds "cd /home/labadmin/gateway_nerves && docker compose exec -T signal-api curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/v1/devices/\$(grep '^SIGNAL_NUMBER=' .env | cut -d= -f2- | sed 's/+/%2B/')"
   ```
   `200` = the device list works for a linked device (Jess then also catches an outdated signal-cli). Anything else: tell Claude; Jess still catches an unlink, but not an outdated client, until that is solved.
5. **Test.** Have someone send you a Signal message (one you send yourself lands as your own "Note to Self", not as new):
   - within 30 s `[MESSAGES] signal: 1 new (1 incoming, 1 unread)` appears in `docker logs brain-orchestrator`;
   - Comms lists the conversation; from Comms 1.2.0, rows say "Signal · …" when the list mixes services;
   - reply from Comms: the reply shows on the iPhone in that chat, `[MESSAGES] Reply … via signal: sent` is logged, and `sum by (result) (bgw_messages_sent_total{source="signal"})` shows `sent`.

## WhatsApp: before you link (read this first)

**Linking an unofficial client can get your WhatsApp account banned.** WhatsApp's own help says linking an account to an unofficial app "may result in a temporary or permanent account ban". GOWA is built on whatsmeow, whose users saw a wave of warnings and bans in May 2025. Low-volume personal use is reported as low risk, not no risk. You decide; nothing happens to your account until you scan the QR code (step 3).

What Jupiter does to look like an ordinary WhatsApp Web device: it sends only replies you typed on the Light, never announces presence, marks nothing read, looks up no numbers (replies only to chats that already exist), downloads nothing, and the phone's limits hold (10 replies a minute). A temporary ban stops every reply until it ends (`MessagesSourceDown`, reason `banned`).

**The 14-day rule:** WhatsApp logs linked devices out when the primary phone (the iPhone at home) hasn't been online for about 14 days. Keep it on Wi-Fi and open WhatsApp on it now and then.

**Firewall first (recommended):** GOWA is third-party code that parses whatever anyone sends you, and holds keys that can send as you; without the firewall, `whatsapp-net` can reach your LAN and Jupiter's own services. Before step 1, on Jupiter: `jess-docker-input` in enforce mode (Jupiter's own services; done 2026-12-13: `monitoring/README.md` → Container → host firewall → Switch to enforce), and its `isolate` lines for `whatsapp-net` and `signal-net` live (everything private but their own network is rejected: the LAN and the tailnet; same section → Isolating the message bridges). Owner steps, CI deploys neither.

## WhatsApp: set up Jupiter

Link first, then switch it on in Jess (on and unlinked reads as down, `not_linked`). Each step says how to check it.

1. **Secrets and the container.** On Jupiter, in `/home/labadmin/gateway_nerves`, put two new secrets in `.env` (generate each with `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`):
   ```
   WHATSAPP_API_PASSWORD=<one>
   WHATSAPP_WEBHOOK_SECRET=<another>
   ```
   Add `whatsapp` to `COMPOSE_PROFILES` (check what's there first: `grep '^COMPOSE_PROFILES=' .env`), then:
   ```
   docker compose up -d --force-recreate orchestrator
   docker compose up -d whatsapp-api
   docker inspect -f '{{.State.Health.Status}} read_only={{.HostConfig.ReadonlyRootfs}}' whatsapp-api
   ```
   Within a minute: `healthy read_only=true`. The orchestrator joins `whatsapp-net` on its recreate (the deploy of this change already did it). `whatsapp-api` publishes no port; the orchestrator is the only other container that reaches it. Without the password GOWA refuses to start (`docker logs --tail 20 whatsapp-api`: "APP_BASIC_AUTH is empty"). CI keeps it up to date from then on.
2. **Make the QR code. It is a secret**: whoever scans it first links Jupiter to *their* account. On your Mac (the helper runs inside the orchestrator, so the password never reaches a command line; it creates the device slot `jess` first if GOWA has none):
   ```
   mkdir -m 700 -p ~/wa-link && ssh labadmin@jupiter-amds "docker exec -i brain-orchestrator python3 - < /home/labadmin/gateway_nerves/scripts/whatsapp_link_qr.py" > ~/wa-link/qr.png && open ~/wa-link/qr.png
   ```
3. **Link.** On the iPhone: WhatsApp → Settings → Linked devices → **Link a device**, scan the code (it expires in about a minute: run step 2 again for a new one). Then `rm -r ~/wa-link`. The iPhone's list shows the new device (GOWA's name for it).
4. **Switch WhatsApp on in Jess.** In `.env`: `WHATSAPP_ENABLED=true` (messages are already on), then `docker compose up -d --force-recreate orchestrator`. A refused setting turns WhatsApp off with one `[CONFIG]` ERROR naming the reason (`MessagesConfigInvalid`).
5. **Check.** `curl -s -H @<(printf 'Authorization: Bearer %s\n' "$(grep '^API_TOKEN=' .env | cut -d= -f2-)") localhost:8888/api/messages/status`: `sources.whatsapp.up` turns `true` within a minute and `sources.whatsapp.device` says `linked: true, connected: true`. History from before linking never comes in.
6. **Test.** Have someone send you a WhatsApp message:
   - within seconds `[MESSAGES] whatsapp: 1 new (1 incoming, 1 unread)` appears in `docker logs brain-orchestrator` (at the next 30 s poll), and `bgw_messages_webhook_total{result="ok"}` goes up;
   - Comms lists the conversation ("WhatsApp · …" when the list mixes services);
   - reply from Comms: it shows on the iPhone in that chat, `[MESSAGES] Reply … via whatsapp: sent` is logged;
   - delete it for everyone on the sender's phone: it goes from Comms too; read the chat on the iPhone: Comms shows it read.

**Changing a secret:** recreate both containers together (`docker compose up -d --force-recreate orchestrator whatsapp-api`): with only one recreated, every event is refused (`webhook_refused`) or every call is (`bad_password`).

## How it works

- **Poll** (`jobs_messages.poll_messages`, every `MESSAGES_POLL_SECONDS`): BlueBubbles always sorts its answers by date, while only chat.db's row id grows with arrival. So Jupiter asks for complete row-id windows (`ROWID > a AND ROWID <= a + 100`) and moves its cursor to the highest row id stored. A message that arrives late with an old date (a Mac catching up on a backlog) is never skipped, and a gap of deleted messages is stepped over.
  - Each window is stored and the cursor saved before the next one. A run starts no new window after its soft deadline (60 % of its budget; the hard limit is 80 % of the interval), so a slow Mac or a backlog catches up over several polls without losing what was done.
  - Jupiter refuses an answer with rows outside the window it asked for (`bad_response`): a BlueBubbles that ignored the filter would otherwise pour old history into the store.
  - History that arrives late (a Mac still syncing iCloud): messages older than `MESSAGES_KEEP_DAYS` aren't stored at all, and ones dated before both the backfill window and the last time a poll stored something are stored as read (never at the cost of an older message still unread). So Home doesn't show hundreds of old "new" messages, while a backlog after the Mac was down overnight still shows as new.
  - Photos and other attachments show as `[attachment]`; nothing is downloaded.
- **Signal** (`signal_source.py`): a forever task keeps one websocket open to `signal-api` (`/v1/receive/<number>`, json-rpc mode with `JSON_RPC_RECEIVE_MODE=manual`). In manual mode signal-cli fetches from Signal only while that websocket is attached; otherwise messages wait on Signal's server, so a deploy or a restart loses nothing (the default mode would drop what arrives while nobody listens). Frames are stored as they come, in batches of up to half a second; the 30 s poll reports the listener's health and hands over its counts (so the INFO line, the unread count and the wake work as for iMessage). Reconnects back off from 2 to 60 s.
  - **First start:** what queued on Signal's server before Jupiter first connected (between linking and switching Signal on) is stored as read and wakes nothing. Later, a backlog after an outage counts as new, as for iMessage.
  - **Threads** are one per contact (their Signal id, not their number: Signal often hides numbers) or per group; a message's key is its sender plus Signal's sent time, so only its sender can delete or edit it.
  - **Your own messages** sent from the iPhone arrive as sync messages (stored as yours, read). Reading a conversation on the iPhone marks it read here too (Signal's read sync), which iMessage can't do.
  - **Names:** the name you gave the contact (a Signal nickname, else your address-book name as the iPhone syncs it), else their number, else `~` and the name they chose for their Signal profile: anyone can call themselves anything there, so a stranger named "Mum" shows as "~Mum". A thread never trades a better kind of name for a worse one. Groups: the group's name (Comms marks groups). Contacts and groups are read from `signal-api` every 10 min, and at once for an unknown sender (at most once a minute).
  - **Every 10 min** the poll also checks Jupiter is still linked: the account is in signal-cli and Signal still accepts this device (`not_linked` otherwise).
  - **Replies** go out through `POST /v2/send` (to the contact's id, or the group), with the same `client_msg_id` / `resend` rules as iMessage. signal-cli applies the chat's disappearing timer itself. A reply can't be confirmed by a later copy as iMessage's echo does (signal-cli doesn't receive its own sends), so a send whose answer was lost stays `sending` and reads as failed after 15 min. A group reply some members didn't get counts as sent (WARNING with the count). The iPhone shows the reply in the chat (Signal syncs it).
- **WhatsApp** (`whatsapp_source.py`, `whatsapp_hook.py`): GOWA has no way to hand over messages but a webhook, so it pushes every event to the orchestrator's own address on `whatsapp-net` (`POST /whatsapp/events`). That route answers only a request that arrived on that address from `whatsapp-api`'s own address, signed with `WHATSAPP_WEBHOOK_SECRET` (HMAC over the timestamp and the body, five minutes' leeway); anything that comes over `whatsapp-net` reaches nothing else on the orchestrator, and from the LAN the route doesn't exist. Events are stored as they come, one at a time (an edit or delete that overtakes its message waits for it; a delete wins).
  - **Restarts lose nothing:** GOWA retries a delivery for about 17 minutes (in memory), which covers a deploy. If the orchestrator is away longer, or its store refuses, GOWA gives up (`webhook_dropped`, alert `WhatsAppDeliveriesDropped`) and Jupiter reads the messages back from GOWA's chat store: a **catch-up**, at every start and whenever GOWA reports dropped deliveries, from the last point Jupiter knew it had everything (a "delivered-through" mark only healthy polls move). Only if `whatsapp-api` restarted too (its chat store is in RAM) are they gone from the Light (the iPhone has them).
  - **While `whatsapp-api` is down** messages wait on WhatsApp's server and arrive when it's back.
  - **Threads** are one per chat (GOWA resolves WhatsApp's hidden-number ids to numbers where it can). **Names:** the name in your iPhone's contacts, else the number, else `~` and the person's self-chosen name. Groups: the group's name.
  - **Your own messages** typed on the iPhone arrive too (stored as yours, read). Reading a chat on the iPhone marks it read here. Deleting a message for yourself on the iPhone deletes it here too.
  - **Replies** go out through `POST /send/message` with the chat's disappearing timer (a group's only once Jupiter has seen it from your own messages; until then GOWA's own applies). The reply's id is GOWA's idempotency key, so "send again" after a lost answer gets the first send's answer instead of a second copy (unless `whatsapp-api` restarted in between).
  - **Every 10 minutes** (every minute while something is wrong) the poll asks GOWA whether the device is linked and connected, and reads GOWA's own delivery counters.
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
| The Mac sleeps, shuts down or loses the network | No new iMessages; replies fail | `MessagesSourceDown` after 30 min (quiet Pushover); `[MESSAGES] imessage not answering (unreachable)` once in the logs; `/api/messages/status` |
| Messages signs out (Apple asks to re-verify the Apple ID) | BlueBubbles answers, but nothing new arrives and sends fail | `MessagesSendFailing` once a reply fails and none goes out in 6 h; replies show `failed`. Check Messages on the Mac |
| A macOS update resets Full Disk Access / Automation | Polls fail or sends fail | `MessagesSourceDown` (polls, often `http_5xx`), `MessagesSendFailing` (sends). Re-grant the permissions |
| BlueBubbles loses the Contacts permission | Threads show numbers instead of names | One WARNING `[MESSAGES] iMessage contact lookup failed`; `bgw_messages_contact_lookups_total{result="error"}` |
| The BlueBubbles password changed | Every poll answers 401 | `MessagesSourceDown`, reason `bad_password`: update `BLUEBUBBLES_PASSWORD` and recreate |
| A setting refused, the store won't open, or the Light bridge is off | Messages off | `MessagesConfigInvalid`; `[CONFIG]` / `[MESSAGES]` ERROR names it |
| The Mac's IP changed | Polls fail (`unreachable`) | `MessagesSourceDown`; give the Mac a DHCP reservation or use its tailnet address |
| The Mac or its Messages database is replaced | Its row ids start again below Jupiter's cursor | Detected within ~25 min (a message dated 15+ min after the cursor last moved, below it, never seen before; a Send Later or fast-clock message dated ahead doesn't count): one ERROR `cursor … is past the Mac's newest row`, then a fresh 48 h backfill in which what arrived since the swap stays unread (`bgw_messages_skipped_total{reason="cursor_reset"}`) |
| SMS (green bubbles) | Reach the Mac only while the iPhone is on and forwards texts to it | — |
| `signal-api` stopped or restarting | No new Signal messages (they wait on Signal's server and arrive when it's back); replies fail (`unreachable`) | `MessagesSourceDown` after 30 min, reason `disconnected` / `unreachable` / `connecting`: `docker compose ps signal-api`, `docker compose up -d signal-api` |
| `signal-api` crash-looping, or the websocket dropping again and again | Messages arrive late or not at all | Reason `flapping` (3 drops of a live websocket within 10 min; it clears after 10 min without one) → `MessagesSourceDown`; `bgw_messages_reconnects_total{source="signal"}` |
| The iPhone unlinked Jupiter (or Signal dropped it after about 30 days without Jupiter connecting) | Nothing arrives; replies fail | Reason `not_linked` at the next 10-minute check, `MessagesSourceDown` 30 min later; replies fail `not_linked` (`MessagesSendFailing`). Link again (Signal: set up Jupiter, step 2); the old link's queue is gone |
| signal-cli too old for Signal (Signal changes its protocol now and then and refuses old clients) | Receiving or sending fails after a Signal update | Reason `check_failed` (3 account checks in a row failed, a minute apart; `signal-api` itself being down doesn't count, and the device check counts once it has worked, remembered across restarts) → `MessagesSourceDown`; replies fail (`MessagesSendFailing`). Jupiter's internet down causes it too. Otherwise bump `signal-api`'s pinned image (`docker-compose.yml`, a PR; CI recreates it). Check its releases every month or two anyway |
| The message store refuses Signal messages (disk full, permissions) | The batch in hand is lost; then Jupiter stops fetching (the rest waits on Signal's server) and checks the store with a test write before every reconnect | ERROR `[MESSAGES] Signal: the store refused … receiving paused until it works` (once per 10 min), `bgw_messages_skipped_total{reason="store_failed"}` → `MessagesLost` at once; a store refusing every write also keeps the source down (`store_failed` → `MessagesSourceDown`) |
| CI's deploy says "Unexpected Signal networking" | That deploy and every later one stop at that step (the deploy marker isn't written) | Something else joined `gateway_nerves_signal-net`: `docker network disconnect` it, re-run the job. "signal-api not healthy" is only a warning (the deploy goes on) |
| Signal asks this device for a captcha (rate limit, rare) | Replies fail `throttled` | `MessagesSendFailing`. Send from the iPhone for a while; it lifts. signal-cli-rest-api's `/v1/accounts/{number}/rate-limit-challenge` can answer it |
| Signal contacts can't be read | Threads show numbers (or `~` profile names) | One WARNING `[MESSAGES] Signal contact lookup failed`; `bgw_messages_contact_lookups_total{source="signal",result="error"}` |
| WhatsApp logged Jupiter out (unlinked on the iPhone, the iPhone offline ~14 days, or GOWA too old) | Nothing arrives; replies fail | WARNING `[MESSAGES] WhatsApp logged this device out (code <n>)`, reason `not_linked` → `MessagesSourceDown`. Link again (WhatsApp: set up Jupiter, steps 2-3); "client outdated" = bump `whatsapp-api`'s pinned image |
| WhatsApp banned the account for a while | No replies until the ban ends (kept across restarts) | ERROR `[MESSAGES] WhatsApp temporarily banned this account …`, reason `banned` → `MessagesSourceDown`. Wait it out; send less from the Light |
| `whatsapp-api` stopped, or `whatsapp` not in `COMPOSE_PROFILES` | Nothing new arrives (it waits on WhatsApp's server); replies fail | Reason `unreachable` → `MessagesSourceDown`: `docker compose ps whatsapp-api`, `docker compose up -d whatsapp-api` |
| One secret changed, one container recreated | Every event refused (`webhook_refused`) or every call (`bad_password`) | `MessagesSourceDown` with that reason: `docker compose up -d --force-recreate orchestrator whatsapp-api` |
| The orchestrator down or its store refusing for 17+ min | GOWA gives up on those deliveries | `WhatsAppDeliveriesDropped`; the catch-up reads the messages back (Loki: `WhatsApp catch-up`). Edits, deletes and reads among them are lost |
| One WhatsApp message the store can't take (others go in) | That message is dropped after 3 tries, never read back | ERROR `[MESSAGES] WhatsApp: an event the store kept refusing was dropped`, `MessagesLost` (`store_failed`; `catch_up_refused` when a catch-up met it). The ERROR before it names the exception |
| GOWA won't return one chat during a catch-up | That chat's missed messages stay off the Light | WARNING `[MESSAGES] WhatsApp catch-up gave up on a chat` after 3 passes, `MessagesLost` (`catch_up_failed`): not a store problem; `docker logs whatsapp-api` |
| Something else joined `whatsapp-net` | It could reach the webhook address | CI's deploy fails "Unexpected WhatsApp networking"; `WhatsAppNetProbing` if it probes. `docker network disconnect` it |
| The orchestrator doesn't hold `WHATSAPP_HOOK_ADDRESS` (compose and `.env` disagree) | No event can arrive | `[CONFIG]` ERROR at start, `MessagesConfigInvalid` |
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
- **Edits and unsends** of iMessages made after a message was stored aren't picked up (the store keeps what arrived first). Signal's are.
- **Signal history starts at linking:** nothing older reaches Jupiter (signal-cli can't take Signal's history transfer).
- **Signal: read state doesn't go back** to the iPhone (Comms sends no read receipts). Reading on the iPhone does reach Jess.
- **Signal: replying to a message request** (someone not in your contacts) from the Light shares your Signal profile with them, as accepting the request on the iPhone would.
- **Signal: a burst while Jupiter is stalled** can lose messages: `signal-api` keeps 64 frames for a slow reader and drops the rest (logged only at its debug level). Jupiter reads frames as they come; the risk is an event loop stalled for seconds during a burst. A message signal-cli handed over just as the orchestrator stopped is lost too (Signal already counted it delivered).
- **Signal: a quiet link that stopped receiving** (signal-cli's subscription failing without closing the websocket or sending errors) looks healthy until the account check fails (`check_failed`, or `not_linked`) or a send fails. `bgw_messages_last_frame_timestamp_seconds` (Grafana "Signal Last Frame": receipts and typing count too) and `/api/messages/status` → `sources.signal.listener` show how long it has been quiet.
- **Signal: a reply whose answer was lost** (a timeout or a 5xx from `signal-api`) can't be confirmed later as iMessage's are (signal-cli never receives its own sends): it reads failed after 15 min, and "send again" may deliver a second copy. Any 2xx counts as sent.
- **Signal: a backlog read on the iPhone** while Jupiter was away still wakes the phone once (the batch is counted before the iPhone's reads in it are applied).
- **Signal: group names and members' timers** are what members set: Comms marks groups; a group's disappearing timer on Jupiter follows your own messages only (a member's message can't shorten it for your replies). So until you've written in a group from the iPhone since its timer was set, your Light replies there stay on Jupiter up to 14 days (Signal still deletes them everywhere else on time).
- **Signal: `signal-api` reaches the internet** (its network isn't internal: it needs Signal's servers). Jupiter's own ports, the LAN and the tailnet are closed to it once `jess-docker-input` enforces with its `isolate` lines; a tailscaled restart opens the tailnet for up to 5 s.
- **Signal: a changed safety number** (a contact reinstalled Signal) is accepted without asking, as the iPhone does by default (owner's choice 2026-12-12: `JSON_RPC_TRUST_NEW_IDENTITIES=always`). One difference: for a contact you marked *verified*, the iPhone blocks sending after a change; Jupiter sends anyway, and the Light shows nothing. Check on the iPhone if that matters for someone.
- **Signal: a lost `signal-cli-data` volume** (or `docker compose down -v`) unlinks Jupiter: link again.
- **WhatsApp: an unofficial client** can get the account banned (WhatsApp: before you link).
- **WhatsApp: history starts at linking**, and only what GOWA delivers from then on reaches Jupiter.
- **WhatsApp: GOWA keeps a plaintext copy** of what it receives, in RAM, with no retention and no switch, until `whatsapp-api` restarts (or its 256 MB fill up: then catch-up can't read what came after).
- **WhatsApp: "delete for me" on the iPhone** reaches Jupiter only while GOWA's chat store still has the message (not after `whatsapp-api` restarted): otherwise the copy here stays until the 14-day prune.
- **WhatsApp: read state doesn't go back** to the iPhone (Comms sends no read receipts). Reading on the iPhone does reach Jess.
- **WhatsApp: a group admin deleting someone else's message** is left to the iPhone (Jupiter can't check the admin), as for Signal.
- **WhatsApp: one person, two threads:** a sender whose number GOWA couldn't resolve yet appears under their hidden id (`~name`) until it can.
- **WhatsApp: a catch-up after a long outage** reads at most the 100 most recent chats and 500 messages each since the mark; edits, deletes and receipts GOWA gave up on aren't recovered.
- **WhatsApp: `whatsapp-api` reaches the internet,** and the LAN too unless the firewall's `isolate` lines are live (WhatsApp: before you link).
- **Messages with no chat** in BlueBubbles' answer (orphans in chat.db) are stepped over. If Messages ever wrote a message's chat link after the message itself and a poll fell in between, that message would be passed for good; Messages is believed to write both at once.
- **AppleScript escaping** of a reply's text is BlueBubbles' own; Jupiter only removes control characters. Only an approved phone can send.

## Turning it off

Set `MESSAGES_ENABLED=false` and recreate the orchestrator. The store stays on disk and keeps being pruned (a startup WARNING says so) until you remove it: `docker compose stop orchestrator`, `rm -r data/app/messages/`, `docker compose up -d orchestrator`. Removing the directory is also how to wipe everything Jess holds of your conversations (mutes included; see "Not quite only a cache" above).

**WhatsApp alone:** set `WHATSAPP_ENABLED=false` and recreate the orchestrator, then unlink Jupiter on the iPhone (WhatsApp → Settings → Linked devices), stop the container and delete its session: `docker compose stop whatsapp-api && docker compose rm -f whatsapp-api whatsapp-api-init && docker volume rm gateway_nerves_whatsapp-data` (the volume holds keys that can send as you), and take `whatsapp` out of `COMPOSE_PROFILES`.

**Signal alone:** set `SIGNAL_ENABLED=false` and recreate the orchestrator, then unlink "Jess on Jupiter" on the iPhone (Signal → Settings → Linked devices), stop the container and delete its account: `docker compose stop signal-api && docker compose rm -f signal-api && docker volume rm gateway_nerves_signal-cli-data`, and take `signal` out of `COMPOSE_PROFILES`. Signal threads already in the store age out like any other (or remove the store as above).
