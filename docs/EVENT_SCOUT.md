# After 5 scout (things to do after work)

Once a week Jess looks at a list of public event pages, picks a few things to do
in the evenings and on the weekend, puts them on a separate **After 5** calendar
and sends a digest: for anyone who finds it hard to decide what to do after
work. Code: `orchestrator/event_scout.py` (module
docstring = the rules). Default off.

## What you see

- **Sunday 17:00** (`EVENT_SCOUT_DAY` / `EVENT_SCOUT_TIME`): a dashboard inbox
  card (+ Web Push "Your After 5 ideas for the week", + Telegram if on) listing
  the week's picks with day, time, place and price (links are on the calendar
  events; the card stays under 2000 characters), then **Playing this
  week** (shows that run all week, e.g. an orchestra's programs), then any
  source that couldn't be read. Jess also says a short version on the speakers
  (`EVENT_SCOUT_SPEAK`; skipped in sleep mode; vacation mode silences it).
- The picks (default up to 6 a week, one per evening) appear in the **After 5**
  calendar on your phone, next to Home. Each event's notes say where it came
  from and how to keep or skip it.
- **Keep one:** on the phone, edit the event and move it to Home. Or tell Jess
  "keep Tuesday" / "keep the symphony one". Once it's on Home it is a normal
  event: countdowns, leave-by alert, briefings.
- **Skip one:** delete it on the phone, or tell Jess "skip Thursday". A skipped
  pick is never suggested again.
- Untouched picks are deleted once they're over.
- If the orchestrator was down at the scheduled time, the run happens about 2
  minutes after it starts again (within 12 hours). A run that fails still posts
  a short card saying so.
- **Dashboard:** an **After 5** card on `/dashboard` lists the week's picks
  (day, time, place, price, a tappable link; three at first, "Show more" for
  the rest) with **Keep** and **Skip** buttons, the same actions as telling
  Jess (Skip asks for a second tap), plus "Playing this week". Hidden while the
  scout is off; the closet kiosk shows it read-only (`GET /api/event-scout`,
  `TECHNICAL_REFERENCE.md` → After 5 scout).
- Chat: "what's on my After 5 list?" (list, with links), "find me something
  this week" (looks again for the next 7 days; at most every 15 minutes after
  a run that worked). "Keep"/"skip" with words that don't clearly name one pick
  get the numbered list back, never a guess.

The calendar `EVENT_SCOUT_CALENDAR` names is **left out of everything else Jess
reads and writes**: no countdowns, briefing lines, busy time or new events for a
pick you didn't keep. That holds with the scout on or off, for as long as the
variable is set (unset by default: then nothing is hidden). To give the
calendar back to Jess, delete leftover picks and unset the variable.

## Setup (owner)

1. Create the calendar once: open the Radicale web page
   (`https://jupiter-amds.tail74fc4a.ts.net:5233/.web/`), log in as yourself,
   **Create new addressbook or calendar** → title `After 5`, type calendar. It
   appears on the iPhone under the existing CalDAV account (Calendars list).
   Jess's login can't create calendars on purpose (docs/CALENDAR.md).
2. Copy the settings: `cp data/event_scout.example.yaml data/app/event_scout.yaml`
   on Jupiter and edit it (sources, interests, avoid words, time windows). It's
   read at every run: no restart.
3. In Jupiter's `.env`: `EVENT_SCOUT_ENABLED=true` and
   `EVENT_SCOUT_CALENDAR="After 5"` (quoted: `.env` is also bash-sourced), then
   `docker compose up -d --force-recreate orchestrator`.
4. Check: ask Jess "find me something to do this week". The reply lists the
   picks (or says what's missing: the calendar, the settings file, a source).

## Settings file (`data/app/event_scout.yaml`)

| Key | Meaning |
|-----|---------|
| `weeknights`, `weekends` | When an event may start, e.g. `"17:00-21:00"`; `off` skips. Weeknights = Mon-Fri. |
| `max_per_week`, `max_per_day` | New picks per week (1-20) and per day (1-5). |
| `interests` | `word or phrase: weight` (1-5). Whole-word match in title (counts double), venue and description. |
| `avoid` | Words or phrases that rule an event out (e.g. `kids`, `online`, `webinar`). |
| `sources` | The pages to read, below. |

Each source has `name`, `kind`, `url`, and optionally `category` (spreads picks
out: each earlier pick in the same category costs 1.5 points), `boost` (base
score, default 1; `0` = only events that match an interest count) and
`max_picks` (per week, default 2).

| `kind` | Reads | Extra keys |
|--------|-------|------------|
| `ics` | an iCal feed (Meetup groups, WordPress "The Events Calendar" sites, park and library calendars, LiveWhale university calendars) | `categories`: keep only events with all of these CATEGORIES (e.g. `Open to the Public`) |
| `jsonld` | a page with schema.org Event JSON-LD (many ticketing and social-dinner sites, Meetup's city page) | |
| `eventbrite` | an Eventbrite search page's embedded data (its JSON-LD has no times) | `organizers`: Eventbrite organizer ids to keep |
| `cards` | event cards with one CSS class: `data-title`/`data-start-date`/`data-end-date`/`data-venue` attributes (an orchestra's concerts page), or a heading + a "Wednesday, Dec 23 - 7 pm" line + "Duration: 2 hours" | `card_class` (required) |
| `shopify` | a Shopify ticket store's `products.json`: date in the product title, time in the ticket option, e.g. "General (7-9PM)" | `variant_match`: words (whole) a ticket option must contain |
| `weekly` | a standing thing with no feed | `weekday`, `time`, `minutes`, `title`, `venue`, `note` |

A listing with dates but no times (date-only, or longer than 20 hours) is a
**run**: it goes under "Playing this week" if it overlaps the week by 12 hours,
never on the calendar.

What tends to work (checked 2026-12-13): iCal feeds; schema.org JSON-LD
listing pages; Eventbrite search pages; Shopify stores; card pages that put
dates in the HTML. What doesn't: sites behind Cloudflare bot checks (403),
pages that build their event list in JavaScript (no events in the HTML), and
sites whose robots.txt disallows the path. A source that stops yielding events
is named in the next digest ("Couldn't read: …"). Some stores rate-limit
(HTTP 429) after many reads in a day; once a week is fine.

## Security and privacy

- Fetches go through `research_helper.fetch_public_raw`: public IPv4 only,
  every redirect re-checked, connection pinned to the checked address, 2 MB cap,
  one gzip layer. Only URLs from the settings file are fetched, never one the
  model or a page supplies. User-Agent `JessEventScout/1.0`.
- No LLM reads the pages: parsing and ranking are code. Event text is
  unescaped, tags dropped, chat-template markup neutralized, one line, capped.
  Links must be plain http(s) (`caldav_calendar.clean_url`).
- The digest is announced as a `briefing` (outside text for `tool_intent`) and
  the tool's results carry an "outside content" frame. `event_scout` keep/skip
  are gated writes (`tool_intent`, family `scout` or `calendar`): after outside
  text in the turn, they run only when your own words ask ("keep Tuesday",
  "skip that one", "drop number 2"; not "keep friday free" or "I'll go"). After
  outside text, other wordings get "want me to put it on your calendar?" first.
- The scout only deletes events whose UID and file name it wrote (`scout-…`)
  and only plain file names directly inside its own calendar
  (`caldav_calendar._inside`: no `/`, `..`, `%` or `\`).
- Page text that reaches a pattern is capped (card text 2000 chars) and every
  pattern is bounded; one malformed event is skipped, one broken page fails
  only its source.
- Logs carry counts, source numbers and kinds only: never titles, venues,
  links, interest words or source names. The settings file lives in
  `data/app/` (not in git, in the nightly state backup) because it says what
  you're looking for.
- State: `scout_suggestions` (uid + dates + kept/skipped, pruned after 180 days)
  and `app_state` key `event_scout_last_digest` (the "Playing this week" lines).

## Monitoring

| Metric | Meaning |
|--------|---------|
| `bgw_event_scout_last_run_timestamp_seconds` | weekly job heartbeat (persisted, `job_heartbeat`) |
| `bgw_event_scout_runs_total{trigger,outcome}` | scheduled / chat runs: ok, no_picks, no_sources, no_calendar, calendar_error, error |
| `bgw_event_scout_picks` | new picks in the last run |
| `bgw_event_scout_source_fetch_total{kind,result}` | ok, empty (layout change?), refused (blocked / HTTP error), timeout, error (unexpected; the WARNING line names file:line) |
| `bgw_event_scout_actions_total{action,result,via}` | chat tool calls (`via="chat"`) and the dashboard card's Keep / Skip (`via="dashboard"`); result `gone` = the card's pick was already kept or skipped |
| `bgw_event_scout_dashboard_reads_total{result}` | the card's reads: ok, no_calendar, calendar_error (its WARNING is logged once per outage, not per poll) |

Alert `EventScoutStale` (quiet Pushover, once a day): the weekly job hasn't fired in 8 days.
Grafana: Brain Gateway → Calendar Sources row → "After 5" panels. A source that
stops yielding events is named in the next digest ("Couldn't read: …").

## Known limits

- iCal feeds aren't expanded: a repeating event shows only its first date.
- Eventbrite search pages show about 20 results, so a busy organizer's later
  events can be missing; the organizer filter keeps the page's own.
- A `cards` card without its own link takes the first link after it.
- Changing `EVENT_SCOUT_DAY` / `EVENT_SCOUT_TIME` mid-week can leave more than
  8 days between runs once, which fires `EventScoutStale` until the next run.
- Shopify dates have no year: the next one on or after a week ago is used.
- Keep re-creates the event on your default calendar (new UID) and then
  deletes the suggestion; if the delete fails the leftover stays hidden and is
  cleaned up after it passes.
- Busy time comes from the merged calendar; if a source can't be read the
  digest says the clash check was incomplete.
