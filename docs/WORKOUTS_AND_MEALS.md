# Workouts & Meals

Gym workout generator (weekly program + per-location equipment, bodyweight and timed sets, a cardio warm-up at home, a band warm-up where there are bands, the user's own exercises, rest between sets) and calorie-only meal logging with optional photo-based estimation.

Both features are gated: `WORKOUTS_ENABLED` / `MEALS_ENABLED` (default `false` — tools hidden, `/api/workouts/*` / `/api/meals/*` 404, dashboard links + the Settings → Workouts tab hidden). To turn workouts on: set `WORKOUTS_ENABLED=true` in `.env`, then `docker compose up -d --force-recreate orchestrator`. See `docs/ENV_VARS.md`.

## Workout Generator

Two ways a day gets planned (`workout_manager.generate_workout(location_id)`):

- **Program** — when a weekly program is active (`workout_setup`). Follows a fixed split.
- **No program** — the original adaptive day-by-day planner.

Either way, a **workout location** restricts exercises to the gear that place has and caps loads. No location → whole catalog, no caps.

### Weekly program

Set via the `workout_setup` tool (`action=set_program`), `PUT /api/workouts/program`, or Settings → Workouts. Fields: `goal` (`strength` | `muscle` | `general`), `days_per_week` 2–6, `session_minutes` 20–120, `deload_every_weeks` (default 6; `0` = off; 3–12; omitted/`null` keeps the current value; non-integer floats rejected).

| Days/week | Split |
|-----------|-------|
| 2 | Full Body A / B |
| 3 | Full Body A / B / C |
| 4 | Upper / Lower / Upper / Lower |
| 5 | Upper / Lower / Push / Pull / Legs |
| 6 | Push / Pull / Legs / Push / Pull / Legs |

- **Exercises per session** = `round(session_minutes / 9)`, clamped 3–8. Each day template lists slots (movement patterns) in priority order; a short session takes the first N, a long one pads with isolation slots.
- **Rep schemes** (sets × reps, compound / isolation): `general` 3×8 / 3×12 (also the no-program default), `strength` 4×5 / 3×10, `muscle` 3×10 / 3×12.
- **Next day** = the day after the last program day with ≥1 completed set. A generated-but-untouched (skipped) day is offered again. Not calendar-based.
- **Changing goal, minutes or deload cadence** updates the active program in place — the split position is kept. **Changing days/week** starts a new program at day 1 (old row kept inactive). Identical values → no write (`unchanged`).
- **Training blocks (sticky days):** a program day reuses the exercises from the last trained workout for the same day — same location preferred, then any — within the current block. A block ends at a deload week, so exercises rotate after each deload; during the deload week the block's lifts are kept. Reasoning adds "Same lifts as last time so you can progress; they rotate after the next deload week." The no-program path is unaffected (still varied day to day).
- Weight/reps targets: see **Progression** below.

### Progression

Deterministic progressive overload per exercise (`workout_manager._plan_target`), applied to both the program and no-program paths. History = the exercise's last 8 non-deload sessions, each reduced by `_session_summary` to a working weight + outcome.

**Loaded lifts:**

| Last session | Next target | `progression` |
|--------------|-------------|---------------|
| No history | Scheme reps, no weight (user picks; a single owned kettlebell is used) | `new` |
| Every planned set at the weight + target reps | Weight up: +10 lb lower-body barbell/machine compounds, +5 lb otherwise, the location's `dumbbell_step_lbs` for dumbbells, +9 lb (~4 kg) for kettlebells with no bell list | `up` |
| Missed a set | Same weight | `hold` |
| Missed twice in a row at the same weight | −10% (rounded to 5 lb) | `stall_deload` |
| Hit, but a set logged at RPE 10 ("grinder") | Same weight | `hold` |
| ≥21 days since the lift was last done (deload sessions count) | ~90% of the reference weight | `comeback` |
| Goal change moved the rep range (>1 rep) | Re-based via Epley: more reps → lighter; fewer reps → same weight | `hold` |

- Extra heavier sets beyond the plan don't count toward the hit/miss decision or the working weight.
- A 0 lb log on a loaded lift is ignored (session dropped if that's all there is).
- If the increment doesn't fit the gear's step (fitted weight ≤ last weight), the target becomes +1 rep instead (`reps`).

**Rep-mode progression** (reps carried forward instead of the scheme):

| Case | Rule |
|------|------|
| Bodyweight | +1 rep per session, capped at 20 → note "try a harder variation" |
| Owned kettlebells (`kettlebell_weights_lbs`, incl. an adjustable bell's settings) | +1 rep until 4 over the scheme, then the next heavier owned bell (or setting) at scheme reps |
| At the location's gear ceiling (dumbbell max / heaviest bell) | +1 rep vs the last session done at that ceiling (same reps if that one was missed); first time capped → scheme +2 reps. `progression="capped"` |

A session that was capped at a place whose gear tops out lower than today's (home dumbbells vs a gym rack) is not used as the reference.

**Timed sets** (`measure = "seconds"`: Plank, Side Plank, Hollow Body Hold, Wall Sit and the cardio moves; `workout_manager._timed_target`). No weight; sets = the goal's isolation sets. A session's "held" time is its Nth-best good set, N = planned sets.

| Last session | Next target | `progression` |
|--------------|-------------|---------------|
| No history | 30 s | `new` |
| Every planned set held for the target | max(target, held) + 5 s | `up` |
| A set short or skipped | Same target, note "hold every set for the full time to move up" | `hold` |
| Only unplanned logs | The time held (shortest set) | `hold` |
| ≥21 days since last done | Held − 15 s (min 10 s, never above what was held) | `comeback` |
| At the cap (120 s holds, 60 s cardio) | Stays at the cap, note "try a harder variation" | `capped` |
| Deload week | Sets × 0.6 (min 2), ~85% of the time | `deload_week` |

Times are rounded to 5 s. A timed exercise logged with reps only is ignored by its progression (the chat tool refuses it and asks for seconds). A Plank logged in reps before timed sets existed (2026-12) is ignored too, so it restarts at 30 s.

### Rest between sets

Every planned exercise carries `rest_seconds` (`workout_manager.rest_seconds_for`), stored on its planned sets:

| Exercise | Rest |
|----------|------|
| Cardio move (`conditioning`) | 30 s |
| Other timed hold | 45 s |
| Isolation | 45 s (60 s on a strength program) |
| Bodyweight compound | 60 s |
| Loaded compound | 90 s (120 s on a strength program) |

Shown in the `generate_workout` text ("rest 90 s"), under each exercise on `/workouts`, and used by the dashboard rest timer.

### Band warm-up

Wherever the chosen location has `bands`, the plan opens with 2 band moves before the lifts (after the cardio block at home): one `warmup_upper` (Band Pull-Apart, Band External Rotation, Band Shoulder Pass-Through) and one `warmup_lower` (Banded Glute Bridge, Banded Side Step, Banded Clamshell), 2 sets starting at 15 whatever the goal (`_WARMUP_SCHEME`). Reasoning adds "Warms up with 2 band moves for your shoulders and hips." ("Then 2 band moves…" after the cardio sentence). On top of the session's exercise count (~5–7 extra minutes: three moves are one side at a time; at home with the cardio block too, ~12); sticky like the other moves. Band moves are bodyweight (no lb, shown as "Resistance band" on `/workouts` and "(resistance band)" in the chat plan): +1 rep per session up to 20; after a session done at 20 the next plan drops back to the start of the range (15 for warm-ups, the goal's isolation reps otherwise) with "20 reps done — use your next heavier band (yellow → red → green), back to 15 reps" (`band_colors` of the location). Which band you used isn't logged: if you didn't switch, you'll just climb again. Warm-up sets don't count toward the recent muscle volume that picks the next split day or the freshest muscles (`state_store.get_recent_muscle_groups`). Every band move's how-to starts with "Check the band for nicks or tears first".

### Cardio warm-up

At a location with no gym gear (none of barbell, squat_rack, trap_bar, cable, machines, leg_press: a home or bodyweight-only spot), the plan opens with 2 `conditioning` moves (Jumping Jacks, High Knees, Butt Kicks, Mountain Climbers, Squat Jumps, Burpees), timed, 30 s rest. Reasoning adds "Starts with 2 cardio moves to get your heart rate up." They are on top of the session's exercise count (~6 extra minutes) and stick to the program day like the other lifts. No location or a gym → no warm-up.

### Your own exercises

A machine or variation the built-in list lacks, saved from the dashboard ("+ Create your own…" in Add exercise), `POST /api/workouts/exercises`, or `workout_setup action=add_exercise`. Fields: name, main muscle (12 muscles + `cardio`), equipment (`bodyweight|dumbbell|barbell|kettlebell|cable|machine`, which also decides which locations offer it), measure (reps or seconds), and optional `needs`: one more piece of gear it takes, built-in (`step`, "Bench") or the name of the user's own equipment on some location (see Workout locations); only places with it then offer the exercise. `is_compound` defaults from the muscle (chest/back/quads/hamstrings/glutes with reps).

- Stored in `exercises` with `is_custom = 1` and `movement_pattern = "custom"`: **the planner never picks one by itself** (no slot asks for that pattern). Add it to a plan by name (`modify_workout` / Add exercise); from then on its sets progress like any other.
- Names (`workout_setup.valid_exercise_name`): ≤60 chars, letters/digits in one script, spaces and `- ' ( ) . , / & +`; NFKC-normalized ("Ｐｌａｎｋ" = "Plank"), blank-looking fillers removed, no Latin mixed with Cyrillic/Greek look-alikes. Unique ignoring case against built-ins and other own exercises; at most 200. The same rule applies to the exercise name of every logged set (route and chat).
- Delete: trash icon next to the picker, or `DELETE /api/workouts/exercises?name=`; built-ins can't be deleted. Logged sets keep the name.
- Create/delete are audited (`config_changes`, panel `workouts`) and log only equipment/measure; plan and log lines say "custom" instead of the name.

Each planned exercise carries `progression` (`new|up|reps|hold|stall_deload|comeback|capped|deload_week`) and a short `note` ("+5 lb from last time", "same as last time — finish every set to move up"; none for `new`). The note is stored on set 1 in `workout_sets.notes` and surfaces as `exercises[].note` in `GET /api/workouts/today` / `workout_status`, under the exercise name on `/workouts`, and in the `generate_workout` tool text. Added exercises (`modify_workout`) get the same targeting.

### Deload weeks

Program-only. The cycle counts **trained** program sessions (≥1 completed set), not calendar weeks: after `days_per_week × deload_every_weeks` trained sessions, the next `days_per_week` sessions are a deload (`workout_manager.deload_status`).

- Deload session: sets × 0.6 rounded (min 2), scheme reps, ~85% of the reference weight fit to the gear; `progression="deload_week"`, note "deload week — lighter on purpose"; reasoning "Deload week: fewer sets, lighter weights, on purpose."
- Marked by `workouts.is_deload = 1`. Deload sessions are excluded from progression history but count toward comeback timing and mark the block boundary.
- Changing the cadence in place re-reads the position against the new cycle length (the next deload can move earlier or later).
- `deload_every_weeks = 0` → no scheduled deloads; blocks never end, so program days keep their lifts.

### No-program path (adaptive)

Logic unchanged. The pool now includes the new kettlebell/bodyweight exercises.

| Sessions in last N days | Plan type |
|-------------------------|-----------|
| < 1 in last 4 days | `full_body` |
| 1 in last 3 days | `full_body_complement` — skewed toward muscles undertrained in the prior session |
| 2+ in last 4 days | `push` / `pull` / `legs` — whichever split best complements recent sessions |

Full-body is the floor; the split is a reward for consistency.

`POST /api/workouts/generate` and the Light Phone's `POST /light/v1/workout/start` plan once a day: when today's plan exists they return it instead of creating a duplicate (`already_exists: true`; on the dashboard, `location_mismatch: true` if it picked a different location than today's plan uses — delete today's workout to re-plan). Both go through `workout_manager.generate_today`, which holds a lock around the check, so two taps at once can't both plan. The `generate_workout` chat tool calls the planner directly and always plans.

On the Light Phone, the Workout tool runs today's session one set at a time (`docs/LIGHT_PHONE.md` → Tools).

### Workout locations

Each location (a gym, home) has a name, an equipment list, the user's own equipment and optional limits. An exercise is available at a location when its `requires` ⊆ the location's gear (`exercises_seed.location_gear`: the built-in tokens plus a `gear:<name>` token per piece of own equipment).

**Equipment vocabulary** (14 tokens, `exercises_seed.EQUIPMENT_TOKENS`, display names in `EQUIPMENT_LABELS`): `barbell`, `squat_rack`, `bench`, `step` ("Step / box": a step-up platform or plyo box), `trap_bar`, `dumbbells`, `kettlebell`, `cable`, `machines`, `leg_press`, `pull_up_bar`, `dip_station`, `ab_wheel`, `bands` ("Resistance bands": therapy bands or loops).

**Templates** (`LOCATION_TEMPLATES`, starting point for a new location): `commercial_gym` (all but `bands`, default: a band warm-up would open every gym session), `home_basic` (`dumbbells`, `kettlebell`), `empty` (bodyweight only). Edit the differences with add/remove equipment. Existing locations don't get `step` or `bands` on their own: turn them on.

**Limits** (lb): `dumbbell_max_lbs` (1–300), `dumbbell_step_lbs` (0.5–50), and the kettlebell as either a set of owned bells (`kettlebell_weights_lbs`, ≤20 weights) or one adjustable bell (`kettlebell_adjustable` `{lightest_lbs, heaviest_lbs, step_lbs}`, stored together with the weights it sets to: lightest, + step, …, always ending at the heaviest; ≤20 settings). The planner reads only `kettlebell_weights_lbs`. `kettlebell_unit: "kg"` (set by the Settings lb / kg switch, or by a `{lightest_kg, heaviest_kg, step_kg}` range) shows and takes that place's kettlebell weights in kg: plan targets, notes, the workouts page input (`weight_kg` on `POST /api/workouts/sets`) and chat `log_set` `weight_kg`. Data stays in lb (`exercises_seed.kg_to_lb` / `lb_to_kg`, to the nearest 0.5 kg); the Light Phone and history still show lb. `band_colors`: the user's bands, lightest first as they give them (brands order colors differently), ≤8 names of letters (≤20 chars, lowercased, the own-exercise script rule); only used in the "go up a band" note. The dashboard checks the list as you type and shows "Lightest to heaviest: yellow → red → green" (or "That's one band called …" when the commas are missing). The two kettlebell keys replace each other: send one (null for the other is fine; both only when the weights are exactly the range's settings, as `get` returns them). Patches merge; `null` clears a key (clearing `kettlebell_adjustable` clears the weights only when an adjustable bell was stored).

**Own equipment** (`custom_equipment`, ≤20 names per location): gear the vocabulary lacks ("Foam roller"). Names follow the own-exercise name rule (they're echoed into tool results). A name that is built-in gear (a token, its label, or an alias in `workout_setup.BUILTIN_GEAR_ALIASES` such as "plyo box" → `step`, plural forms too) is refused with "turn on <label> instead", because the planner can't see own equipment; names already stored skip that check, so a later alias can't block saves. Own equipment only gates the user's own exercises (`needs`); the planner never plans around it. Edit with `custom_equipment` (replace), `add_custom_equipment`, `remove_custom_equipment` (removing a name the location doesn't have is an error listing what it has).

**Load caps:**

| Gear | Rule |
|------|------|
| Dumbbell | Clamp to `dumbbell_max_lbs`, then floor to a multiple of `dumbbell_step_lbs` (min one step) |
| Kettlebell | Snap down to the heaviest owned bell ≤ target (lightest bell if none fit). Single bell + no history → that bell is the target |
| Capped load | +2 reps (max 20) and the note "maxed out on this gear — go for extra reps" |

Limits: ≤20 locations, names ≤60 chars, unique case-insensitively, control/invisible chars stripped.

**Choosing the location:**

| Path | Behavior |
|------|----------|
| `generate_workout` tool, `location` named | Exact (case/punctuation-insensitive) match, else a unique containment match ("downtown" → "Downtown Gym", "at home" → "Home"). Unknown → not generated, known locations listed |
| Tool, none named, 1 location | Uses it |
| Tool, none named, ≥2 locations | Not generated — the model asks "where are you training today" (with "last time: X") and calls again. Metric `result="ask_location"` |
| `POST /api/workouts/generate`, no `location_id` | Only location, else last-used, else none (whole catalog) |

`workout_setup` `remove_location` requires the exact name — no fuzzy match.

### Exercise picker

`_pick_for_slots` fills one exercise per slot:

1. **Pass 1** — every slot tries its own movement pattern first (so an early slot's fallback can't steal a later slot's only option).
2. **Pass 2** — still-empty slots try `_PATTERN_FALLBACK` (e.g. vertical pull ↔ row, squat ↔ lunge, core ↔ carry; hinge and isolation have none). At a location this adds a note ("No vertical pull option here — used a row instead."); a slot with nothing adds "Skipped … — nothing for it here."
- Isolation slots on a focused day (Upper/Lower/Push/Pull/Legs) only pick exercises whose primary muscle is in that day's focus.
- Selection prefers the freshest muscles (recent-set bias), avoids repeating a primary muscle, random within the best bucket.
- `FALLBACK_VARIANTS` (floor press / floor pullover / floor skull crusher variants, plus the bodyweight variations Wide / Diamond / Pike Push-Up, Single-Leg Glute Bridge, Superman, Wall Sit, and the bodyweight step moves Step-Up, Lateral Step-Up, Decline Push-Up) are only picked when nothing else fits the slot, so a full gym never gets them. Among them a loaded one wins where the gear exists (dumbbells, no bench: Dumbbell Floor Press before Diamond or Decline Push-Up; "loaded" = equipment isn't bodyweight, so a step alone doesn't count). A fallback added by hand isn't kept for the next session (the sticky list only matches the filtered candidates).
- Nothing fits at all → `{ok: false}` "Add equipment to that location first" (`result="no_exercises"`).

### Exercise catalog

~102 exercises in `exercises_seed.py`. Movement patterns: `squat`, `hinge`, `lunge`, `push_horizontal`, `push_vertical`, `pull_horizontal`, `pull_vertical`, `core`, `carry`, `isolation`, `conditioning` (cardio moves, primary muscle `cardio`), `warmup_upper` / `warmup_lower` (band warm-up moves, only for the band warm-up block); own exercises use `custom`. `measure` is `reps` or `seconds` (11 timed: Plank, Side Plank, Hollow Body Hold, Wall Sit + the 7 cardio moves). Step / box moves (all need `step`): Step-Up, Lateral Step-Up, Dumbbell Step-Up, Kettlebell Goblet Step-Up (lunge), Decline Push-Up (horizontal push), Step-Up with Knee Raise (cardio, so a home with a step can get it in the warm-up). The three bodyweight ones are fallbacks, so a gym keeps its loaded lunge and press; in practice the planner never picks them (Bodyweight Reverse Lunge and Push-Up always fit first; a second push slot prefers Diamond Push-Up, a different muscle). The dumbbell / kettlebell step-ups and the cardio move compete normally. Band moves (all need `bands`, all bodyweight): the six warm-up moves above, and Band Seated Row, Band Biceps Curl, Band Overhead Triceps Extension, Band Lateral Raise as fallbacks (a hotel room with a band gets a row; a home with dumbbells never does). `requires` is derived from `equipment` (`dumbbell` → `dumbbells`, `machine` → `machines`, `bodyweight` → none, …) unless spelled out (bench, rack, bar).

**The seed is an UPSERT and the only writer** — catalog fixes reach existing DBs, and manual edits to the `exercises` table are reverted at the next startup. Unchanged rows are skipped. First startup after the program-builder deploy logs (expected):

- `[STATE] Exercise catalog: N rows inserted or updated from the seed`
- 6 × `[STATE] Migrated <table>: added <col>` (`exercises.requires`, `workouts.location_id`, `workouts.program_id`, `workouts.program_day`, `workouts.is_deload`, `workout_programs.deload_every_weeks`)

Rolling back to `main` with the new columns present is safe (verified).

First startup after the timed-sets deploy (2026-12) logs 5 × `[STATE] Migrated …: added …` (`exercises.measure`, `exercises.is_custom`, `workout_sets.target_seconds`, `workout_sets.seconds`, `workout_sets.rest_seconds`) and `Exercise catalog: 15 rows inserted or updated` (14 new + Plank → seconds). Rolling back with these columns present is safe (verified on a copy of the live schema).

### Tool behavior

- `generate_workout` (`location` optional) returns the full plan text (location, program day, reasoning incl. deload week and cardio warm-up, per-exercise sets×reps @ weight or `3x30 s`, "(bodyweight)", rest + progression note) so the model keeps it in context for follow-ups. The description tells the model NOT to read the plan aloud — the user is at the gym.
- `log_set` — only `exercise` is required: no weight = bodyweight, `seconds` for timed sets. For a catalog exercise it refuses a loaded lift without a weight (would read as a miss) and a timed one sent as reps; a catalog name in any case is stored under its catalog spelling.
- `workout_setup` — view/change the program and locations (`get`, `set_program`, `clear_program`, `add_location`, `update_location`, `remove_location`) and save an own exercise (`add_exercise`). `set_program` takes optional `deload_every_weeks`; its reply states the cadence; `get` includes `deload_every_weeks` + `next_is_deload`. Schema: `TECHNICAL_REFERENCE.md` → workout_setup.
- `modify_workout` — validates adds BEFORE removing: catalog misses, duplicates already in today's plan, and exercises needing gear the workout's location lacks come back in `skipped_exercises` (`reason` + up to 2 same-pattern `alternatives`). If adds were requested and none fit, the removal is held (`removal_held: true`) — a failed swap never just deletes the original. Added exercises use the program's rep scheme, progression, the location's load caps, and the deload rules if today is a deload session. ≤20 names per call; a catalog miss adds a `hint` to offer `workout_setup add_exercise`.
- `workout_status` — actions `today` (a compact summary in plan order, under the 8000-char tool cap), `history` (`days`), `how_to` (`exercise`): up to 8 steps (≤500 chars each) + primary muscles from the how-to library; no guide → `steps: null` + `video_url` + a note telling the model to say so and not improvise form cues.

`orchestrator/workout_setup.py` holds all validation + CRUD for programs and locations, shared by the REST routes and the tool. Every write is audited via `config_writer.log_config_change` (panel `workouts`; `changed_by` `user` or `jess`).

### Movement nudge bridge

`log_set` calls `selfcare_manager.record_movement_logged(f"set:{exercise_name}")` after persisting the set, resetting both `last_movement_nudge` and `sitting_since`. This prevents the "you've been sitting for 274 minutes" nudge from firing while the user is actively at the gym. Wrapped in try/except with `logger.error(exc_info=True)`; never blocks the set write.

### Database tables

- `exercises` — catalog + own exercises (name PK, primary_muscle, secondary_muscles, equipment, is_compound, movement_pattern, `requires` JSON list, `measure` reps/seconds, `is_custom` 0/1)
- `workouts` — session header (+ nullable `location_id`, `program_id`, `program_day`; `is_deload` 0/1)
- `workout_sets` — planned + logged sets (`notes` on set 1 holds the progression note; `weight_lbs` NULL = bodyweight; `target_seconds` / `seconds` for timed sets; `rest_seconds` planned rest)
- `workout_locations` — name, equipment JSON, `custom_equipment` JSON (own equipment names), limits JSON, `last_used_at`
- `workout_programs` — goal, days_per_week, session_minutes, `deload_every_weeks` (default 6), `active`

Column detail: `TECHNICAL_REFERENCE.md` → Workout program builder tables. All weights are stored and returned in **lbs**.

### Exercise how-to library (2026-10-11)

Start/end photos + numbered steps per exercise, from [free-exercise-db](https://github.com/yuhonas/free-exercise-db) (The Unlicense — public domain), pinned to commit `f00c92c7` (`exercise_library.SOURCE_SHA`). **Not in the repo** — download onto the data volume:

```bash
docker exec brain-orchestrator python -m orchestrator.exercise_library fetch          # ~100 MB, 876 exercises, 1746 JPEGs, ~30 s
docker exec brain-orchestrator python -m orchestrator.exercise_library fetch --force  # re-download
docker exec brain-orchestrator python -m orchestrator.exercise_library check          # seed-catalog coverage
```

- Layout under `EXERCISE_LIBRARY_PATH`: `library.json` (trimmed entries), `meta.json` (`source_sha`, `fetched_at`, `count`), `images/<id>/<n>.jpg`.
- Coverage: 73/86 seed exercises have photos; the other 13 (incl. Hollow Body Hold, Pike Push-Up, Wall Sit, Jumping Jacks, High Knees, Butt Kicks, Burpees) are deliberately mapped to `None` and get a YouTube-search link instead. Own exercises get photos only on an exact normalized-name match, else the link.
- Lookup: hand-checked `_ALIASES` (seed name → library id; `None` = no faithful match), then exact normalized-name match (a future catalog addition named like a library entry gets photos automatically). No fuzzy matching — a wrong-movement photo is worse than none.
- Fetch safety: streamed with size caps (20 MB JSON, 3 MB/photo), JPEG magic check, no redirects, staged in `exercise_library.new` then swapped in via `os.replace` (previous library moved to `.old`, restored if the swap fails, deleted after success). Network/JSON error or >5% failed photos → existing library untouched, exit 1. Smaller partial failure → installed, exit 1.
- Runtime loader is mtime-cached; missing library = feature dark (`library_available: false`); corrupt file = feature dark, logged once.
- Excluded from `scripts/backup_state.py` (reconstructable) — see `docs/BACKUP.md`.

### Metrics

`bgw_exercise_info_lookups_total{result}` — `found` | `written` (the repo's hand-written steps, no photos: band moves) | `not_found` (no faithful match → video link) | `library_missing` (not fetched). Labels pre-initialized.

`bgw_workout_generated_total{result}` — `ok` | `no_exercises` (location gear too thin / empty catalog) | `bad_location` (unknown `location_id`) | `ask_location` (tool asked where). Labels pre-initialized at 0.

`bgw_workout_progression_total{progression}` — one per planned exercise, labelled with the decision (8 labels, pre-initialized). INFO log `[WORKOUT] <exercise>: stall_deload|comeback → <w> lb` for those two decisions only (an own exercise logs as `custom`, never its name; set logs carry ids and flags only); the `[WORKOUT] Generated …` line includes `deload=`.

### Dashboard UI

`/workouts` page:

- **No workout yet:** "Next in your program: <day> (split)" line when a program is set (adds ", deload week, lighter on purpose" when the next session is a deload); a "Where are you training?" picker when locations exist (preselects the only or last-used location; "Not sure (full gym)" sends `location_id: null`, which plans from the whole catalog — omitting `location_id` is what falls back to the only/last-used location). Generate shows a message on `location_mismatch`.
- Today's header shows "· at <location>" and "· deload week" on deload sessions.
- Each exercise shows its progression note under the name, then "Bodyweight · 30 s per set · rest 45 s between sets" (whichever apply). Exercises are listed in plan order (cardio warm-up first).
- **Bodyweight rows** have no weight box (a chat-logged added load shows as "+N lb"). **Timed rows** have a Start/Stop stopwatch (`HoldTimerButton`) that counts up, chimes and shows a check mark at the target, and fills the seconds box on Stop; ✓ while it runs logs the time on the clock. A 0 lb entry on a loaded lift is refused.
- **Rest timer** (`RestTimer`, `lib/workout-timer.ts`): ✓ on a set starts a countdown of that exercise's `rest_seconds` in a bar above the mobile nav, with −15s / +15s / Skip and "Next: <exercise · set · target>". At 0 it chimes and counts overtime ("Rest's up — go! +0:12"). It runs on wall-clock time and survives a reload (localStorage, up to 10 min after the end). While a rest or hold runs the page holds a Screen Wake Lock so the phone doesn't auto-lock; if the end still happened unseen (locked phone), the bar stays with the overtime until OK instead of hiding after 20 s. The chime is Web Audio, primed by the ✓/Start tap, mixes with music (doesn't touch `navigator.audioSession`) and is suspended 1 s after each chime and on leaving the page.
- **Create your own exercise**: "+ Create your own…" at the end of the Add exercise picker opens `CustomExerciseForm` (name, how you log it: weights / bodyweight / timed, equipment, main muscle, "Also needs": built-in or own equipment); saved and added to today's plan. Own exercises are grouped under "Your exercises" with a delete button.
- Exercise names are buttons (dotted underline + info icon) opening `components/workouts/ExerciseInfoModal.tsx` (`GET /api/workouts/exercise-info`): photos flip every 1 s (pause/play; starts paused under `prefers-reduced-motion`), numbered steps, "Works:" muscles, "Watch a video" link; error state with retry.
- Add-exercise picker lists only exercises today's location supports (`GET /api/workouts/exercises?location_id=`); a skipped add shows the reason + alternatives.
- Delete today's in-progress workout (trash icon next to "End session"); remove an exercise (X on its header → `PATCH /api/workouts/{id}` `remove_exercises`); delete past workouts from history.

**Settings → Workouts** (`frontend/src/components/settings/WorkoutsPanel.tsx`, seventh `/settings` panel, hidden when `workouts_enabled` is false via `GET /api/config/features`): program editor (goal, days/week, minutes, "Lighter deload week" select: Never / after every 4, 5, 6, 8 weeks of training — a chat-set value like 10 stays selectable — with help text; summary shows "deload week in N sessions" / "this week is a deload week") + location list (add from template, equipment toggles, dumbbell max/step, kettlebell as "A set of kettlebells" (weights list) or "One adjustable kettlebell" (lightest / heaviest / goes up by, with a "Jess will use: …" preview; Save stays off until all three make sense), "Your own equipment" chips with Add/remove, delete; limits for gear toggled off are cleared on save; rename is chat/API only). Own-equipment names are checked as typed (character rule, built-in names and aliases from `equipment_aliases`, duplicates, the 20 cap); text typed but not Added is saved with the location; refusals and save errors show on the location's own card. Helpers: `frontend/src/lib/workout-gear.ts`.

The `modify_workout` / `workout_setup` tools are the voice/chat path to the same backend.

### Known limits

- No Grafana Workouts panels yet (metrics exist, incl. `bgw_exercise_info_lookups_total`; dashgen has no Workouts row).
- iPhone: the Ring/Silent switch mutes the rest/hold chime and Safari can't vibrate; the on-screen overtime and check mark are the cues that always work. Screen Wake Lock needs iOS 16.4+.
- An own exercise measured in seconds with a load (e.g. a dumbbell hold) never gets a planned weight: the timed path plans time only.
- An own exercise whose equipment (or `needs`) today's location lacks is saved but not offered there (the picker is filtered by the location's gear).
- Renaming or removing own equipment hides every own exercise that needs it, everywhere, without a warning; an exercise's `needs` can't be edited (delete and re-create it).
- An adjustable kettlebell with small steps (2.5–5 lb) moves up one setting only after 4 extra reps, a rule tuned for 4 kg bell jumps: safe but slow.
- Rollback: older code doesn't know `step` (a dashboard save of a location with it fails with "unknown equipment: step") or more than 12 bells. Before reverting, turn off Step / box everywhere and keep kettlebells at ≤12 weights.
- Filling a planned set (`set_id`) needs the exact stored exercise name, case included.
- Planned-set inserts are one commit per set (pre-existing).

## Meal Logging

### v1 scope

Calories-only. No protein/carb/fat breakdown in v1. Meal logging is independent of `selfcare_log` — `selfcare_log` is nudge tracking (did you eat?), meal logging is calorie accounting.

### Photo estimation flow

1. User uploads a photo to `POST /api/meals/photo` (multipart `file` field).
2. Photo is saved to `MEAL_PHOTOS_DIR` with a uuid4 filename. Extension allowlist enforced: `jpg`, `jpeg`, `png`, `gif`, `webp`.
3. Image is sent to the vision model at `VISION_MODEL_URL` with a strict-JSON prompt. Live deployment: the primary brain on Helios (`http://10.0.0.195:8080/v1`; since 2026-12-08 the llama.cpp Qwen4-35B-A3B-Unbound Q4_K_M GGUF + `mmproj-F16` on the RTX 5090 alone, `VISION_MODEL_NAME=qwen4-35b-a3b-unbound-q4km`; 2026-12-04 → 2026-12-08 the uncensored Q8_0; 2026-10-24 → 2026-12-04 Qwen3.8-Flash-Next; 2026-10-02 → 2026-10-24 the Qwen3.8-27B TURBO Q6_K GGUF, verified on a 3024×4032 photo in 5.7 s; 2026-09-28 → 2026-10-02 the vLLM NVFP4 brain at 2–5 s). It replaced Qwen3-VL-8B on Saturn (:8010). The brain runs `--parallel 1`, so a photo estimate queues behind any in-flight chat turn. Photo estimation therefore needs Helios awake (power-tiered), same as chat.
4. Response `{calories_estimate, description, confidence}` is returned to the caller.
5. User confirms in the frontend UI before the meal is saved (or the tool passes `auto_log=true` to skip confirmation).

### Security constraints (locked by tests)

- `photo_path` in POST/PATCH `/api/meals/` body is silently dropped — only the upload route may set it.
- `update_meal` allowlist excludes `photo_path`.
- `delete_meal` will not `os.remove` paths outside `MEAL_PHOTOS_DIR`.
- `save_photo_bytes` forces the extension into `{jpg, jpeg, png, gif, webp}` regardless of the uploaded filename.
- `days` query param on history endpoints is clamped 1–365.
- All numeric inputs (calories, weight_lbs, reps) are range-validated.

## Config

| Variable | Default | Purpose |
|----------|---------|---------|
| `MEAL_PHOTOS_DIR` | `/app/data/meal_photos` | Photo storage directory. Created on startup if absent. |
| `EXERCISE_LIBRARY_PATH` | `/app/data/exercise_library` | Exercise how-to library (filled by `python -m orchestrator.exercise_library fetch`). Empty dir = feature dark. |

Vision model config (shared with `analyze_image`): see `docs/ENV_VARS.md` → Vision section. Rollback to Saturn: restore the two `VISION_*` lines from Jupiter `.env.bak-vision-saturn`.

## Key Files

| File | Purpose |
|------|---------|
| `orchestrator/workout_manager.py` | Plan generation (program split or adaptive), cardio and band warm-ups, training blocks, progression (`_plan_target`, timed `_timed_target`), rest (`rest_seconds_for`), deload cycle (`deload_status`), equipment-filtered picker, load caps, set logging, modify_workout, get_history, `get_status` + `compact_status` (chat), `get_program_overview` |
| `orchestrator/workout_setup.py` | Program, location and own-exercise validation and CRUD shared by routes and the `workout_setup` tool (`valid_exercise_name` = the name rule); audited (panel `workouts`) |
| `orchestrator/meal_manager.py` | Meal CRUD, photo save, calorie estimation via the vision model (`VISION_*`) |
| `orchestrator/exercises_seed.py` | ~102-entry catalog (upserted at startup), `EQUIPMENT_TOKENS` + `EQUIPMENT_LABELS`, `location_gear()` / `custom_gear_token()` (own equipment), `LOCATION_TEMPLATES`, `FALLBACK_VARIANTS`, `MUSCLES`, `EXERCISE_EQUIPMENT`, `MEASURES`, `exercise_requires()` |
| `orchestrator/exercise_library.py` | How-to library: pinned free-exercise-db fetch CLI (`fetch`/`check`), `_ALIASES`, `get_info()`, `image_file()` |
| `orchestrator/routes_workout.py` | Workout API routes (incl. `/api/workouts/program`, `/api/workouts/locations`, `/api/workouts/exercise-info`, `/api/workouts/exercise-library/…`) |
| `orchestrator/routes_meals.py` | Meal API routes (photo upload + serve included) |
| `orchestrator/tests/test_workout_manager.py` | Workout manager unit tests |
| `orchestrator/tests/test_meal_manager.py` | Meal manager unit tests |
| `orchestrator/tests/test_state_store_workouts.py` | state_store workout/meal table tests (incl. locations, programs, seed upsert, migrations) |
| `orchestrator/tests/test_workout_setup.py` | workout_setup validation, CRUD, name resolution, audit + `generate_workout`/`workout_setup` tool handlers |
| `orchestrator/tests/test_exercise_library.py` | How-to library: lookup, fetch safety, routes, `workout_status how_to` (93 cases) |
| `orchestrator/tests/test_routes_workout_program.py` | Program/location routes + generate `location_id` handling |
| `frontend/src/app/(private)/workouts/page.tsx` | Workouts dashboard page (location picker, program line) |
| `frontend/src/components/workouts/ExerciseInfoModal.tsx` | Exercise how-to modal (photo flip, steps, muscles, video link) |
| `frontend/src/components/workouts/RestTimer.tsx`, `HoldTimerButton.tsx`, `CustomExerciseForm.tsx` | Rest countdown bar, timed-set stopwatch, create-your-own-exercise form (tests next to the first two) |
| `frontend/src/lib/workout-timer.ts` | Rest state (localStorage), next pending set, Screen Wake Lock, chime |
| `frontend/src/components/settings/WorkoutsPanel.tsx` | Settings → Workouts panel (program + locations) |
| `frontend/src/app/(private)/meals/page.tsx` | Meals dashboard page |

## API Quick Reference

See `TECHNICAL_REFERENCE.md` → Workouts and Meals sections for full endpoint list and example payloads.
