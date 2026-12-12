# Frontend Dashboard

Next.js 14 + Tailwind dashboard (Dark / Light / System theme per device — see Theme below). Docker on Jupiter (port 3001). Auth via the `brain_token` session cookie (derived from `DASHBOARD_TOKEN` by `src/lib/dashboard-auth.ts`, or a read-only kiosk session from `KIOSK_TOKEN`; see Auth below).

## Pages

| Page | Route | What |
|------|-------|------|
| Architecture | `/architecture` | Private (shows live infra status). Interactive animated system diagram (live deployment: power-tiered Helios + smart plug, brain also serves vision, ATOM Echo shown disabled, phone push / monitoring / nightly backups), cluster nodes, data flow, capabilities grid. Node cards come from `CLUSTER_NODES` (`lib/constants.ts`); status from `/api/services` via `lib/node-status.ts` — Jupiter is online while HA or the TTS probe is healthy (a stopped voice shows red on the diagram's TTS node, not the hub offline); Helios counts `model`/`vision`/`stt` only, so the always-on TTS can't make a sleeping Helios look online; a node with no probed services (Saturn, the backup box) shows `unknown`; a known-unreachable box (`power: 'unreachable'`, none today) shows `offline`. Diagram service dots: a down service on a wake-on-demand node (Helios) is amber (asleep), any other down service (the TTS) red |
| Dashboard | `/dashboard` | Private. Calendar, reminders, selfcare today, focus timer, system health, temperature monitoring, finance snapshot |
| Calendar | `/calendar` | Private. Mon–Sun week agenda of the merged calendar (personal CalDAV + work Exchange, tagged "Work") from `GET /api/calendar/range`. Prev/next week + "This week"; today highlighted and scrolled into view, today's finished events dimmed; banner when a source is unavailable; note when the browser timezone differs from Jess's; "Manage calendars" link to `CALENDAR_WEB_URL`. Never shows another week's data under a week's headings. Refreshes every 5 min. Helpers `lib/calendar-week.ts`, hook `useCalendarRange` (`lib/hooks.ts`) |
| Chat | `/chat` | Private. Streaming SSE chat with Jess, routing badges, mic input, spoken replies (speaker toggle, Stop pill, per-message replay, Play selection / Play from here on highlighted reply text), hands-free call mode (AudioLines button), optional 3D avatar (UserRound button; see Chat Avatar below), photo attachments (ImagePlus button; see Chat Photos below), inbox tray of reminders/nudges with Done / Snooze plus briefing/missed-reminder message cards (see Dashboard Inbox + Web Push below). See `docs/VOICE_AND_TTS.md` → Dashboard chat voice replies + Hands-free call mode |
| Home | `/home` | Private. HA controls grouped by room or by type — see Home Controls below |
| Finance | `/finance` | Private. Gamified budget tracker with the Actual Budget sync (read-only; the Light Phone's Budget tool is the one writer), XP/levels, quest board |
| Workouts | `/workouts` | Private. Today's gym plan ("Where are you training?" location picker + "Next in your program" line before generating, flagging an upcoming deload week; per-exercise progression note under the name; exercise names open a how-to modal with photos + steps; "· deload week" in the header; add-exercise picker limited to the location's gear, plus "Create your own…"; under each name "Bodyweight · 30 s per set · rest 45 s between sets") with inline weight/reps inputs per set (no weight box on bodyweight moves; timed sets get a Start/Stop stopwatch + seconds box), a rest countdown bar after each ✓ (keeps the screen awake, shows overtime if the phone slept through the end), "Ask Jess" button, add/remove exercises on today's plan, delete today's workout or any past workout from history, session history |
| Meals | `/meals` | Private. Today's meals with running calorie total, manual log + photo-estimate flow, 7-day bar chart |
| Pantry | `/pantry` | Private, gated on `pantry_enabled`. Tabs "What I have" (inventory by location, use/out/edit, "Still have these?" tray, add form with barcode scan), "Meal plan" (`PlanTab`: inline diet settings card `DietSettingsCard`; generate → poll → draft with warnings, missing-ingredient checklist where unticked = "already have", accept/discard (discard confirms, then a notice; a generation stuck >10 min gets "Cancel it"), per-meal swap (one at a time), 👍/👎 ratings; active plan view) and "Stock-take" (kind picker Fridge/Freezer/Pantry/Spice Rack/Receipt; 1–8 photos → poll → review checklist → commit. Receipt review: store · date · $total, printed text per line, "remembered" badge, restock "Add N"/"set back to full", grocery "ticks off …", location per new line, collapsible Not-food, sticky Save bar, "Nothing to add — discard"; duplicate-photo 409 offers "Open it" when the earlier scan is still open, else "Scan it anyway"). `?tab=scan` / `?tab=plan` deep-link. See `docs/PANTRY.md` |
| Shopping | `/shopping` | Private. Lists with per-list filter; items show meal-plan `amount`. Tapping ticks an item into a "Bought" section (last 7 days, newest first; whole-row tap moves it back) with a 6 s "Bought X · Undo" bar. "Clear bought" (bottom, confirm) deletes all checked items of the list via `DELETE /api/shopping/checked`. Delete X always visible on touch screens. Empty states "Your list is empty" / "Everything's in the cart". Logic: `frontend/src/lib/shopping.ts` (`splitShopping`) |
| Settings | `/settings` | Private. Left-rail tab switcher over nine server-backed panels (Identity & Tone, Selfcare Nudges, Quiet Hours, Vacation Mode, Routines, Speakers, Voice Style, Recurring Reminders, Workouts) and two per-device ones (Appearance, Notifications). Each server-backed panel has a shared `SaveBar`, except Vacation Mode (one switch, applied at once); switching tabs while a panel is dirty triggers a confirm guard so unsaved edits aren't silently lost. Backed by `/api/config/*` via `lib/settings-api.ts` (typed client, mirrors `finance-api.ts` shape; goes through `/api/proxy` for bearer injection). See Settings below |
| Documents | `/documents` | Private. Document vault list; download/delete buttons always visible on phones (hover-only on desktop is gone), each with an `aria-label`. Downloads go through the proxy as attachments (see API Proxy Notes). Upload modal: "Take photo" (camera, `capture=environment`) + "Choose file"; JPEG/PNG/WebP/HEIC are re-encoded client-side (`lib/image-resize.ts`: 2048 px JPEG, EXIF/GPS stripped; if decode fails the original is NOT uploaded), previewed, named `scan-YYYY-MM-DD.jpg`, and sent to `POST /api/documents/suggest-name` — returned title/category pre-fill only fields the user hasn't typed in; a newer photo aborts the older suggestion; Save posts to `/api/documents`. Other files (PDF/TIFF/txt) keep filename-based titles. Suggestions need Helios awake (no wake) |
| Personal Facts | `/personal-facts` | Private. Read-only peek at the meds/projects/profile the model reads from the YAML source of truth (`GET /api/config/personal-facts`) |

## Auth

- **Single token check:** `src/lib/dashboard-auth.ts` (`COOKIE_NAME`, `expectedDashboardToken()`, `expectedKioskToken()`, `dashboardSessionKind()` → `'full' | 'kiosk' | null`, `isValidDashboardSession()` = full only) — used by middleware, the `/api/proxy` route, `lib/auth.ts` (`currentSession()`), login/logout routes and the `(private)` layout. Don't re-read `DASHBOARD_TOKEN` / `KIOSK_TOKEN` anywhere else. New code that checks a session uses `isValidDashboardSession()` unless it means to admit the kiosk.
- **Session cookie ≠ password:** `brain_token` = HMAC-SHA256(key `DASHBOARD_TOKEN`, message `brain-gateway-dashboard-session-v1`), Web Crypto (Edge-safe), constant-time compare. Changing `DASHBOARD_TOKEN` (or bumping the `-v1` label) logs every browser out; the first deploy of this scheme logged out all pre-existing raw-password cookies once.
- **Kiosk session (read-only, for unattended screens):** same `brain_token` cookie, value HMAC-SHA256(key `KIOSK_TOKEN`, message `brain-gateway-kiosk-session-v1`). Off unless `KIOSK_TOKEN` is set, ≥ 24 chars, not equal to `DASHBOARD_TOKEN`, and `DASHBOARD_TOKEN` itself is valid. `/login` never sets it and `KIOSK_TOKEN` is not a password; the closet kiosk's `scripts/jupiter-kiosk/make_logins.py` derives it (repeats the label + length rule; `tests/test_jupiter_kiosk_logins.py` compares them with `dashboard-auth.ts`) and checks the live frontend answers 200 on `/dashboard` and 403 on `/chat` + an unlisted proxy GET. What it may do is an allow-list in `src/lib/kiosk-session.ts`: `KIOSK_PAGES` = `/dashboard` only (middleware answers every other protected path with a plain-text `403`, not a login redirect), `KIOSK_PROXY_GETS` = the exact path + query of each GET the dashboard page makes; any other path, query or method is `403 {"error":"Not allowed for this screen"}`, nothing fetched (decoded segments holding `/ \ ? # %` never match). Refusals log `[PROXY] Kiosk session refused` (`route` = first two segments, plain names only else `?`, `method`, `suppressed`) once per route + method, then at most every 10 min with the count left out; page refusals aren't logged (Next's viewport prefetch of the `/tasks` + `/finance` card links gets a quiet 403 on every kiosk load). A `KIOSK_TOKEN` that is set but ignored logs `[AUTH] KIOSK_TOKEN is set but ignored` once per process (`reason` only). The `(private)` layout also hides the sidebar + tab bar for a kiosk session. Changing `KIOSK_TOKEN` logs out only kiosks. **Adding a dashboard card:** `src/lib/kiosk-session.test.tsx` renders `(private)/dashboard/page.tsx` and fails until its calls match `KIOSK_PROXY_GETS` — add the new GET there only if a screen in the closet may show it. Compose passes `${KIOSK_TOKEN:-}`.
- **Secure flag:** set when `x-forwarded-proto` is `https` (Tailscale Serve) or `COOKIE_SECURE=true` (`src/lib/secure-cookie.ts`). `COOKIE_SECURE` is not passed through `docker-compose.yml` today — add it to the frontend `environment:` to use it.
- **Fail closed:** `DASHBOARD_TOKEN` unset, empty or `'changeme'` → nothing authenticates. `/login` (server page, `force-dynamic`) shows "not configured" up front; `POST /api/auth/login` returns 503 with a fix-it message (400 on malformed JSON, 401 on wrong password). Compose passes `${DASHBOARD_TOKEN:-}` (no default).
- **Login form:** client component `src/app/login/LoginForm.tsx`; handles 403/429, error text is `role="alert"`. Logout is a plain form POST → `303` to `/login`.
- **Login rate limit** (`src/lib/login-rate-limit.ts`, in-memory — `docker compose up -d --force-recreate frontend` clears it): attempt is reserved before the hash compare (parallel bursts can't bypass); 5 failures / 15 min per client (keyed on the LAST `X-Forwarded-For` hop — Tailscale Serve sets it to the real tailnet peer) and 30 failures / 15 min global (direct `:3001` can forge XFF); over limit → `429` + `Retry-After`. Successful logins never count against the global cap. Known trade-off: anyone who can reach `/login` can block NEW logins for 15 min; existing sessions are unaffected.
- **CSRF guard** (`src/lib/same-origin.ts`): proxy writes (`POST/PUT/PATCH/DELETE`) and `POST /api/auth/login|logout` require `Sec-Fetch-Site: same-origin|none`, or — when that header is absent — an `Origin` matching the request host; otherwise `403`. Needed because `SameSite=Lax` treats every Jupiter port and every `*.ts.net` node as same-site. **Rule: orchestrator GET routes must stay side-effect-free** — the proxy does not CSRF-check GET.
- **Expired session:** `src/components/providers/SessionExpiredWatcher.tsx` (mounted in the `(private)` layout) sends a page whose `/api/proxy` call returns 401 to `/login?redirect=<current path>`.
- **Logging** (`src/lib/server-log.ts`): content-free JSON lines `{ts, level, logger:"frontend", msg}` for proxy 403/502 (`[PROXY] …`) and login 403/429/failed (`[AUTH] …`); route logged as its first two path segments only.
- `(private)/layout.tsx` also redirects to `/login` server-side when the cookie is invalid (defense in depth for a page missing from the middleware lists; no `?redirect=` there). Private pages therefore render dynamically.
- `src/middleware.ts` redirects requests without a valid `brain_token` cookie to `/login?redirect=<path+query>` (307) — the query is kept so deep links like `/pantry?tab=scan` survive re-login.
- **Non-page paths:** `/avatar` (the chat avatar model) is also in both lists so the `.vrm` needs the cookie; it isn't a `(private)/` route, which `middleware.test.ts` allows.
- **Adding a page under `(private)/`:** add it to BOTH `PROTECTED_PATHS` in `src/lib/protected-paths.ts` (shared by middleware + login page; `middleware.ts` re-exports it) and `config.matcher` in `src/middleware.ts` (matcher must be a static literal — Next can't derive it from the array). The `(private)` route group does not protect anything on its own.
- **Login redirect:** `safeRedirect()` (`src/lib/protected-paths.ts`) honours `?redirect=` only if it parses (WHATWG URL) to a same-origin path under a protected route with no encoded `%2F`/`%5C`; anything else (`//host`, `javascript:`, unprotected paths) goes to `/dashboard`. Blocks open redirect / `javascript:` URLs on `/login`.
- `src/middleware.test.ts` (vitest) enforces this: every top-level `(private)/` route (nested route groups included) must be in both lists, the lists must match, anonymous/wrong-token requests redirect (with query preserved), a valid cookie passes. With a kiosk cookie: `/dashboard` passes, every other `(private)/` route and protected path is `403`, and a disabled `KIOSK_TOKEN` makes it a login redirect. `src/lib/protected-paths.test.ts` covers `safeRedirect`. Runs in CI (`lint-frontend` job → `npm test`); locally `cd frontend && npm test`. `src/lib/dashboard-auth.test.ts` covers the placeholder/fail-closed rules and both derived cookies (kiosk ≠ full, kiosk off rules); `src/lib/kiosk-session.test.tsx` the allow-list + the page-call sync; `app/api/proxy/[...path]/route.test.ts` that a kiosk reaches only the allow-listed GETs and no write reaches `fetch`; `same-origin.test.ts`, `login-rate-limit.test.ts`, `content-disposition.test.ts`, `app/api/auth/{login,logout}/route.test.ts` cover the rest.

## Theme

Colors, font and radius come from the suite theme (`theme/tokens.json` → `python3 theme/build.py`; shared with Homepage, Home Assistant and Grist — see `theme/README.md`). Never hand-edit the generated `src/styles/tokens.css` / `src/styles/theme-meta.ts`; CI job `check-theme` ("Suite Theme In Sync") regenerates and fails the deploy on drift.

- **Colors:** `tokens.css` defines RGB-channel vars (`--c-*`) per `[data-theme]`; `tailwind.config.ts` maps them as `rgb(var(--c-x) / <alpha-value>)`, so opacity modifiers work (`bg-brand/10`). Use semantic classes (`bg-surface`, `text-muted`, `text-success`, `border-line`), not raw palette classes. `line` / `line-subtle` / `line-strong` are fixed-opacity (no `/NN`); for a stronger explicit-opacity border use `ink` (`border-ink/30`). Text on brand fills: `on-brand`. Also `--glow`, `--shadow-*`, `--radius-*`.
- **Dark / Light / System:** per device, cookie `jess-theme` (`dark` default, `light`, `system`; `src/lib/theme.ts`, server read `theme.server.ts`). Root `app/layout.tsx` renders `<html data-theme>` from the cookie (no flash) plus the per-theme `theme-color` and Apple `statusBarStyle`. Picker: Settings → Appearance (`components/settings/AppearancePanel.tsx`).
- **iOS caveat:** the home-screen app's status-bar style is fixed when it is added to the Home Screen. Switching Dark ↔ Light/System needs remove + re-add, which drops that device's Web Push subscription (re-enable in Settings → Notifications). The panel says so.
- **Segmented controls:** shared `.segmented` / `.segmented-item` / `.segmented-item-active` (`globals.css`) — finance tabs, pantry tabs, `/home` Rooms/Type.
- **Branding:** the assistant name (title, PWA manifest, login heading, sidebar wordmark) comes from `assistant_name` in `/api/config/identity` via `src/lib/branding.server.ts` (`getAssistantName()`, 60 s revalidate, 2 s timeout, falls back to `Jess`). No hard-coded product name.

## Dashboard Widgets

- **Budget card** -> clickable, links to `/finance` page
- **System Health card** -> clickable, opens Grafana Brain Gateway Overview dashboard over HTTPS (Tailscale Serve; login required, tailnet only)
- **Calendar card** -> shows merged phone+Google calendar events with source label
- **Reminders card** -> pending reminders with complete action
- **Focus timer card** -> current session with start/stop controls
- **Temperature card** -> server closet vs room ambient temp (`sensors.ambient`; it read `kitchen` and always showed "--" before), heat delta, estimated cooling cost. Colours, bar ticks and badge follow `thresholds.{warning,critical}` from `GET /api/temperatures` (the same profile bands the closet announcements use; `src/lib/temp-band.ts`, falls back to 80/85 if absent). A sensor with no numeric reading shows "No reading"
- **Progress card** -> today's stats (tasks completed, focus minutes, brain dumps), 7-day bar chart, active streaks with flame icons, weekly trend arrow. Polls `/api/progress/today`, `/api/progress/week`, `/api/progress/streaks` every 60s
- **Announcement History card** -> recent TTS announcements with type color-coding, speaker name, success/failure icons, stats bar (success count, failures, fallbacks, avg latency). Polls `/api/announcements/history` and `/api/announcements/stats` every 30s
- **Selfcare Today card** -> today's medication/meal/water/movement counts + last-seen-ever timestamps for each. Expandable rows show today's individual entries. Mounted between Reminders and Focus Timer. Polls `/api/selfcare/today` every 30s

## Mobile Navigation

One nav list, `src/lib/nav.ts` (`NAV_ITEMS`, `isNavActive`): the desktop sidebar (`components/layout/Sidebar.tsx`, client, shows the active page) lists all of it in order; the mobile bottom bar (`<md`, translucent) shows the items flagged `primary` — Dashboard, Chat, Tasks, Meals, Workouts — plus a "More" button that opens a sheet with the rest (the rest, plus Sign Out) as a slide-up sheet. Add a page by adding one `NAV_ITEMS` entry. Active page is signaled by both color and a top brand bar so it's readable at kiosk distance. Sheet closes on Escape, backdrop click, X button, or route change; body scroll is locked while open. Honors iOS safe-area; active links use `aria-current="page"`; sheet is `role="dialog"` with `aria-modal="true"`. Implemented in `frontend/src/components/layout/MobileNav.tsx` (client component); both navs are mounted from `frontend/src/app/(private)/layout.tsx`, except in display mode (below).

**Display mode.** The `(private)` layout leaves out both `<Sidebar>` and `<MobileNav>` when the request carries the cookie `__Host-jess_display` with exactly the value `kiosk` (`DISPLAY_COOKIE` + `isKioskDisplay()` in `src/lib/display-mode.ts`, read server-side by `isKioskDisplayRequest()` in `src/lib/display-mode.server.ts`; any other value keeps the normal layout). No UI switch: only the closet kiosk on Jupiter sets it, in its own browser profile (`hide_nav` in `/etc/jupiter-kiosk/kiosk.json`, see `scripts/jupiter-kiosk/README.md`; `kiosk.py` `DISPLAY_COOKIE` must match). Cosmetic only — the cookie grants nothing, every route still needs a session, and `<main>` keeps its padding. A kiosk session (Auth → Kiosk session) hides both menus by itself, cookie or not; what limits the kiosk is that session, not this cookie. The `__Host-` prefix stops another tailnet host from planting it (Domain=`tail74fc4a.ts.net`) to strip a phone's menus. Tests: `src/lib/display-mode.test.ts`, `src/app/(private)/layout.test.tsx`.

**Feature-flag nav gating.** The Workouts, Meals, Pantry, and Finance nav links are conditional on runtime flags so disabled features don't leave dead 404 links. The server layout (`(private)/layout.tsx`) fetches `GET /api/config/features` via `getFeatureFlags()` in `lib/features.server.ts` (direct orchestrator call with the `API_TOKEN` bearer — not through `/api/proxy`, which needs the browser auth cookie a server component doesn't carry; fails open to "show all" if the orchestrator is unreachable). It passes `flags` to `<Sidebar>` and `<MobileNav>`, which both filter `NAV_ITEMS` with the pure `isNavItemEnabled(href, flags)` predicate (`lib/features.ts`). The fetch has a 2 s timeout. Mapping: `/workouts`→`workouts_enabled`, `/meals`→`meals_enabled`, `/pantry`→`pantry_enabled`, `/finance`→`jess_advanced`. Hiding the link isn't a security boundary (the orchestrator routes 404 / are unmounted regardless) — it's UX. As defense for direct URL hits, each feature's route `layout.tsx` (`workouts/`, `meals/`, `pantry/`, `finance/`) wraps its children in the async server component `<FeatureGate flag="..." label="...">` (`components/layout/FeatureGate.tsx`), which renders `<FeatureDisabled>` instead of the page when the flag is off. Finance's pre-existing client tabs/provider were moved to `finance/FinanceShell.tsx` so `finance/layout.tsx` could become the server gate. Flags are read with `next: { revalidate: 30 }`, so a flag flip surfaces within ~30s (or a dev-server restart) — they're env-var driven and only change on an orchestrator restart anyway.

**Full-height pages.** `<main>` in `(private)/layout.tsx` reserves bottom padding for the fixed MobileNav (`calc(5rem + env(safe-area-inset-bottom))` below `md`). Pages that fill the viewport (chat, documents) must use the `.page-viewport` class (`globals.css`, `@layer components`: `100dvh` with `vh` fallback, minus `<main>`'s padding) — not `calc(100vh …)`, which hid the chat input behind the nav on phones. Its offsets are coupled to `<main>`'s padding; change both together. The root `viewport` export sets `viewportFit: 'cover'`, so `<main>`, the Sidebar, MobileNav, `/login` and `.page-viewport` pad for `env(safe-area-inset-*)` (top/bottom/left/right) themselves — new full-bleed elements must too.

## Chat Avatar

Optional 3D talking avatar on `/chat`. Off by default.

- **Toggle:** header button (UserRound icon, `aria-label="Jess avatar"`, `aria-pressed`), persisted in localStorage `chat:avatar`.
- **Layout:** panel above the messages, shrinks before them (`basis-[34%] max-h-[36dvh]`, `42dvh` on md+); hidden when viewport height ≤ 500px (phone landscape / keyboard open).
- **Rendering:** `components/chat/JessAvatar.tsx` — three.js `0.186.1` + `@pixiv/three-vrm` `3.5.5` (exact pins; `@types/three` dev), lazy-loaded via `next/dynamic` `ssr:false`, so `/chat` first-load JS is unchanged. Runs on the viewer's device GPU (no server GPU, no backend routes/metrics/env vars, no extra TTS calls).
- **Behaviour:** blinks, breathing, gaze, per-state body language + rim/halo colour for `idle | listening | thinking | speaking` (derived in `chat/page.tsx` from `speech.status`, `call.phase`, streaming). Honours `prefers-reduced-motion`. 30 fps when not speaking, full rate while speaking; rAF stops in hidden tabs. WebGL context loss / render errors → "couldn't load" message. Toggle-off disposes everything (`VRMUtils.deepDispose` + `renderer.forceContextLoss`).
- **Lip-sync:** `lib/lipsync.ts` decodes each TTS clip offline (one reused `OfflineAudioContext`) into a 50 fps viseme track (FFT spectral centroid → `aa`/`ih`/`ou`; per-clip loudness normalisation at the 65th-percentile voiced level; absolute noise floor keeps hiss closed; ~100 ms release closes the mouth between words). The avatar samples it with the reply `<audio>` element's `currentTime`. Clips arrive via `lib/speech-clip-bus.ts` (pub/sub), emitted by `ElementPlayer.play()` in `hooks/useTTSPlayback.ts`. The shared `<audio>` element is deliberately NOT routed through Web Audio (iOS gesture-unlock/playback).

**Model file:** `frontend/public/avatar/jess.vrm` — operator-supplied, gitignored (`frontend/public/avatar/*.vrm`). A fresh clone has none → panel shows a "No avatar model yet" hint.

1. Design in VRoid Studio (or use any VRM; the pixiv `VRM1_Constraint_Twist_Sample` is redistributable as a placeholder).
2. Export `.vrm` self-contained; strip author/contact meta.
3. Place at `frontend/public/avatar/jess.vrm` in the checkout (the Docker build context includes untracked files).
4. Rebuild: `docker compose up -d --build --force-recreate frontend`. Swapping models = replace the file + rebuild.

**Auth:** `/avatar` is in `PROTECTED_PATHS` + `config.matcher` (see Auth) — the model may be a personal likeness, so it needs the dashboard cookie.

**Known limits:**
- The `.vrm` is baked into the local frontend image — don't push that image to a registry.
- Not backed up by anything; keep your own copy of the source/export.
- Verified in headless Chromium only, not yet on a real iPhone.

## Home Controls (`/home`)

Reads `GET /api/ha/entities` (allowed, non-denied, not hidden in HA); every control sends structured `POST /api/ha/command` `{entity_id, service, data}`, held to the chat tool guard (`ha_guard.py`). Shapes: `TECHNICAL_REFERENCE.md` → Home Assistant.

| Area | Behavior |
|------|----------|
| Grouping | Segmented control: **Rooms** (one section per HA area; entities without an area under "Other") or **Type** (per domain). Rooms falls back to Type when `rooms_available` is false. Rooms collapsed by default; open sections + mode persisted in localStorage `home.open` / `home.mode` |
| Lights | Tiles: tap toggles; brightness slider (`turn_on` + `brightness_pct`, debounced) when `supports_brightness`; room-name prefix stripped from the label. Per-room "Lights off" |
| Scenes | One-tap chips (`scene.turn_on`); first 6 shown, then "N more" |
| Media | Play/pause only when playing/paused; power on/off; volume slider (`volume_set`, debounced); current title |
| Switches / fans | Toggle rows |
| Climate | Current temp + setpoint with −/+ (`set_temperature`) |
| Covers / locks | Read-only (open/unlock refused by the guard anyway) |
| Device settings | HA `config`/`diagnostic`-category entities, collapsed card. The only place they can be changed — chat and the NLP path refuse them (`ha_guard`, `allow_device_settings`) |
| Unavailable | `unavailable`/`unknown` entities, collapsed card (never-activated scenes, state `unknown`, stay with the scenes) |

- Optimistic updates with rollback on failure; plain-language per-control errors mapped from 401 / 403 (guard refusal) / 404 (unknown entity) / 502 (HA unreachable).
- Reconcile fetch 1.5 s after a command; 20 s poll while the tab is visible.
- `state_ok: false` or a failed fetch → banner "Can't reach Home Assistant — showing last known state".

Files: `frontend/src/app/(private)/home/page.tsx`, `frontend/src/components/home/{HomeContext,SectionCard,LightTile,SceneChips,MediaRow,ToggleRow,ClimateRow,CollapsedList}.tsx`, grouping logic `frontend/src/lib/home-groups.ts`. Tests: `lib/home-groups.test.ts`, `components/home/LightTile.test.tsx` (vitest).

## Chat Photos

The ImagePlus button in the chat input opens the photo picker (on iPhone: Take Photo / Photo Library — no `capture` attribute, so both are offered). Up to 3 photos per message (the orchestrator's `MAX_IMAGES_PER_REQUEST`).

- **On the device:** `lib/chat-photos.ts` `preparePhoto` re-encodes each photo one at a time via `lib/image-resize.ts` — 1280px JPEG q0.8, falling back to 1024px q0.65, max 1.5 MB per photo (a busy 12 MP shot at 1280px is often 300–600 KB; 200 KB rejected real iPhone photos). Re-encoding strips EXIF/GPS; a photo the browser can't decode is refused, never sent as the original.
- **Wire format:** the current turn is sent as OpenAI parts (`text` + `image_url` data URIs) to `/v1/chat/completions`; `cloud_brain._process_vision` describes each photo on the Helios brain (`VISION_*`) and replaces the parts with text before the loop. No new backend route.
- **Sent once:** earlier turns and the saved conversation carry a `[Shared a photo]` / `[Shared N photos]` marker (`lib/chat-history.ts`), never the image — the orchestrator would otherwise re-analyse every old photo each turn. Thumbnails show in the bubble for the current page session only.
- **Photo turns skip the HA fast-path** (`orchestrator/tests/test_image_parts_never_forwarded.py`) and `_last_user_text` returns only the turn's own text (never the previous message's, never the framed PHOTO block text) — `orchestrator/tests/test_photo_turn_routing.py`, `test_vision_path_hardening.py`.
- **Input row:** the right-hand slot is Send while there is text or a photo, otherwise the hands-free call button (keeps the row 3 buttons wide on a phone, and stops call mode from unmounting the input with photos waiting). A mic message sends the waiting photos too ("what's this?").
- **Known limits:** with Helios asleep the photo is not analyzed — the reply is the brain-asleep message (plus the wake, if enabled) asking to re-send the photo once Helios is up (dashboard and Telegram); a follow-up about an older photo relies on the `analyze_image` tool, which only re-reads the most recently sent image. Photo text reaches the brain inside the user turn, neutralized and framed as untrusted `PHOTO CONTENT` (named in the EXTERNAL CONTENT IS DATA rule — a soft, prompt-level protection, not a control), is stripped from intent routing / fast path, and never reaches auto-learn — see `TECHNICAL_REFERENCE.md` → Vision.

## Settings (`/settings`)

`frontend/src/app/(private)/settings/page.tsx` + `components/settings/*Panel.tsx` + `lib/settings-api.ts`. Backend: `orchestrator/routes_config.py` (`/api/config/*`, bearer-gated, reached through `/api/proxy`); API shapes and the `recurring_reminders` / `config_changes` tables: `TECHNICAL_REFERENCE.md` → Settings, SQLite Schema. Settings is in the desktop sidebar and in the mobile More sheet, not in the primary tab bar.

| Panel | Backend | Stored in / what it changes |
|-------|---------|-----------------------------|
| Identity & Tone | `/api/config/identity` | `assistant_name`, `user_name`, `adhd_mode`, `tone_preference`, timezone. Written to `/app/data/user_profile_overrides.yaml` (`USER_PROFILE_OVERRIDES_PATH`), never to the base `user_profile.yaml` (mounted `:ro`). `reload_profile()` mutates the profile singleton in place, so `shared.profile` users see the change without a restart. `prompt_builder._resolve_tone(user, profile)`: `adhd_mode=False` → neutral tone block; else `tone_preference` `warm` / `balanced` / `direct` → that preset; else `get_tone_constraint(user)` |
| Selfcare Nudges, Quiet Hours | `/api/config/selfcare`, `/api/config/quiet_hours` | One YAML, `/app/data/selfcare_schedule.yaml` (`SELFCARE_SCHEDULE_PATH`). `selfcare_manager._check_*` reads it at call time (enabled, interval, active hours, quiet hours incl. the day-of-week filter `is_quiet_day`); it replaced the old hard-coded 9am–9pm meal window and the env-var intervals |
| Routines | `/api/config/routines` | Morning/evening: `display_name`, `trigger.time`, `trigger.days`, `speaker`, `nudge_delay_minutes`, `nudge_max`, `auto_skip`, and per step `id` / `label` / `est_minutes` / `skippable`. Per-routine `nudge_max` / `auto_skip` override the global `ROUTINE_NUDGE_MAX` / `ROUTINE_AUTO_SKIP`; `routine_manager._deliver_nudge` reads them off the `RoutineSession`, with the globals as fallback. `routines_config.merge_with_existing()` keeps the power-user step fields the panel doesn't show (`ha_action`, `fallback_*`, `include_calendar_summary`, `calendar_days_ahead`). PUT calls `reload_routines_and_reschedule()`, which re-registers the `routine_<id>` APScheduler crons live and drops jobs of deleted or turned-off routines. No active days selected = the routine is off (never scheduled): the panel says so under the day buttons ("turns off when you save" until saved) and marks the routine's tab "(off)"; GET shows invalid YAML days as off too. Rules: `jess-features/F-006-routine-scaffolding.md` → When a scheduled trigger fires |
| Vacation Mode | `/api/config/vacation` | One switch, applied at once (no Save bar): while on, nothing Jess does reaches the house speakers, until it's switched off (sleep mode, by contrast, ends every morning). Stored in `app_state` (`vacation_mode.py`, whose docstring lists what it silences and what it leaves alone); audited as panel `vacation`. The tab rail reads "ON: speakers are silent" while it's on |
| Speakers | `/api/config/speakers` | Announcement category → HA `media_player.*` (one, or a comma list), `/app/data/announcement_routes.yaml`. Autocomplete from `GET /api/config/speakers/discover` (`announcement_routes.discover_ha_speakers()`; empty list on failure, free text still works). Routing, legacy env fallbacks and dead-speaker skip: `docs/VOICE_AND_TTS.md` → TTS Pacing + Speaker liveness |
| Voice Style | `/api/config/voice_style` | Default TTS style per chat mode and announcement type; clears the chat-set override (`VoiceStylePanel.tsx`). `docs/VOICE_AND_TTS.md` → Voice style |
| Recurring Reminders | `/api/config/recurring_reminders` | croniter rules in the `recurring_reminders` table. `recurring_reminders.expand_due_reminders()` (job `recurring_reminders_expand`, every 5 min) turns due rules into one-shot `reminders` rows, 14 days ahead, and auto-disables a rule whose cron never fires (`0 0 30 2 *`) |
| Workouts | `/api/workouts/{program,locations}` (not `/api/config/*`) | Weekly program + workout locations (`WorkoutsPanel.tsx`). Tab hidden when `workouts_enabled` is false. `docs/WORKOUTS_AND_MEALS.md` |
| Appearance, Notifications | none (per device) | Theme cookie (Theme above); Web Push on/test/off (Dashboard Inbox + Web Push below) |

**Write rules (keep them for any new panel):** every YAML write goes through `config_writer.atomic_write_yaml()` (tmpfile + `os.replace` + fsync), and every successful write appends a redacted before/after diff to the `config_changes` table via `config_writer.log_config_change(panel, before, after)`.

**Tests:** `orchestrator/tests/test_routes_config.py`, `test_routines_config.py`, `test_selfcare_schedule.py`, `test_announce_speaker_liveness.py`, `test_vacation_mode.py`; `frontend/src/components/settings/*.test.tsx`.

## Finance System (Actual Budget sync)

- Read-only sync from the self-hosted Actual Budget server (`ACTUAL_*` env vars — `docs/ENV_VARS.md` → Finance; API — `TECHNICAL_REFERENCE.md` → Finance). Replaced YNAB 2026-10-02. Unconfigured = manual-entry mode (pages still work). Server: `actual/` compose project (26.11.0 digest-pinned), nightly backup — `docs/BACKUP.md` → Actual Budget.
- Client: `lib/finance-api.ts` (`getSyncStatus`, `triggerSync`, `getBudgetCategories`, `updateCategoryMapping`, `resetSync`; errors surface the backend `{error}`), types in `lib/finance-types.ts` (`BudgetSyncStatus`; `Transaction.source` = `actual` | `ynab` (legacy) | `manual`).
- Quest board: Sync button shown whenever the sync is configured (even after a failure); a failed last sync shows "Last sync failed" linking to Finance settings; 409 → "Sync already running".
- Refused syncs (mass-delete guard: a snapshot that would remove ≥ 20 and > 50 % of the window's synced rows is applied not at all): shown like any failure — quest board "Last sync failed", settings card "Last sync failed" + the `refused: …` `last_error` text, Sync Now gets a 502 with that text; the Quest Board stays at the last good sync. There is no accept button: if the deletion is real, `POST /api/finance/sync/accept-deletions` (curl, `COMMANDS.md` → Finance). **Not** the settings page's Reset Sync — despite its confirm text ("re-import them on the next sync"), reset deletes every synced row incl. months before the `ACTUAL_SYNC_MONTHS` window (never re-imported) and every discretionary override.
- Finance settings: Actual connection card, `last_error` alert, per-category discretionary mapping (grouped as in Actual, with budgeted/spent/balance). A `month_stats_failed` degraded sync shows every category's figures as 0 (the sync still counts as connected; `BudgetSyncDegraded` alerts on it).
- Transactions: source filter All / Synced / Manual; synced rows badged Actual or YNAB (legacy history). Discretionary dot toggles via `reclassifyTransaction` → `POST /api/finance/transactions/reclassify` (`{id, is_discretionary}`); on synced rows the choice is stored as a per-transaction override that sticks through syncs (clicking back to the category's mapping clears it); failures show an inline error.
- Gamified: XP for under-budget months, levels, streaks, quest board. Health bar remaining = Actual's Fun Money category balance (`ACTUAL_FUN_MONEY_CATEGORY`); a sync that can't read that balance (degraded `month_stats_failed` / `fun_money_missing`) leaves the current month's budget as it was.
- SQLite persistence at `/app/data/finance.db`

## First-Boot Setup (no web wizard)

The web `/setup` wizard was deleted before v1.0.0. `frontend/src/app/setup/`, `frontend/src/components/setup/`, and `frontend/src/lib/setup-api.ts` are all gone. The 7-step browser flow (Welcome / Identity / Model / Voice / Push / Integrations / Selfcare / Review) was replaced by the 2-question express CLI wizard at `scripts/setup.sh`, which calls the same `/api/setup/*` and `/api/config/*` endpoints over `localhost:8888`. Post-install configuration of every panel (Identity, Selfcare, Quiet Hours, Routines, Speakers, Recurring Reminders) happens via `/settings`.

The `/api/setup/*` backend endpoints (`status`, `hardware`, `complete`, `env`, `env/validate`) still exist with the same first-boot-only kill-switch (HTTP 410 after `/complete`) — see `CLAUDE.md` Notes → "Setup-wizard backend".

## API Pattern

All client-side API calls go through `/api/proxy` prefix -> Next.js auth middleware -> orchestrator `:8888`. Proxy behaviour (path allow-list, CSRF, response handling): see API Proxy Notes below.

## Deploy

```bash
# On Jupiter (or via SSH)
docker compose up -d --build --force-recreate frontend
```

**Note:** `npm run build` on host does NOT update the Docker container. Must rebuild the Docker image.

- The container must listen on all interfaces (`HOSTNAME=0.0.0.0`, set in both `frontend/Dockerfile` and `docker-compose.yml`). It is on two networks (`gateway-net` + `frontend-probe-net`), and Next.js standalone otherwise binds to the container-id hostname, which resolves to only one of them — a deploy on 2026-10-18 left the dashboard unreachable that way. The CI health check retries both services for up to ~90 s each on `127.0.0.1` and fails the deploy if either stays down (`docs/DEV.md` → CI and auto-deploy).

## Key Files

- `frontend/src/components/architecture/SystemDiagram.tsx` — Interactive animated SVG system architecture diagram
- `frontend/src/components/dashboard/TemperatureCard.tsx` — Server closet temperature monitoring widget
- `frontend/src/components/dashboard/ProgressCard.tsx` — Daily stats, 7-day bar chart, streaks with flame icons
- `frontend/src/components/dashboard/AnnouncementHistoryCard.tsx` — TTS announcement history with type color-coding and stats
- `frontend/src/components/dashboard/SelfcareTodayCard.tsx` — Today's selfcare log (medication/meal/water/movement) with last-seen timestamps and expandable entry rows
- `frontend/src/lib/nav.ts` — The one nav list (`NAV_ITEMS`, mobile `primary` flag, `isNavActive`)
- `frontend/src/components/layout/Sidebar.tsx` / `MobileNav.tsx` — Desktop sidebar + mobile bottom bar (primary tabs + More sheet); used by `(private)/layout.tsx`
- `frontend/src/lib/display-mode.ts` / `display-mode.server.ts` — Kiosk display cookie (`__Host-jess_display=kiosk` hides both navs); see Mobile Navigation → Display mode
- `frontend/src/lib/theme.ts` + `components/settings/AppearancePanel.tsx` — Theme cookie + picker; see Theme
- `frontend/src/lib/branding.server.ts` — Assistant name for title/manifest/login/wordmark
- `frontend/src/app/(private)/chat/page.tsx` — Chat page: SSE streaming, mic (walkie-talkie: mic-sent messages always get a spoken reply), speaker toggle (localStorage `tts_enabled`, default off), header Stop pill, sr-only aria-live voice-status region, call-mode wiring; a failed conversation-create no longer leaves the input disabled
- `frontend/src/hooks/useVoiceCall.ts` — Hands-free call loop: listen (MediaRecorder, 3 s gapless restarts) → release mic → STT → send as voice message → wait for spoken reply → re-acquire mic → listen (mic closed during replies — iOS playback quality); end conditions in `docs/VOICE_AND_TTS.md` → Hands-free call mode
- `frontend/src/lib/chat-photos.ts` / `frontend/src/lib/chat-history.ts` — Chat photo prep (resize, size cap) and request-history building (photo markers, current turn as parts); see Chat Photos
- `frontend/src/components/chat/ChatInput.tsx` — Chat input + photo button/preview tray + mic button; mic/STT errors shown under the input in plain language (permission blocked / needs the https address / no mic / mic busy / recording unsupported / Helios speech recognition asleep / transcription failed / nothing heard, plus the recorder's own failures — `docs/VOICE_AND_TTS.md` → Mic button) with Dismiss; cleared on the next mic attempt or a typed send. "Opening the mic…" state; reply-audio unlock on the mic's stop tap; Send + call button disabled while the mic is busy, stop never greyed out
- `frontend/src/hooks/useVoiceRecorder.ts` — Mic-button recorder → STT; opens the mic like call mode (`play-and-record`, then `getUserMedia` with `MIC_CONSTRAINTS`), `auto` on release before the upload; drops (never uploads) recordings the browser ended, the page hid or past 3 min; screen wake lock; numbers-only `[mic]` console lines. Detail: `docs/VOICE_AND_TTS.md` → Dashboard chat voice replies → Mic button
- `frontend/src/lib/audio-session.ts` — `setAudioSessionType('auto'|'playback'|'play-and-record')` wrapper for Safari's `navigator.audioSession` (no-op without it); type is page-global and sticky — whoever sets `playback` must restore `auto`
- `frontend/src/lib/vad.ts` — `EnergyVad`: calibrated adaptive-floor energy VAD (1.8 s silence ends an utterance, 90 s cap discarded as noise)
- `frontend/src/lib/stt.ts` — `/api/stt/transcribe` client + `pickRecorderMime` (webm/opus → webm → mp4) + `MIC_CONSTRAINTS` (echo cancellation / noise suppression / auto gain); used by call mode and `hooks/useVoiceRecorder.ts`
- `frontend/src/components/chat/JessAvatar.tsx` — Optional 3D VRM avatar (lazy, client-only); see Chat Avatar
- `frontend/src/lib/lipsync.ts` — Offline per-clip viseme track (50 fps) for avatar lip-sync
- `frontend/src/lib/speech-clip-bus.ts` — Pub/sub for TTS clips (`useTTSPlayback` → avatar)
- `frontend/src/components/chat/VoiceCallBar.tsx` — Replaces the chat input during a call: phase label, Interrupt, End
- `frontend/src/hooks/useTTSPlayback.ts` — One persistent `HTMLAudioElement` unlocked by a silent WAV inside the user tap (iOS Safari autoplay); statuses `idle|loading|speaking|blocked|asleep|interrupted|error`; 30 s per-request timeout; holds a screen wake lock while `loading`/`speaking` (`hooks/useScreenAwakeWhile.ts`: re-taken when the page is visible again, 5 min cap, refusal logged as `[wake]`) so auto-lock shouldn't cut a long reply (iPhone check pending)
- `frontend/src/lib/speech-text.ts` — Markdown/code/URL/emoji stripping, streamed sentence splitting, `splitLong()` 400-char per-request segments, 2000-char (~2.3 min) spoken budget `SPEECH_MAX_CHARS` ("The rest is on screen.")
- `frontend/src/lib/speech-queue.ts` — Per-sentence synth during streaming, ordered playback, ≤2 synth requests in flight per tab
- `frontend/src/lib/speech-selection.ts` + `hooks/useSpeakableSelection.ts` + `components/chat/SelectionSpeakBar.tsx` — Play selection / Play from here: which reply is highlighted and where (bubble text must stay one text node under `data-speak-uid`), word snapping + code-fence / link repair, when the bar shows and closes, `replayText()` for retry. Detail: `docs/VOICE_AND_TTS.md` → Dashboard chat voice replies → Play selection
- Tests: `frontend/src/lib/speech-text.test.ts`, `frontend/src/lib/speech-queue.test.ts`, `frontend/src/lib/speech-selection.test.ts`, `frontend/src/hooks/useSpeakableSelection.test.tsx`, `frontend/src/components/chat/SelectionSpeakBar.test.tsx`, `frontend/src/lib/vad.test.ts`, `frontend/src/lib/audio-session.test.ts`, `frontend/src/lib/lipsync.test.ts`, `frontend/src/lib/speech-clip-bus.test.ts`, `frontend/src/hooks/useVoiceRecorder.test.tsx`, `frontend/src/components/chat/ChatInput.test.tsx` (vitest)
- `frontend/src/app/(private)/workouts/page.tsx` — Workout page: location picker, program line, today's plan, inline set logging, history
- `frontend/src/components/workouts/ExerciseInfoModal.tsx` — Exercise how-to modal: 1 s photo flip (pause/play; paused under `prefers-reduced-motion`), steps, muscles, video link, retry on error. See `docs/WORKOUTS_AND_MEALS.md`
- `frontend/src/components/workouts/RestTimer.tsx`, `HoldTimerButton.tsx`, `CustomExerciseForm.tsx` + `lib/workout-timer.ts` — Rest countdown bar, timed-set stopwatch, "create your own exercise" form; timer helpers (localStorage rest state, wake lock, chime). See `docs/WORKOUTS_AND_MEALS.md` → Dashboard UI
- `frontend/src/app/(private)/meals/page.tsx` — Meals page: calorie log, photo-estimate upload, 7-day bar chart
- `frontend/src/app/(private)/pantry/page.tsx` + `components/pantry/*` — Pantry page (`InventoryTab`, `ScanTab`, `AddItemForm`, `BarcodeScanner`, `PlanTab`, `DietSettingsCard`); client `lib/pantry-api.ts` (incl. `planApi`)
- `frontend/src/lib/image-resize.ts` — `resizeImage`/`resizeAll`: downscale photos to ≤2048 px JPEG before upload (strips EXIF incl. GPS; converts HEIC in Safari). Throws on undecodable input — callers must not fall back to the original
- `frontend/src/app/(private)/settings/page.tsx` — Settings page: left-rail tab switcher with dirty-state guard on tab switch
- `frontend/src/components/settings/IdentityPanel.tsx` — Identity & Tone panel; also exports the shared `SaveBar` consumed by the other server-backed panels
- `frontend/src/components/settings/SelfcarePanel.tsx` — Selfcare nudge cadence (categories, intervals, active hours)
- `frontend/src/components/settings/QuietHoursPanel.tsx` — Quiet hours start/end + day-of-week filter
- `frontend/src/components/settings/VacationPanel.tsx` — Vacation mode switch (no SaveBar); tells the page shell its state for the tab rail's ON label
- `frontend/src/components/settings/RoutinesPanel.tsx` / `SpeakersPanel.tsx` / `VoiceStylePanel.tsx` — Routines, per-category speaker routing, default voice style (see Settings)
- `frontend/src/components/settings/NotificationsPanel.tsx` — Per-device Web Push on/test/off (iOS home-screen hint); `/api/webpush/*`
- `frontend/src/components/chat/InboxTray.tsx` + `components/layout/ChatNavBadge.tsx` — Inbox cards in /chat + nav count (`useInbox`)
- `frontend/public/sw.js` + `components/providers/ServiceWorkerRegistrar.tsx` — Push-only service worker + registration / tap routing
- `frontend/src/components/settings/RecurringRemindersPanel.tsx` — CRUD UI for cron-based recurring reminder rules
- `frontend/src/components/settings/WorkoutsPanel.tsx` — Workouts panel: weekly program (incl. "Lighter deload week" cadence select + deload status in the summary) + workout locations (equipment, dumbbell/kettlebell limits). Uses `/api/workouts/*`; tab hidden when `workouts_enabled` is false (fails open). See `docs/WORKOUTS_AND_MEALS.md`
- `frontend/src/lib/settings-api.ts` — Typed client for `/api/config/*` (+ `/api/workouts/{program,locations}` for the Workouts panel); routed through `/api/proxy` for bearer injection
- `frontend/src/lib/selfcare-categories.ts` — Shared selfcare-category constants (consumed by `SelfcarePanel`)

## Dashboard Inbox + Web Push

Replaces the Telegram Done / Snooze buttons. Backend: `orchestrator/inbox.py`, `routes_inbox.py`, `webpush_manager.py`, `routes_webpush.py` — API + table shapes in `TECHNICAL_REFERENCE.md` → Dashboard Inbox / Web Push; env `WEBPUSH_*` in `docs/ENV_VARS.md`.

- **Inbox tray** (`components/chat/InboxTray.tsx`, top of `/chat`): delivered reminders (phone-delivery branch; voice-only reminders get no card) and selfcare nudges (medication/meal/water/movement). Buttons: Done, Snooze 15 min (reminders only), dismiss (X).
- **Message cards** (kind `message`): morning briefing digest (only on routine-skip days, one line per part), evening digest, missed-reminder recap — posted by `jobs_calendar._mirror_message` alongside the Telegram mirror. Sun / Moon / AlertTriangle icon, full-width text, time on its own line, "Got it" (dismiss) only; text over 220 chars or 4 lines clamps with "Show more". The recap uses the warning tint. Actionable cards sort above message cards. A new message supersedes the open card of the same ref. Under sleep mode the card is posted without a Web Push; the evening briefing posts nothing on DND nights (it returns early); on active-routine nights it skips speech and posts the digest card. Lists open cards from the last 24 h; a newer card for the same reminder/kind replaces the old. Cards clear wherever the item is resolved (ntfy/Pushover/Telegram tap, selfcare logged by voice/routine). Polls `GET /api/inbox` every 15 s (`useInbox`, SWR key `inbox`) and refetches when the service worker posts `inbox-changed`.
- **Picture / video cards** (kind `media`, `components/chat/MediaCard.tsx`): a `make_media` result (`docs/PICTURES_AND_VIDEOS.md`). The card fetches `GET /api/media/{ref}` once through the proxy as a Blob (`api.mediaBlob`; a blob: URL, so iOS plays the MP4 without range requests through the proxy) and accepts only png / jpeg / webp / mp4 / webm. 64 px thumbnail (a video seeks to 0.1 s for a first frame) that opens a `wide` Modal: the picture, zoomable (`components/ui/ZoomableImage.tsx`: magnifier buttons (44 px) + % + Fit, tap a spot for 2.5× there and again to fit, drag to pan within the edges, pinch (pointers; Safari's Mac trackpad pinch via gesture events), ctrl + wheel / trackpad pinch zooms and a plain wheel pans once zoomed (at 1× the dialog scrolls), keys `+ - 0` and arrows (Cmd/Ctrl + left to the browser); up to 5×; `touch-none` + no long-press callout so iOS doesn't zoom the page or open its image menu; no easing while moving or with reduced motion; a screen reader hears only button/key zoom changes), or the video with controls, muted, looping, autoplay unless reduced motion. **Save**: on a coarse pointer the share sheet (`navigator.share({files})`, "Save Image / Video" → Photos), otherwise a download. "Got it" dismisses (Done is refused server-side: 400 `not_actionable`). States: loading skeleton, "Couldn't load it" + Try again, "no longer available" (404, pruned), "can't be shown here" (unknown type). A failed job is a `message` card with ref `media_failed` (warning tint, never superseded). `/api/media` is not on the kiosk allow-list. Tests: `MediaCard.test.tsx`, `ZoomableImage.test.tsx`.
- **Song cards** (kind `music`, `components/chat/SongCard.tsx`): a `make_music` result (`docs/MUSIC.md`). Fetches `GET /api/music/{ref}` once through the proxy as a Blob (`api.musicBlob`; accepted only as `audio/mpeg`) and plays it in an inline `<audio data-jess-song>` player; songs fetched this page session are kept by id (no re-download on returning to `/chat`) until "Got it". One page sound at a time: a song pauses when another starts or when Jess speaks a reply (`speech-clip-bus`). A file the browser can't decode keeps Save. Save = share sheet on a coarse pointer ("Save to Files"), else an `<a download>` named `jess-song-<8 hex>.mp3`. `music_failed` message cards get the AlertTriangle warning style.
- **Chat nav badge** (`components/layout/ChatNavBadge.tsx`): open-card count on the Chat link (sidebar + mobile nav), same SWR key, so it clears with the tray. Briefing cards are not counted; the missed recap is. `SWRProvider` now wraps the whole `(private)` layout (nav included).
- **Service worker** `public/sw.js`: `push` + `notificationclick` only — no fetch handler, caches nothing (pages are cookie-gated; a cache could outlive logout). Tap focuses an open tab and posts `{type:'open', url}` (same-origin path, always `/chat`), else opens a window. `components/providers/ServiceWorkerRegistrar.tsx` (in the private layout) registers `/sw.js` and does the `/chat` route change.
- **Settings → Notifications** (`components/settings/NotificationsPanel.tsx`): Turn on / Send test / Turn off for THIS device. Subscriptions are per device and survive logout — use "Turn off" to stop a device. Shows server-off / blocked / unsupported (plain-http) states.
- **Icons:** PNG `icon-192`, `icon-512`, `icon-maskable-512` in the manifest + `apple-touch-icon.png` (iOS ignores SVG touch icons; needed for home-screen install).

**iPhone setup** (iOS 16.4+): (1) open the dashboard over https (Tailscale Serve URL, see HTTPS below), (2) Safari Share → **Add to Home Screen**, (3) open Jess from the home-screen icon and log in, (4) Settings → Notifications → Turn on, allow, then Send test. iOS web notifications carry no action buttons — tapping opens Chat where Done / Snooze live. Server side needs `WEBPUSH_ENABLED=true` + `WEBPUSH_SUBJECT` (default off). The VAPID key at `WEBPUSH_KEY_PATH` is a backup-critical file (`docs/BACKUP.md`): losing it invalidates every device's subscription.

**Tests:** `orchestrator/tests/test_dashboard_inbox.py`, `orchestrator/tests/test_webpush.py`.

## HTTPS (camera / microphone)

Browser camera and microphone APIs (`getUserMedia`) and Web Push (service worker) only work in a secure context (HTTPS or `localhost`). The dashboard is served over HTTPS on the tailnet via Tailscale Serve, run on the dashboard host:

```bash
tailscale serve --bg --https=443 http://localhost:3001   # → https://<host>.<tailnet>.ts.net
```

On Jupiter the frontend publishes on `127.0.0.1:3001` only (`FRONTEND_BIND_ADDR=127.0.0.1`, see `docs/ENV_VARS.md`), so `https://jupiter-amds.tail74fc4a.ts.net` is the only way in and plain `http://<host>:3001` does not answer off-box. Fresh installs default to `0.0.0.0` (LAN).

**Monitoring:** blackbox probes `http://brain-frontend:3001/login` over the dedicated `gateway_nerves_frontend-probe-net` network → quiet `FrontendDown` alert (5m). It does not cover the Tailscale Serve hop or the publish address. See `monitoring/README.md`.

Over plain `http://<lan-ip>:3001` (default bind) the pantry barcode scanner falls back to decoding a photo of the barcode or typed digits. Barcode decode: `@zxing/browser` 0.1.5 + `@zxing/library` 0.21.3 (pinned; iOS Safari has no `BarcodeDetector`).

## API Proxy Notes

Upstream URLs are built only by `buildUpstreamUrl()` (`src/lib/proxy-url.ts`) — the proxy attaches the `API_TOKEN` bearer, so the target must stay the orchestrator:

- First path segment must be `api`, `v1` or `health`.
- Empty, `.`/`..` segments and segments containing `/`, `\` or control chars are refused (Next hands segments over percent-decoded); each segment is re-encoded.
- Resulting origin must equal `ORCHESTRATOR_URL`'s origin.
- Anything else → `400 {"error":"Path not allowed"}`, nothing fetched. (Fixed an SSRF: `/api/proxy/%2Fhost/x` sent the bearer to another host.)
- New orchestrator path roots need adding to `ALLOWED_ROOTS`.
- Tests: `src/lib/proxy-url.test.ts`, `src/app/api/proxy/[...path]/route.test.ts` (refused paths never call `fetch`).

`route.ts` handles `GET/POST/PUT/PATCH/DELETE` through one `forward()`/`relay()` pair:

- Cookie check (`401`), then the kiosk allow-list for kiosk sessions (`403`, see Auth), then CSRF guard on writes (see Auth) → `403`.
- Upstream fetch uses `redirect: 'manual'`; any upstream 3xx → `502` (the bearer never follows a redirect).
- Request bodies: text/JSON forwarded as text, everything else as raw bytes.
- JSON responses relay as JSON, unless upstream marked them `Content-Disposition: attachment` (then they download).
- Successful non-JSON responses stream through. Inline only for raster images and audio; everything else gets `Content-Disposition: attachment` (`src/lib/content-disposition.ts`) + `Content-Security-Policy: sandbox` + `X-Content-Type-Options: nosniff` — document downloads work, and uploaded HTML/SVG can't execute as the dashboard origin.
- Non-JSON error, unreadable JSON, or orchestrator unreachable → JSON `502`.
- Headers timeout (`src/lib/proxy-timeout.ts`): no response headers within the budget → JSON `504 {"error":"Orchestrator timed out"}` + `[PROXY] Orchestrator timed out` warning. Budgets: 120 s default; 300 s for `api/meals/photo`, `api/finance/sync`, `api/finance/categories`, `api/self_audit/run`, `api/paperless/upload`, `api/documents`, `api/documents/suggest-name`; 600 s for `v1/chat/completions` (non-streaming reply sends headers only after the whole tool loop). The timer is cleared once headers arrive, so SSE streams and downloads are never cut. A slow budget must stay above the orchestrator's inner timeout, or a retry repeats work that finished anyway.
- Client disconnect (tab closed / navigated away) aborts the upstream fetch (also cancels an in-flight SSE body) and returns `499` with no warning log.

Binary responses forward the upstream `Cache-Control` only when it is `private`/`no-store` and not `public` (cookie-authed proxy — never let a shared cache store it). Used by the versioned exercise photos.

Shared `components/ui/Modal.tsx` panel is capped at `max-h-[calc(100dvh-2rem)]` with `overflow-y-auto` so tall modals scroll on phones.
