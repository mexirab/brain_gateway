# Quick start — what your assistant can do

This is the install-day "what can it do?" reference. Pick a section, try a few things, see what sticks.

> **Naming note.** Throughout this guide, the assistant's name is whatever you set during the wizard's Identity step. The examples use "Jess" because that's the maintainer's deployment. Replace it with whatever you picked. Voice puck triggers (e.g. "Hey Jess") follow the wake-word you configured.

There are three ways to talk to it:

1. **Web UI** — open the dashboard at `http://<your-box>:3001/` and use the chat panel.
2. **API** — `POST /v1/chat/completions` with `Authorization: Bearer $API_TOKEN`. OpenAI-compatible.
3. **Voice puck** — an ATOM Echo talking to the assistant directly (voice satellite: the answer plays on that room's speaker), or any Wyoming-compatible mic through Home Assistant. Hands-free.

---

## First 5 minutes

When you open the dashboard for the first time, just say "hi" — Jess greets you with a tour of what's working, what's not yet configured, and how to set up anything optional.

After that, try this sequence to exercise the features that ship by default:

1. *"What can you do?"* — gets a tailored overview based on which integrations you've enabled.
2. *"Remind me to drink water in 15 minutes."* — proves the reminder pipeline works.
3. *"Brain dump: pay the electric bill, schedule eye exam, look into noise-cancelling headphones."* — watches Jess categorize and route each item.
4. *"Start a 25-minute focus timer on email."* — fires the Pomodoro flow with check-ins.

That's the surface area for 80% of daily use.

---

## Setting up new features (just ask Jess)

The install gives you a working chat + voice + memory + reminders. Everything else (smart home, push notifications, document storage) is configured **after** install — either by asking Jess or via the web Settings page.

| Say this | What Jess does |
|----------|----------------|
| *"Set up Home Assistant"* | Asks for your HA URL + a long-lived access token, tests the connection, saves the credentials. After it's saved, restart with `docker compose restart orchestrator` to activate. |
| *"Set up ntfy"* (Android phone push) | Asks for the ntfy server URL (default `https://ntfy.sh`), a topic name (your private channel), and an HMAC secret. Suggests `openssl rand -hex 32` for the secret. Sends a test push to confirm before saving. Active immediately. |
| *"Set up Pushover"* (iPhone-preferred phone push) | Asks for your user key + an application token (both from `https://pushover.net`). Sends a test push to confirm. Active immediately. |
| *"Set up Paperless"* (OCR + auto-tagged document storage) | Asks for the Paperless URL + an API token. Tests the connection. Active immediately. |

If you prefer a web form for these, visit `/settings` in the dashboard — same configuration, different shape.

---

## Focus & productivity

| Say this | What happens |
|----------|--------------|
| "Start a focus timer for 25 minutes on emails" | Pomodoro timer with ambient audio and check-ins (site blocking currently disabled) |
| "Start a body doubling session, 3 sprints" | Multi-sprint focus with breaks between each |
| "Stop focus" / "I'm done" | Ends the timer early |
| "Next sprint" / "Extend by 10 minutes" | Continue or add time during a session |
| "Break down cleaning the kitchen" | Splits into micro-steps with time estimates |
| "Done" / "Skip" / "Next step" | Advance through decomposed task steps |

Site blocking during focus is currently disabled — Jess will only say sites are blocked if blocking actually took effect. (Installs whose devices use a Pi-hole as their only DNS can enable it: `FOCUS_BLOCKING_ENABLED=true` + `PIHOLE_URLS` + `PIHOLE_PASSWORD` in `.env`.)

---

## Routines

| Say this | What happens |
|----------|--------------|
| "Start morning routine" | Step-by-step guidance with TTS, auto-skip when you've already done a step |
| "Start evening routine" | Wind-down: meds → tomorrow's calendar → screens away |
| "Done" / "Skip" / "Pause routine" | Control the flow — it waits for you, nudges if you go quiet |

Routines also auto-trigger on the schedule you set in `/settings → Routines`. Default is 7:00 AM / 9:00 PM.

---

## Brain dumps

| Say this | What happens |
|----------|--------------|
| "Brain dump: call the dentist, buy groceries, research flights" | Each item gets categorized (task / idea / reminder / fact) and routed to memory or the reminder pipeline |
| "I keep thinking about that thing with the car" | Captured to memory, searchable later |

Brain dumps are the highest-leverage feature for ADHD use. You never have to know what to do with a thought — just say it, the assistant decides where it lives.

---

## To-do list (work and personal)

| Say this | What happens |
|----------|--------------|
| "Add call the dentist to my list" | Goes on your personal list |
| "Work task: send the Q3 numbers" / "Add the deck to my work list" | Goes on your work list (Jess says which list, so a wrong guess is easy to catch) |
| "What should I do next?" | ONE task. During your work hours a work task comes first, outside them a personal one |
| "What's on my work list?" / "What's on my list?" | One list, or both with Work and Personal headings |
| "Move the report to my work list" / "That's a personal task" | Moves it between lists |
| "Add a work project called Vendor review" / "Make the website project a work one" | Same for projects |
| "I finished the report" / "Drop the garage cleanup" | Done, or off the list (no guilt) |

Set your work days and hours in **Settings → Work Hours** (default Monday to Friday, 9 to 5). Medications you haven't taken still come before any task. Tasks from a brain dump land on the personal list: say "move it to work" if one belongs there.

---

## Reminders & calendar

| Say this | What happens |
|----------|--------------|
| "Remind me to call Mom at 3pm" | TTS announcement at 3pm + push to your phone if ntfy / Pushover is configured |
| "Remind me to take meds every weekday at 8am" | Creates a recurring rule (visible in `/settings → Recurring Reminders`) |
| "What's on my calendar?" | Today's events read aloud |
| "Add pickleball Thursday at 7pm" | Creates a Google Calendar event (requires the wizard's Calendar integration) |
| "Check my email" / "Any new messages?" | Read-only Gmail summary (requires the wizard's Gmail integration) |
| "Read me the email from the airline" / "What does that email say?" | Finds the email and reads you its full text (read-only; it stays unread). Typed chat only, not voice |

The assistant also proactively announces upcoming events with escalating alerts (1hr → 30min → 15min → 5min) and computes "leave by" times for events with locations.

If you set up ntfy or Pushover in the wizard, every reminder includes one-tap **Done** and **Snooze** buttons on the lockscreen.

After Jess reads an email, web page, document or photo, she saves, schedules or adds things only when your message asked for it ("check my email and add the dentist appointment to my calendar"). If the content itself suggests a change, she asks first — "The email mentions a dentist appointment Tuesday at 3. Want me to add it to your calendar?" — and "yes" does it.

---

## Self-care nudges

The assistant monitors meals, meds, water, and movement — nudging when something is overdue. Tune the cadence in `/settings → Selfcare Nudges`.

| Say this | What happens |
|----------|--------------|
| "I had lunch" / "Just ate a sandwich" | Logs your meal, stops food nudges |
| "I took my meds" / "Yes I took it" | Logs medication, tells you next dose |
| "Had some water" | Resets hydration timer |
| "Log a 20-minute walk" | Movement logged |

You don't need to remember to log — nudges come to you on the configured interval, and a routine step ("take meds") auto-logs the matching category when you say "done."

If your phone is set up for it, Jess also notices when your phone or Watch saw you walk, and holds off the "you've been sitting" nudge. It can lag up to an hour or two, because the phone reports in batches. The sitting count starts when your movement hours begin (9:00 by default), not at midnight.

---

## Interruptions

| Say this | What happens |
|----------|--------------|
| "I need to take this call" / "BRB" | Bookmarks what you were doing, checks in after 5 minutes |
| "What was I working on?" | Lists your last 3 activities with timestamps |

---

## Smart home (Home Assistant)

Requires the wizard's Home Assistant integration.

| Say this | What happens |
|----------|--------------|
| "Turn off the bedroom lights" | Controls any HA device |
| "Set the office fan to 50%" | Brightness, temperature, scenes |
| "Movie time please" / "Turn on movie time" | Triggers a scene if you have one named "movie" or similar (a bare "Movie time" gets a "want me to…?" first) |
| "Play rain sounds in the bedroom" | Plays one of your media presets on that speaker. Jess plays only presets you saved in Dashboard → Settings → Media Presets (a radio station, a file in Home Assistant's media folder, or a stream link). Nothing fits, or none saved yet? She says so instead of guessing |

The assistant infers entity IDs from natural language; it doesn't need exact HA syntax.

Jess only changes a device when your message asks for it. Hints ("I'm cold", "it's dark in here") or anything she read in an email, web page or photo get a question instead — "Want me to turn up the heat?" — and "yes" does it ("yeah, do that", "go", "go for it" and "try again" work too; a reply that ends in "?" doesn't).

---

## Decision simplifier

| Say this | What happens |
|----------|--------------|
| "What should I work on?" | One directive recommendation based on tasks + calendar + recent state |
| "I'm overwhelmed" | Triage mode: single most important thing, everything else dismissed |
| "What should I eat?" | Two quick options based on your preferences + recent meals |
| "Help me decide between X and Y" | Structured comparison with a recommendation |

For ADHD use, **the assistant never gives you a list when one answer will do.** That's deliberate — choice paralysis is the failure mode, not lack of information.

---

## Quick math

| Say this | What happens |
|----------|--------------|
| "What's 18% of 64?" | Exact answer from a built-in calculator, not mental math |
| "Split $84.50 three ways with a 20% tip" | Per-person amount (money rounds halves up) |
| "When do I need to leave to be there at 6:15 if it's 25 minutes away?" | Leave-by time, in your local time |
| "How many days until Christmas?" | Counts from today; "hours until…" works too, and is right across daylight-saving changes |

Works by voice too. It won't do medication-dose or dose-timing math; that's a question for your prescriber.

---

## Shopping lists

| Say this | What happens |
|----------|--------------|
| "Add milk to my grocery list" | Adds to the named list (creates the list if it doesn't exist) |
| "What's on my grocery list?" | Reads it back |
| "Check off milk" / "I got the milk" | Marks complete without deleting |
| "Clear the checked items" | Cleans up what you've already got |

On the dashboard's Shopping page, ticked items move to "Bought" (tap one to put it back; an Undo bar shows for a few seconds). Items added from an accepted meal plan show how much to buy ("1 1/2 lb").

Multiple lists work — "Add batteries to the hardware list," etc.

---

## Personal RAG memory

Drop markdown files into your RAG directory (set during install). The assistant searches them in conversation.

| Say this | What happens |
|----------|--------------|
| "What did I write about that vendor evaluation?" | Semantic search across your markdown |
| "Remember that the wifi password is on the fridge" | Saves a fact into the memory palace |
| "What do you know about my morning routine?" | Pulls from RAG + auto-learned facts |

New or changed files in your RAG folder are picked up automatically within a couple of minutes.

---

## Quiet mode

| Say this | What happens |
|----------|--------------|
| "Goodnight" / "Bedtime" | DND: all announcements suppressed until morning |
| (Away from home? Dashboard → Settings → Vacation Mode) | Jess stays off the house speakers until you switch it off; reminders still reach your phone |
| "Good morning" | Wakes the assistant back up (auto-clears when morning briefing fires 5–11am) |

Quiet hours can also be scheduled in `/settings → Quiet Hours` (with per-day-of-week control).

A question you ask the voice puck (voice satellite) is still answered during quiet mode, on that room's speaker only.

**Voice puck sounds** (voice satellite): a beep after the wake word; then a short sound if nothing was heard, if it's still busy with your last question, if the GPU box is waking up (the answer comes in a minute or two), or if something failed. Normal answers play on the room's speaker, not the puck; a long answer starts after a few seconds while the rest is still being made. If one stops partway (no error sound), ask again. It stops listening about a second after you finish talking; with a TV or other loud noise on, it may keep listening for the full 15 seconds before answering. With pucks in several rooms, each answers on its own room's speaker; if two hear the same "Hey Jess", both beep but only one answers (the first to hear it, not always the nearer one).

**Voice match** (optional, per room, usually the TV room): that room's puck answers only voices it has learned, so the TV or a game waking it gets silence instead of an answer. A beep and then silence means it didn't recognize the voice: say it again a little closer, or in a few more words. Guests and family need their own voice learned before that puck answers them. It keeps the TV out; it is not a lock.

---

## Voice style

How Jess *sounds* when she speaks (dashboard voice replies, Telegram voice replies, announcements). Audible once the VoxCPM2 voice is live.

| Say this | What happens |
|----------|--------------|
| "Say it angry" / "Say that like you're scared" / "How would you say it if you were sad?" | Just that one reply in that voice |
| "Say it again but sadly" / "In a sarcastic tone" / "Be softer" / "Sound more excited" / "Whisper it" | Also just that one reply — works mid-conversation too |
| "Talk softer from now on" / "Be firmer with me from now on" | Switches style until you reset it |
| "Talk softer for an hour" | Quiet voice for an hour, then back to automatic |
| "Back to normal" / "Talk normally again" | Clears it — automatic tone per situation |
| "How are you set to sound?" | Tells you the current style |

Tip: phrasings that start with "say it…", "in a … tone" or "be …-er" are picked up most reliably; odd wordings ("angry version please") may only change the words, not the voice.

Styles: calm, gentle, soothing, quiet, warm, thoughtful, encouraging, upbeat, proud, energetic, firm, plus acting tones excited, sad, angry, scared, whisper, sultry, sarcastic. An ongoing acting tone only affects chat replies — reminders keep their normal voice. Max 7 days for a timed style. Not applied to Home Assistant voice. Default tone per situation is editable in `/settings → Voice Style`.

---

## Documents

| Say this | What happens |
|----------|--------------|
| "Save this as a doc: meeting notes from..." | Stored in `document_vault` (text-based, semantically searchable) |
| "Read me the lease summary" | Pulls from `document_vault` |
| Dashboard → Documents → Upload → "Take photo" | Photographs a paper document; Jess suggests a title + category (when Helios is awake), you edit and Save |
| Drop a PDF in the inbox + "Save the lease for OCR" | Pushed to Paperless-ngx for OCR + auto-tagging (requires the wizard's Paperless integration) |
| *"When does my car insurance renew?"* / *"Find my last water bill"* | Searches your Paperless archive (titles + scanned text) and reads the matching document. Read-only; text chat, not voice |

---

## Spreadsheets (optional)

Off unless `SHEET_FILES_ENABLED=true` in `.env` and LibreOffice is set up (`docs/LIBREOFFICE.md`). Text chat only, not voice.

| Say this | What happens |
|----------|--------------|
| "What spreadsheets do I have?" | Lists the files you saved in LibreOffice, newest first |
| "What's the total in my trip spreadsheet?" | Reads the last saved version, formula results included |

You edit the sheets in LibreOffice in your browser. Jess can read them but never changes them.

---

## Looking things up (optional)

Off unless `RESEARCH_HELPER_ENABLED=true` in `.env`. Text chat only, not voice.

| Say this | What happens |
|----------|--------------|
| "Look up how to do X in the latest version of <library>" / "What does this error mean: …" | Jess hands the technical question to a research helper that checks current docs (Context7) and the web, then answers with sources. Usually 10–15 s, up to about a minute; the chat shows nothing meanwhile. For questions Jess already knows, she just answers |

To have a page read, paste its link into your own message: Jess won't hand the helper a link that came from somewhere else. The question leaves the house, so the helper never sees your memory, meds or calendar, and questions containing your name, medication names, email addresses, phone numbers, passwords/keys or home-network addresses are refused. Answers can still be wrong in details — check the listed sources before running a command.

---

## Pictures & short videos (optional)

Off unless `COMFYUI_ENABLED=true` (a ComfyUI server on a GPU box: `docs/PICTURES_AND_VIDEOS.md`). Works by voice too; the result arrives in the dashboard chat.

| Say this | What happens |
|----------|--------------|
| "Make me a picture of a lighthouse at dusk" / "Draw a cat in a spacesuit" | Jess starts it and says it's on its way; within a minute a card with the picture shows up in Chat (plus a notification when Web Push is on) |
| "Make a 3 second video of waves on rocks" | Same, 1-5 s long; a 5-second video takes about 3 minutes |
| (share a photo) "Animate this photo" / "Turn this photo into a short video" | The video starts from the photo you just shared |
| (share a photo of your pets) "Make a picture of my cat and dog from this photo, on a beach" | New pictures of the pets (or animals, or things) in the photo, in the scene you describe. Photos with a person in them, even a hand, are refused |
| (the picture box is asleep) "Make me a picture of…" | Jess wakes it and asks you to try again in about two minutes; nothing is started yet |

Tap the thumbnail for full size. To look closer at a picture, tap a spot (or the magnifier) to zoom in there, drag to look around, pinch for more, and tap again or **Fit** for the whole picture. **Save** puts it in Photos (phone) or downloads it. The card clears after a day, and Jess deletes her copy after a week. Prompts about children, and pictures or videos made from a real photo, never come out sexual: those are refused.

---

## Songs (optional)

Off unless `MUSIC_ENABLED=true` (an ACE-Step server on a GPU box: `docs/MUSIC.md`). Works by voice too; the song arrives in the dashboard chat.

| Say this | What happens |
|----------|--------------|
| "Make me a song about finishing the laundry" / "Write a lullaby for my nephew" | Jess writes the words, starts it and says it's on its way; within a minute or two a card with a player shows up in Chat (plus a notification when Web Push is on) |
| "Make a 1-minute jazzy jingle about Mondays" / "Make a lo-fi instrumental for focusing" | Same, 30 seconds to 4 minutes long (default 2); say "instrumental" for no singing |
| "Turn this poem into a song" (with your own words) | Jess uses your words as the lyrics |

Press play on the card; it pauses when Jess starts talking. **Save** opens the share sheet on a phone ("Save to Files") or downloads it on a computer. The card clears after a day, and Jess deletes her copy after a week. "Play a song" is still the speakers, not this.

---

## Find my Light Phone (optional)

Needs the Light Phone bridge and a Jess app on the phone that has Find my phone (`docs/LIGHT_PHONE.md`). Works by voice, so you can ask a house speaker while the phone is lost.

| Say this | What happens |
|----------|--------------|
| "Ring my phone" / "Find my phone" / "I lost my phone" | The phone rings loudly and vibrates for two minutes the next time it checks in with Jess, usually within 15 minutes (a phone lying still can take longer); Jess says roughly when. Tap **FOUND IT** to stop it |
| "Where's my phone?" / "Did my phone ring?" | Whether it rang or was found, and when it last checked in. Jess can't tell where it is: the Light Phone has no location for her |
| "Stop ringing my phone" | Cancels the ring |

---

## Things to do after work (optional)

The After 5 scout (`docs/EVENT_SCOUT.md`). Every Sunday at 5 pm Jess sends a list of things to do in the evenings and on the weekend, and puts a few on a separate **After 5** calendar on your phone. Keep one by moving it to Home in Calendar, or tell Jess.

| Say this | What happens |
|----------|--------------|
| "What's on my After 5 list?" / "Anything to do this week?" | The week's picks, numbered, with day, time, place, price and link, plus the shows playing all week |
| "Keep Tuesday" / "Keep the symphony one" / "Keep number 2" | Moves that pick to your real calendar: you get the usual countdown and leave-by alert |
| "Skip Thursday" / "Skip the trivia one" | Takes it off the After 5 calendar; it won't come back |
| "Find me something to do this week" | Looks again for the next 7 days (takes about a minute) |

---

## Workouts (optional)

| Say this | What happens |
|----------|--------------|
| "Give me a workout" | Today's plan — follows your weekly program if set, else full-body or split based on recent training. With 2+ locations set up, Jess asks where you're training |
| "Workout at home" / "I'm at the big gym, give me a workout" | Plan using only that location's equipment (dumbbells capped at your max, kettlebells snapped to the ones you own) |
| "Set me up on 4 days a week, 45-minute sessions" | Saves a weekly program (strength / muscle / general; 2–6 days, 20–120 min) |
| "Deload every 8 weeks" / "Turn off deload weeks" | Changes how often you get a lighter recovery week (default every 6 weeks of training; 3–12, or off) |
| "Add my home gym — just dumbbells and a kettlebell" | Adds a workout location from a template |
| "My home gym has a pull-up bar now" / "I have a step-up platform at home" | Adds equipment to a location (a step or plyo box is "Step / box": dumbbell and kettlebell step-ups, a step cardio move) |
| "I got an adjustable kettlebell, 10 to 40 pounds in 5s" | Saves it as one adjustable kettlebell; Jess plans with its settings |
| "I have therabands at home: yellow, red and green" | Turns on Resistance bands with your colors: sessions there open with two short band warm-up moves, and Jess says when to go up a band |
| "How do I do a banded clamshell?" | Step-by-step how-to (every band move has one) |
| "Add a foam roller to my home gear" | Saves your own equipment (anything the list lacks). Jess doesn't plan around it, but your own exercises can need it |
| "My dumbbells go up to 50" / "I have a 25 and a 35 pound kettlebell" | Sets that location's weight limits |
| "I did 3 sets of bench press at 135 for 10 reps" | Logs the sets, updates PR tracking. A weighted lift needs the weight: if you leave it out, Jess asks |
| "I did 20 push-ups" / "Held a plank for 45 seconds" | Bodyweight moves need no weight; planks, wall sits and cardio moves are logged in seconds |
| "Add an exercise: hack squat machine, quads" / "Add diamond push-ups, triceps, bodyweight" | Saves your own exercise (a machine or variation the built-in list lacks) so it can go in a workout and progress. Jess never picks it by herself: ask her to add it to today's plan |
| "Show me today's workout" | Reads back the plan + what you've logged |
| "How do I do a goblet squat?" | Step-by-step form cues (or a video link if there's no stored guide). On the dashboard, tap an exercise name for photos + steps |
| "Swap out the deadlifts" | Modifies today's plan in place — if the replacement needs gear this location lacks, Jess keeps the original and suggests alternatives |

**Timed sets and rest:** planks, wall sits and cardio moves (jumping jacks, high knees, burpees…) are done for a time: 30 s to start, +5 s each time you hold every set for the full time. At home or a bodyweight-only spot, the workout starts with 2 cardio moves to warm up. Each exercise says how long to rest between sets (30–45 s for light or cardio work, 1–2 min for heavy lifts). On the dashboard, tapping ✓ starts a rest countdown that chimes when it's over; timed sets have a Start/Stop stopwatch.

**How weights go up:** Jess looks at what you actually logged for each exercise. Finish every set at the planned weight and reps → a bit heavier next time (+5 lb, +10 lb on big leg lifts). Miss a set → same weight again. Miss twice at the same weight → about 10% lighter to build back up. Away from a lift for 3+ weeks → you restart around 90%. Bodyweight moves, and gear that can't go heavier (home dumbbells, your heaviest kettlebell), add a rep instead. Each exercise shows a short note like "+5 lb from last time".

With a program, each day keeps the same exercises until the next deload week so you can progress on them; after the deload they rotate. A deload week has fewer sets and lighter weights — on purpose.

Program + locations are also editable in the dashboard under **Settings → Workouts**.

---

## Meals (optional)

| Say this | What happens |
|----------|--------------|
| "Log a 600-calorie lunch" | Calorie-only meal entry |
| Upload a photo + "How many calories?" | Vision-model estimate (requires a configured vision model, `VISION_*`) |

---

## Pantry & meal prep (optional)

Needs `PANTRY_ENABLED=true`. Everything here also works from the dashboard's `/pantry` page.

| Say this | What happens |
|----------|--------------|
| "What's in the pantry?" / "What spices do I have?" | Lists what's in stock, plus any prepped portions. Four places: fridge, freezer, pantry (cans and dry goods, snacks, baking, nut butters, honey, jam) and spice rack (spices, oils, vinegars, sauces) |
| "Move the olive oil to the spice rack" | Changes where an item is kept |
| "We're out of milk" | Marks it out and adds it to the grocery list |
| "Add 2 cans of chickpeas" / "I used the last of the rice" | Updates the count or level |
| "Make a meal plan for this week" | Builds a plan from what you have and your diet settings (takes about a minute) |
| "Accept the plan" | Adds the missing ingredients (with how much to buy for the week) to the grocery list and sets cooking reminders — only when you say so |
| "Swap Wednesday's dinner" / "What's the recipe for tonight?" | Changes one meal, or reads its recipe |
| "I made the soup" | Marks the planned meal cooked and takes its ingredients out of stock |
| "Made turkey tacos tonight with the ground turkey and tortillas" | Logs a meal that wasn't on the plan (one use of each item) |
| "Had one of my prepped lunches" | Eats one portion (from the batch that goes off soonest) and logs the meal |
| "I didn't actually eat that" | Puts the portion back and removes the meal log (within a day) |
| "Skip tonight's dinner" / "Undo, I didn't cook that" | Skips a planned meal, or puts the ingredients back for the most recent cook |

Fridge, freezer, pantry and spice rack photos, receipts and barcodes are scanned on the `/pantry` page (photos need Helios awake).

---

## Proactive features (automatic)

| Feature | When |
|---------|------|
| Morning briefing | Your configured wakeup time — today's events + pending reminders + weather + yesterday's parked item |
| Evening shutdown ritual | 9:30 PM (configurable) — tomorrow's first event + leave-by time, evening meds check, parks one unfinished thing for the morning |
| Wind-down ladder | Lights dim 9:30 PM, screens-away nudge 10:00 PM (bedtime anchor configurable); short nights soften the next morning briefing |
| Calendar alerts | Tiered countdown: 1hr, 30min, 15min, 5min before events |
| "Leave by" alerts | For events with physical locations, factoring in travel time |
| Daily progress recap | 6:00 PM — tasks done, focus time, streaks |
| Weekly digest | Sunday 7:00 PM — week summary with trends |
| Ambient summaries | 10am, 12pm, 2pm, 4pm — brief status check |
| Self-care nudges | Configurable interval — meals, meds, water, movement (if overdue) |
| Streak celebrations | "Focus streak: 5 days in a row!" |

All of these respect your quiet hours and quiet days.

---

## Dashboard

Visit `http://<your-box>:3001/` to see everything at a glance: calendar, reminders, focus timer, progress tracking, announcement history, system health.

Highlights:
- **Today card** — what's happening, what's due, what's overdue
- **Focus widget** — start / stop / extend a session without opening chat
- **Reminders** — see + ack pending reminders from any device
- **Selfcare today** — at-a-glance status for meals / meds / water / movement
- **After 5** — this week's things to do after work, with Keep / Skip buttons (when the After 5 scout is on)
- **Chat length** — how full Jess's working memory was on the last chat. Long chats fill up; at 75% she suggests starting a new one. You can also ask her "how full is this chat?"
- **Chat by voice** — tap the mic to send a voice message (Jess answers aloud; if it didn't hear you, it says so under the box, e.g. "Didn't catch anything"), or the call button (sound-wave icon) for a hands-free conversation: talk, she answers, she listens again. Tap End to stop. Needs Helios awake; it can't tell you apart from other people talking nearby.
- **Hear part of a reply again** — highlight words in one of Jess's chat replies (long-press on the phone) and a bar appears above the message box: **Play selection** reads just those words, **Play from here** reads from there to the end of that reply. Handy when a long spoken reply stopped at "The rest is on screen" or got cut off: highlight where she stopped and carry on. The ✕ closes the bar.
- **Chat avatar (optional)** — tap the person icon in the chat header to show a 3D Jess who reacts while listening/thinking and lip-syncs her spoken replies. Needs a model file set up by whoever runs the box.
- **Mobile-friendly** — works as a PWA from your phone home screen

---

## Settings

Visit `/settings` to tune things without restarting:

- **Identity & Tone** — assistant name, your name, ADHD mode toggle, tone preset (warm / balanced / direct), timezone
- **Selfcare Nudges** — turn each category (medication, meal, water, movement) on or off, set the interval, set the active hours
- **Quiet Hours** — start/end + day-of-week filter (no more nudges on Sunday mornings if you don't want them)
- **Work Hours** — your work days and hours: inside them Jess puts work tasks and projects first, outside them personal ones
- **Routines** — edit step labels, change trigger times, set per-routine nudge limits
- **Speakers** — map each announcement category to a specific HA `media_player.*` entity (or multiple, comma-separated)
- **Media Presets** — the sounds and music Jess can play when you ask ("Rain", "Meditation"): each is a radio station (`media-source://radio_browser/` + the station's id from radio-browser.info), a file in Home Assistant's media folder, or a stream link
- **Recurring Reminders** — cron-based rules ("every weekday at 9am, take meds") that auto-materialize into the normal reminder pipeline
- **Voice Style** — default voice tone per conversation mode and per announcement type; clear a style you set by asking

---

## Advanced features (operator-only)

These ship in the codebase but are gated behind `JESS_ADVANCED=true` in `.env`. They're operator-grade tools — useful when you're maintaining your own install, less useful day-to-day.

| Tool | What |
|------|------|
| `check_claude_activity` | Read what Claude Code has been doing — recent turns, files touched |
| `ask_expert` | Delegate a hard reasoning task to a separate Qwen3-32B "expert" model (needs a second GPU box) |
| `query_budget` | Query historical budget/spending data from CSV/Excel imports |
| `finance_status` | Current-period budget, spending, XP/levels, synced read-only from a self-hosted Actual Budget server (`ACTUAL_*` in `.env`; works in manual-entry mode without it) |

Enable with `JESS_ADVANCED=true` in `.env` and re-create the orchestrator container.

---

## Tips

- **One thing at a time.** The assistant never gives you a list when one answer will do.
- **No guilt.** Skip anything. Miss a routine. The assistant never makes you feel bad about it.
- **You don't need to check anything.** Everything important comes to you — via speakers, push, or both.
- **"Hey {your wake word}" works from any room** with a configured voice puck.
- **Use the settings page.** It exists so you never have to edit `.env` again.

---

## Where to go next

- **Printable card** — see [`JESS_REFERENCE_CARD.md`](JESS_REFERENCE_CARD.md) or open the HTML version (`jess_reference_card.html`) and print to PDF. It groups commands by *situation* ("I just got home and need to start a routine") instead of by feature, which works better for ADHD recall.
- **Voice puck setup** — [`VOICE_AND_TTS.md`](VOICE_AND_TTS.md) covers ATOM Echo provisioning, Wyoming bridges, and STT config.
- **Google integrations** — [`GOOGLE_INTEGRATIONS.md`](GOOGLE_INTEGRATIONS.md) for Calendar + Gmail OAuth setup.
- **Workouts + meals** — [`WORKOUTS_AND_MEALS.md`](WORKOUTS_AND_MEALS.md) for the gym tracker internals.
- **Memory system** — [`MEMPALACE.md`](MEMPALACE.md) for how the RAG + auto-learning works.
