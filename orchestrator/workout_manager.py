"""
Workout manager — adaptive strength workout generation + logging.

Two ways a day gets planned:
- **Program** (when one is active — see `workout_setup.py`): a weekly split
  chosen from days/week (2 → Full A/B … 6 → PPL×2). The next day is the one
  after the last program day you actually trained, so a skipped day comes
  back. Session minutes set the exercise count, the goal sets the rep scheme.
- **No program** (the original behavior): recency-aware — full-body by
  default, complementing what was hit recently, escalating to a split only
  after 2+ sessions inside 4 days (split-as-reward).

Either way, a workout location (a gym, home) restricts the catalog to the
gear that place has: an exercise is available when its `requires` ⊆ the
location's equipment. A slot with nothing available falls back to a related
movement pattern, and loads are capped to the location's dumbbell max / owned
kettlebells. All weights are in pounds.

A place without gym gear (no barbell, rack, cable or machines: home, or
bodyweight only) also gets a short cardio block first (jumping jacks, high
knees, …). Holds and cardio moves are timed sets: planned and logged in
seconds, progressing +5 s a session. Every planned exercise carries a rest
time between sets (`rest_seconds_for`): short for light and cardio work, long
for heavy compound lifts.

The user's own exercises (`is_custom`, movement pattern "custom") are never
picked by the planner — only added by hand — but progress like any other.
"""

from __future__ import annotations

import logging
import math
import random
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from orchestrator import state_store
from orchestrator.exercises_seed import (
    CUSTOM_GEAR_PREFIX,
    EQUIPMENT_LABELS,
    FALLBACK_VARIANTS,
    custom_gear_token,
    lb_to_kg,
    location_gear,
)
from orchestrator.metrics import WORKOUT_GENERATED, WORKOUT_PROGRESSION

logger = logging.getLogger(__name__)

# Muscle-group set counts from the last 3 days that count as "hit hard"
_RECENT_HIT_THRESHOLD = 6

# Lookback for "did you train recently?" decision
_RECENCY_LOOKBACK_DAYS = 4

# Rep schemes by goal: (sets, reps) for compound / isolation work.
# "general" is the original v1 default and is used when no program is set.
_REP_SCHEMES: Dict[str, Dict[str, tuple[int, int]]] = {
    "general": {"compound": (3, 8), "isolation": (3, 12)},
    "strength": {"compound": (4, 5), "isolation": (3, 10)},
    "muscle": {"compound": (3, 10), "isolation": (3, 12)},
}

# When a load cap is hit, add reps instead (up to this many).
_CAPPED_REP_BONUS = 2
_CAPPED_REP_MAX = 20

# Movement patterns that make up a full-body day
_FULL_BODY_PATTERNS = [
    "squat",
    "hinge",
    "push_horizontal",
    "pull_horizontal",
    "push_vertical",
    "pull_vertical",
    "core",
]

# "Upper"/"lower" split contents
_UPPER_PATTERNS = [
    "push_horizontal",
    "pull_horizontal",
    "push_vertical",
    "pull_vertical",
    "isolation",
]
_LOWER_PATTERNS = ["squat", "hinge", "lunge", "core"]

# Push / pull / legs split
_PUSH_PATTERNS = ["push_horizontal", "push_vertical"]
_PULL_PATTERNS = ["pull_horizontal", "pull_vertical"]
_LEGS_PATTERNS = ["squat", "hinge", "lunge"]

# When a location has nothing for a slot's pattern, try these instead (in order).
_PATTERN_FALLBACK: Dict[str, List[str]] = {
    "pull_vertical": ["pull_horizontal"],
    "pull_horizontal": ["pull_vertical"],
    "push_vertical": ["push_horizontal"],
    "push_horizontal": ["push_vertical"],
    "squat": ["lunge"],
    "lunge": ["squat"],
    "hinge": [],
    "core": ["carry"],
    "carry": ["core"],
    "isolation": [],
}

_PATTERN_LABELS = {
    "squat": "squat",
    "hinge": "hinge",
    "lunge": "lunge",
    "push_horizontal": "horizontal push",
    "push_vertical": "overhead press",
    "pull_horizontal": "row",
    "pull_vertical": "vertical pull",
    "core": "core",
    "carry": "carry",
    "isolation": "isolation",
    "conditioning": "cardio",
    "warmup_upper": "band warm-up (upper)",
    "warmup_lower": "band warm-up (hips)",
}

_UPPER_MUSCLES = frozenset({"chest", "back", "shoulders", "biceps", "triceps", "traps", "forearms"})
_LOWER_MUSCLES = frozenset({"quads", "hamstrings", "glutes", "calves"})

# Program day templates. Slots are in priority order — a short session takes
# the first N. Isolation slots only pick exercises whose primary muscle is in
# the day's focus (None = any).
_DAY_TEMPLATES: Dict[str, Dict[str, Any]] = {
    "full_a": {
        "label": "Full Body A",
        "workout_type": "full_body",
        "focus": None,
        "slots": [
            "squat",
            "push_horizontal",
            "pull_horizontal",
            "hinge",
            "push_vertical",
            "pull_vertical",
            "core",
            "isolation",
        ],
    },
    "full_b": {
        "label": "Full Body B",
        "workout_type": "full_body",
        "focus": None,
        "slots": [
            "hinge",
            "push_vertical",
            "pull_vertical",
            "lunge",
            "push_horizontal",
            "pull_horizontal",
            "core",
            "isolation",
        ],
    },
    "full_c": {
        "label": "Full Body C",
        "workout_type": "full_body",
        "focus": None,
        "slots": [
            "squat",
            "pull_vertical",
            "push_horizontal",
            "lunge",
            "pull_horizontal",
            "push_vertical",
            "core",
            "isolation",
        ],
    },
    "upper": {
        "label": "Upper",
        "workout_type": "upper_day",
        "focus": _UPPER_MUSCLES,
        "slots": [
            "push_horizontal",
            "pull_horizontal",
            "push_vertical",
            "pull_vertical",
            "isolation",
            "isolation",
            "isolation",
            "isolation",
        ],
    },
    "lower": {
        "label": "Lower",
        "workout_type": "lower_day",
        "focus": _LOWER_MUSCLES,
        "slots": ["squat", "hinge", "lunge", "core", "isolation", "isolation", "carry", "isolation"],
    },
    "push": {
        "label": "Push",
        "workout_type": "push_day",
        "focus": frozenset({"chest", "shoulders", "triceps"}),
        "slots": [
            "push_horizontal",
            "push_vertical",
            "push_horizontal",
            "isolation",
            "isolation",
            "isolation",
            "isolation",
            "core",
        ],
    },
    "pull": {
        "label": "Pull",
        "workout_type": "pull_day",
        "focus": frozenset({"back", "biceps", "shoulders", "traps", "forearms"}),
        "slots": [
            "pull_vertical",
            "pull_horizontal",
            "pull_horizontal",
            "isolation",
            "isolation",
            "carry",
            "isolation",
            "core",
        ],
    },
    "legs": {
        "label": "Legs",
        "workout_type": "legs_day",
        "focus": _LOWER_MUSCLES,
        "slots": ["squat", "hinge", "lunge", "isolation", "isolation", "core", "isolation", "carry"],
    },
}

# days/week -> ordered day keys
_PROGRAM_SPLITS: Dict[int, List[str]] = {
    2: ["full_a", "full_b"],
    3: ["full_a", "full_b", "full_c"],
    4: ["upper", "lower", "upper", "lower"],
    5: ["upper", "lower", "push", "pull", "legs"],
    6: ["push", "pull", "legs", "push", "pull", "legs"],
}

_MIN_EXERCISES, _MAX_EXERCISES = 3, 8
_MINUTES_PER_EXERCISE = 9

# Cardio block: picked first at places without gym gear (home, bodyweight only).
_CARDIO_SLOTS = ["conditioning", "conditioning"]
# Band warm-up: one shoulder and one hip move before the lifts, wherever the
# location has bands. 2 sets starting at 15 (_WARMUP_SCHEME), climbing to 20
# and then a heavier band like every band move (see _plan_target).
_BAND_WARMUP_SLOTS = ["warmup_upper", "warmup_lower"]
_WARMUP_SCHEME = (2, 15)
_GYM_EQUIPMENT = frozenset({"barbell", "squat_rack", "trap_bar", "cable", "machines", "leg_press"})

# Rest between sets, seconds: short for light and cardio work, long for heavy
# compound lifts (most of all when training for strength).
_REST_CONDITIONING = 30
_REST_TIMED = 45
_REST_ISOLATION = 45
_REST_ISOLATION_STRENGTH = 60
_REST_BODYWEIGHT = 60
_REST_COMPOUND = 90
_REST_COMPOUND_STRENGTH = 120


def is_timed(exercise: Dict[str, Any]) -> bool:
    """Holds and cardio moves: sets are measured in seconds, not reps."""
    return exercise.get("measure") == "seconds"


def rest_seconds_for(exercise: Dict[str, Any], goal: str = "general") -> int:
    """Planned rest after each set of this exercise."""
    if exercise.get("movement_pattern") == "conditioning":
        return _REST_CONDITIONING
    if is_timed(exercise):
        return _REST_TIMED
    strength = goal == "strength"
    if not exercise.get("is_compound", True):
        return _REST_ISOLATION_STRENGTH if strength else _REST_ISOLATION
    if exercise.get("equipment") == "bodyweight":
        return _REST_BODYWEIGHT
    return _REST_COMPOUND_STRENGTH if strength else _REST_COMPOUND


def _gear_label(token: str) -> str:
    """A requires token as the user knows it: "Squat rack", or their own equipment's name as they spelled it."""
    if token.startswith(CUSTOM_GEAR_PREFIX):
        for loc in state_store.list_workout_locations():
            for name in loc.get("custom_equipment") or []:
                if isinstance(name, str) and custom_gear_token(name) == token:
                    return name
        return token[len(CUSTOM_GEAR_PREFIX) :]
    return EQUIPMENT_LABELS.get(token, token)


def _home_style(location: Optional[Dict[str, Any]]) -> bool:
    """A chosen place with no gym gear: it gets the cardio block."""
    return location is not None and not (set(location.get("equipment") or []) & _GYM_EQUIPMENT)


def exercises_for_minutes(minutes: int) -> int:
    """Session length -> exercise count (~9 min each incl. rest), clamped 3–8."""
    return max(_MIN_EXERCISES, min(_MAX_EXERCISES, round(minutes / _MINUTES_PER_EXERCISE)))


def program_split(days_per_week: int) -> List[str]:
    return _PROGRAM_SPLITS.get(days_per_week, _PROGRAM_SPLITS[3])


def next_program_day(program: Dict[str, Any]) -> int:
    """Index into the split of the day to train next."""
    split = program_split(program["days_per_week"])
    last = state_store.last_trained_program_day(program["id"])
    if last is None:
        return 0
    return (int(last) + 1) % len(split)


# ---------------------------------------------------------------------------
# Adaptive plan selection (no-program path)
# ---------------------------------------------------------------------------


def _decide_workout_type() -> tuple[str, str]:
    """Decide what type of workout to generate today.

    Returns (workout_type, reasoning_line).
    """
    sessions_last_4d = state_store.count_workouts_in_window(_RECENCY_LOOKBACK_DAYS)
    days_since = state_store.days_since_last_workout()
    recent_muscles = state_store.get_recent_muscle_groups(days=3)

    # No history or long gap → full-body, no complement logic needed
    if days_since is None or days_since >= 4:
        return (
            "full_body",
            "No training in the last 4+ days — starting fresh with full-body.",
        )

    # Consistent week (2+ in last 4 days) → reward with a split
    if sessions_last_4d >= 2:
        # Decide which split — complement what's fresh, train what's not
        back_load = recent_muscles.get("back", 0) + recent_muscles.get("biceps", 0)
        chest_load = recent_muscles.get("chest", 0) + recent_muscles.get("triceps", 0)
        leg_load = (
            recent_muscles.get("quads", 0) + recent_muscles.get("hamstrings", 0) + recent_muscles.get("glutes", 0)
        )

        loads = {"push": chest_load, "pull": back_load, "legs": leg_load}
        focus = min(loads, key=loads.get)
        return (
            f"{focus}_day",
            f"You're {sessions_last_4d} sessions into the last 4 days — earned a split. Least-trained: {focus}.",
        )

    # 1 session in last 3 days → full-body, but skew complementary
    return (
        "full_body_complement",
        "You trained recently — full-body but skewed toward what was undertrained.",
    )


def _pick_for_slots(
    slots: List[str],
    available: Optional[set[str]] = None,
    undertrain_bias: Optional[Dict[str, int]] = None,
    focus: Optional[frozenset[str]] = None,
    sticky: Optional[List[str]] = None,
) -> tuple[List[Dict[str, Any]], List[str]]:
    """Pick one exercise per slot (a movement pattern).

    `available` restricts to a location's gear (None = everything).
    `undertrain_bias` maps muscle group -> recent set count; fresher wins.
    `focus` limits isolation slots to those primary muscles.
    `sticky` names exercises to keep when they fit a slot (last time's plan
    for this program day), so lifts repeat and can progress.
    Returns (exercises, notes) — notes explain substitutions/skips.
    """
    used_names: set[str] = set()
    notes: List[str] = []
    bias = undertrain_bias or {}
    chosen_by_slot: List[Optional[Dict[str, Any]]] = [None] * len(slots)

    def _candidates(pattern: str) -> List[Dict[str, Any]]:
        cands = [
            c
            for c in state_store.get_exercises(movement_pattern=pattern, available_equipment=available)
            if c["name"] not in used_names
        ]
        if pattern == "isolation" and focus:
            cands = [c for c in cands if c["primary_muscle"] in focus]
        preferred = [c for c in cands if c["name"] not in FALLBACK_VARIANTS]
        # Among fallbacks, a loaded floor variant beats a bodyweight one where
        # the gear exists (dumbbells, no bench: Floor Press over Diamond Push-Up).
        # A bodyweight move that only needs a prop (Decline Push-Up: a step) isn't loaded.
        loaded = [c for c in cands if c["requires"] and c["equipment"] != "bodyweight"]
        return preferred or loaded or cands

    def _choose(candidates: List[Dict[str, Any]]) -> Dict[str, Any]:
        for name in sticky or []:
            keep = next((c for c in candidates if c["name"] == name), None)
            if keep:
                used_names.add(keep["name"])
                return keep
        # Freshest muscles first, then avoid repeating a primary muscle already
        # in the plan; pick randomly within the best bucket for variety.
        used_primaries = [c["primary_muscle"] for c in chosen_by_slot if c]
        scores = [(bias.get(c["primary_muscle"], 0), used_primaries.count(c["primary_muscle"])) for c in candidates]
        best = min(scores)
        chosen = random.choice([c for c, sc in zip(candidates, scores, strict=True) if sc == best])
        used_names.add(chosen["name"])
        return chosen

    # Pass 1: every slot gets its own pattern first, so a fallback for an
    # early slot can't steal the only exercise a later slot needed.
    for i, pattern in enumerate(slots):
        candidates = _candidates(pattern)
        if candidates:
            chosen_by_slot[i] = _choose(candidates)

    # Pass 2: related patterns for the slots still empty.
    for i, pattern in enumerate(slots):
        if chosen_by_slot[i]:
            continue
        for alt in _PATTERN_FALLBACK.get(pattern, []):
            candidates = _candidates(alt)
            if candidates:
                chosen_by_slot[i] = _choose(candidates)
                if available is not None:
                    notes.append(
                        f"No {_PATTERN_LABELS.get(pattern, pattern)} option here — "
                        f"used a {_PATTERN_LABELS.get(alt, alt)} instead."
                    )
                break
        if not chosen_by_slot[i] and available is not None and pattern != "isolation":
            notes.append(f"Skipped {_PATTERN_LABELS.get(pattern, pattern)} — nothing for it here.")

    picked = [c for c in chosen_by_slot if c]
    return picked, notes


def _build_plan_for_type(
    workout_type: str, available: Optional[set[str]] = None
) -> tuple[List[Dict[str, Any]], List[str]]:
    """Return (ordered exercises, notes) for the chosen no-program workout type."""
    recent = state_store.get_recent_muscle_groups(days=3)

    if workout_type == "full_body":
        return _pick_for_slots(_FULL_BODY_PATTERNS, available)
    if workout_type == "full_body_complement":
        return _pick_for_slots(_FULL_BODY_PATTERNS, available, undertrain_bias=recent)
    if workout_type == "push_day":
        return _pick_for_slots(_PUSH_PATTERNS + ["isolation", "isolation"], available, undertrain_bias=recent)
    if workout_type == "pull_day":
        return _pick_for_slots(_PULL_PATTERNS + ["isolation", "isolation"], available, undertrain_bias=recent)
    if workout_type == "legs_day":
        return _pick_for_slots(_LEGS_PATTERNS + ["isolation"], available, undertrain_bias=recent)
    if workout_type == "upper_day":
        return _pick_for_slots(_UPPER_PATTERNS, available, undertrain_bias=recent)
    if workout_type == "lower_day":
        return _pick_for_slots(_LOWER_PATTERNS, available, undertrain_bias=recent)
    # Fallback
    return _pick_for_slots(_FULL_BODY_PATTERNS, available)


def _build_program_day(
    day_key: str,
    session_minutes: int,
    available: Optional[set[str]],
    sticky: Optional[List[str]] = None,
) -> tuple[List[Dict[str, Any]], List[str]]:
    template = _DAY_TEMPLATES[day_key]
    n = exercises_for_minutes(session_minutes)
    slots = list(template["slots"][:n])
    slots += ["isolation"] * (n - len(slots))
    recent = state_store.get_recent_muscle_groups(days=3)
    return _pick_for_slots(slots, available, undertrain_bias=recent, focus=template["focus"], sticky=sticky)


def _block_exercises(program: Dict[str, Any], day_index: int, location_id: Optional[int], deload: bool) -> List[str]:
    """Last time's plan for this program day, within the current training block.

    Blocks end at a deload week, so exercises rotate after each deload. During
    the deload week itself the block's lifts are kept (just lighter).
    """
    since = None if deload else state_store.last_deload_started_at(program["id"])
    return state_store.last_program_day_exercises(program["id"], day_index, location_id, since=since)


# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------


def _cap_load(
    exercise: Dict[str, Any], weight: Optional[float], limits: Dict[str, Any]
) -> tuple[Optional[float], bool]:
    """Fit a target weight to the location's gear. Returns (weight, capped)."""
    equipment = exercise.get("equipment")
    if equipment == "dumbbell":
        max_lbs = limits.get("dumbbell_max_lbs")
        step = limits.get("dumbbell_step_lbs")
        if weight is None:
            return None, False
        capped = False
        if max_lbs and weight > max_lbs:
            weight, capped = float(max_lbs), True
        if step:
            weight = float(max(float(step), math.floor(weight / step + 1e-9) * step))
        return weight, capped
    if equipment == "kettlebell":
        bells = sorted(limits.get("kettlebell_weights_lbs") or [])
        if not bells:
            return weight, False
        if weight is None:
            # Exactly one bell → that's the weight; otherwise let the user pick.
            return (float(bells[0]), False) if len(bells) == 1 else (None, False)
        fitting = [b for b in bells if b <= weight]
        if not fitting:
            return float(bells[0]), False
        return float(fitting[-1]), weight > bells[-1]
    return weight, False


# --- Progression -------------------------------------------------------------
#
# Deterministic progressive overload from your own logged sets:
# - Hit every planned set at the target → the weight goes up next time
#   (+10 lb lower-body barbell/machine compounds, +5 lb otherwise, the
#   location's dumbbell step for dumbbells, ~4 kg for kettlebells).
#   An extra heavy single on top of the planned sets doesn't change this.
# - Missed a set → hold the weight. Missed at the same weight twice in a row →
#   drop ~10% for that exercise (stall deload).
# - Gear can't go heavier (dumbbell max, heaviest owned bell) → +1 rep per
#   session instead. Kettlebells with a heavier bell owned move up once you're
#   4 reps over the scheme.
# - Not done in 3+ weeks → restart at ~90%.
# - A session at a place whose gear capped the lift (home dumbbells) doesn't
#   become the reference for a day somewhere with heavier gear.
# - A goal change that moves the rep range re-bases the weight (Epley).
# - Program deload week (every N trained weeks): fewer sets at ~85%.

_PROGRESSION_LOOKBACK = 8  # sessions per exercise
_STALL_DELOAD_AFTER = 2  # consecutive misses at the same weight
_STALL_DELOAD_FACTOR = 0.9
_COMEBACK_DAYS = 21
_COMEBACK_FACTOR = 0.9
_DELOAD_WEEK_LOAD = 0.85
_DELOAD_WEEK_SETS = 0.6
_KB_REPS_BEFORE_NEXT_BELL = 4
_GRINDER_RPE = 10.0
_LOWER_JUMP_EQUIPMENT = frozenset({"barbell", "machine"})
_KB_STEP_LBS = 9.0  # 4 kg — standard kettlebell jumps (16 → 20 → 24 kg)


def _round5(weight: float) -> float:
    return float(max(5, round(weight / 5) * 5))


def _increment(exercise: Dict[str, Any], limits: Dict[str, Any]) -> float:
    if exercise.get("equipment") == "dumbbell":
        return float(limits.get("dumbbell_step_lbs") or 5)
    if exercise.get("equipment") == "kettlebell":
        return _KB_STEP_LBS  # no bell list: assume the usual 4 kg jump
    if (
        exercise.get("is_compound")
        and exercise.get("primary_muscle") in _LOWER_MUSCLES
        and exercise.get("equipment") in _LOWER_JUMP_EQUIPMENT
    ):
        return 10.0
    return 5.0


def _band_up_note(limits: Dict[str, Any], back_to: int) -> str:
    """After the rep cap on a band move: go up a band (the location's bands, lightest first)."""
    colors = [c for c in limits.get("band_colors") or [] if isinstance(c, str)]
    order = f" ({' → '.join(colors)})" if len(colors) > 1 else ""
    return f"{_CAPPED_REP_MAX} reps done — use your next heavier band{order}, back to {back_to} reps"


def _gear_ceiling(exercise: Dict[str, Any], limits: Dict[str, Any]) -> Optional[float]:
    """Heaviest load this place's gear allows for the exercise, or None (no cap)."""
    equipment = exercise.get("equipment")
    if equipment == "dumbbell" and limits.get("dumbbell_max_lbs"):
        return float(limits["dumbbell_max_lbs"])
    bells = limits.get("kettlebell_weights_lbs")
    if equipment == "kettlebell" and isinstance(bells, list):
        weights = [float(b) for b in bells if isinstance(b, (int, float)) and not isinstance(b, bool)]
        return max(weights) if weights else None
    return None


def _session_summary(
    session: Dict[str, Any], scheme_reps: int, bodyweight: bool, rep_counting: bool = False
) -> Optional[Dict[str, Any]]:
    """Reduce one past session of an exercise to what progression needs.

    weight: the working weight (None = bodyweight). For a planned session it is
    the planned weight, or heavier if every planned set was done heavier; an
    extra top single doesn't count. outcome: "hit" (every planned set done at
    the weight and target reps), "miss", "grind" (hit at RPE 10) or "adhoc"
    (logged without a plan). Returns None for a session with nothing usable
    (a loaded lift logged only at 0 lb).
    """
    rows = session["sets"]
    planned = [r for r in rows if r.get("target_reps") is not None]
    prev_reps = max((int(r["target_reps"]) for r in planned), default=scheme_reps)
    done = [r for r in rows if r["completed"]]
    if not bodyweight:
        done = [r for r in done if float(r.get("weight_lbs") or 0) > 0]
        if not done:
            return None

    def reached(r: Dict[str, Any], target: int) -> bool:
        return int(r.get("reps") or 0) >= target

    if planned:
        needed = len(planned)
        target_w = max((float(r["target_weight_lbs"]) for r in planned if r.get("target_weight_lbs")), default=None)
        good = [r for r in done if reached(r, int(r.get("target_reps") or prev_reps))]
        if bodyweight:
            weight, hit = None, len(good) >= needed
        else:
            good_ws = sorted((float(r["weight_lbs"]) for r in good), reverse=True)
            heavy_enough = [w for w in good_ws if target_w is None or w >= target_w - 0.01]
            hit = len(heavy_enough) >= needed
            if hit:
                weight = heavy_enough[needed - 1]
            elif target_w is not None:
                weight = target_w
            else:
                all_ws = sorted((float(r["weight_lbs"]) for r in done), reverse=True)
                weight = all_ws[min(needed, len(all_ws)) - 1]
        outcome = "hit" if hit else "miss"
        hits = good
    else:
        if bodyweight:
            weight = None
            at_w = done
        else:
            enough = [float(r["weight_lbs"]) for r in done if reached(r, scheme_reps)]
            weight = max(enough) if enough else max(float(r["weight_lbs"]) for r in done)
            at_w = [r for r in done if abs(float(r["weight_lbs"]) - weight) < 0.01]
        hits = [r for r in at_w if reached(r, scheme_reps)]
        outcome = "hit" if at_w and len(hits) == len(at_w) else "adhoc"
        if outcome == "hit" and rep_counting:
            # No plan to read reps from: the reps actually done are the baseline.
            prev_reps = min(int(r.get("reps") or 0) for r in at_w)
    if outcome == "hit" and any(float(r.get("rpe") or 0) >= _GRINDER_RPE for r in hits):
        outcome = "grind"
    return {
        "weight": weight,
        "prev_reps": prev_reps,
        "outcome": outcome,
        "started_at": session["started_at"],
        "limits": session.get("location_limits") or {},
    }


def _fmt_lb(weight: float) -> str:
    return f"{weight:g} lb"


def kettlebell_in_kg(exercise: Optional[Dict[str, Any]], limits: Optional[Dict[str, Any]]) -> bool:
    """A kettlebell exercise at a place that shows its kettlebell weights in kg."""
    return bool(
        exercise and exercise.get("equipment") == "kettlebell" and (limits or {}).get("kettlebell_unit") == "kg"
    )


def _fmt_load(exercise: Dict[str, Any], weight: float, limits: Dict[str, Any]) -> str:
    return f"{lb_to_kg(weight):g} kg" if kettlebell_in_kg(exercise, limits) else _fmt_lb(weight)


def _epley_convert(weight: float, from_reps: int, to_reps: int) -> float:
    """Same estimated 1RM, different rep count (Epley)."""
    return weight * (1 + from_reps / 30) / (1 + to_reps / 30)


# --- Timed sets (holds, cardio moves) -------------------------------------------
#
# Seconds instead of reps, no load: start at 30 s; every planned set held for
# the full time → +5 s next session (from the time actually held, if longer).
# A short set holds the time. Holds stop at 2 minutes and cardio intervals at
# 1 minute ("try a harder variation"). 3+ weeks off → 15 s back. Deload week:
# fewer sets at ~85% of the time.

_TIMED_START_SECONDS = 30
_TIMED_MIN_SECONDS = 10
_TIMED_STEP_SECONDS = 5
_TIMED_MAX_SECONDS = 120
_CONDITIONING_MAX_SECONDS = 60
_TIMED_COMEBACK_DROP = 15


def _round_to_5s(seconds: float) -> int:
    return int(max(_TIMED_MIN_SECONDS, round(seconds / 5) * 5))


def _timed_session(session: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One past session of a timed exercise: {target, held, outcome, started_at}.

    held: seconds held in every planned set (the Nth best set, N = planned
    sets), or the shortest set for an unplanned log. outcome: hit / miss /
    adhoc. None when no completed set has a time.
    """
    rows = session["sets"]
    done = [r for r in rows if r["completed"] and int(r.get("seconds") or 0) > 0]
    if not done:
        return None
    planned = [r for r in rows if r.get("target_seconds")]
    if planned:
        target = max(int(r["target_seconds"]) for r in planned)
        good = sorted(
            (int(r["seconds"]) for r in done if int(r["seconds"]) >= int(r.get("target_seconds") or target)),
            reverse=True,
        )
        if len(good) >= len(planned):
            return {
                "target": target,
                "held": good[len(planned) - 1],
                "outcome": "hit",
                "started_at": session["started_at"],
            }
        return {"target": target, "held": target, "outcome": "miss", "started_at": session["started_at"]}
    held = min(int(r["seconds"]) for r in done)
    return {"target": held, "held": held, "outcome": "adhoc", "started_at": session["started_at"]}


def _timed_target(
    exercise: Dict[str, Any],
    goal: str,
    *,
    deload: bool,
    exclude_workout_id: Optional[int],
    now: datetime,
) -> Dict[str, Any]:
    scheme = _REP_SCHEMES.get(goal, _REP_SCHEMES["general"])
    sets = scheme["isolation"][0]
    cap = _CONDITIONING_MAX_SECONDS if exercise.get("movement_pattern") == "conditioning" else _TIMED_MAX_SECONDS
    history = [
        h
        for s in state_store.get_exercise_sessions(
            exercise["name"], exclude_workout_id=exclude_workout_id, limit=_PROGRESSION_LOOKBACK
        )
        if (h := _timed_session(s)) is not None
    ]
    ref = history[0] if history else None
    seconds, progression, note = _TIMED_START_SECONDS, "new", None
    if ref is not None:
        last_done = state_store.last_exercise_completed_at(exercise["name"], exclude_workout_id=exclude_workout_id)
        try:
            days_off = (now - datetime.fromisoformat(last_done or ref["started_at"])).days
        except ValueError:
            days_off = 0
        if days_off >= _COMEBACK_DAYS:
            progression = "comeback"
            seconds = max(_TIMED_MIN_SECONDS, ref["held"] - _TIMED_COMEBACK_DROP)
            note = f"first time in {days_off} days — easing back in"
        elif ref["outcome"] == "hit":
            seconds = max(ref["target"], ref["held"]) + _TIMED_STEP_SECONDS
            progression = "up"
        elif ref["outcome"] == "miss":
            seconds, progression = ref["target"], "hold"
            note = "same as last time — hold every set for the full time to move up"
        else:
            seconds, progression = ref["held"], "hold"
        seconds = min(cap, _round_to_5s(seconds))
        if progression == "up":
            if ref["target"] >= cap:
                progression, note = "capped", f"at {cap} s — try a harder variation"
            else:
                note = f"+{seconds - ref['target']} s from last time"
    if deload:
        sets = max(2, round(sets * _DELOAD_WEEK_SETS))
        base = ref["target"] if ref is not None else _TIMED_START_SECONDS
        seconds = min(cap, _round_to_5s(base * _DELOAD_WEEK_LOAD))
        progression, note = "deload_week", "deload week — lighter on purpose"
    return {"sets": sets, "reps": None, "seconds": seconds, "weight": None, "progression": progression, "note": note}


def _plan_target(
    exercise: Dict[str, Any],
    goal: str = "general",
    limits: Optional[Dict[str, Any]] = None,
    *,
    deload: bool = False,
    exclude_workout_id: Optional[int] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Next target for an exercise: {sets, reps, seconds, weight, progression, note}.

    progression is one of: new, up, reps, hold, stall_deload, comeback,
    capped, deload_week. `note` is a short human line (None for "new").
    A timed exercise gets seconds (reps None); every other gets reps (seconds None).
    """
    limits = limits or {}
    now = now or datetime.now()
    if is_timed(exercise):
        return _timed_target(exercise, goal, deload=deload, exclude_workout_id=exclude_workout_id, now=now)
    scheme = _REP_SCHEMES.get(goal, _REP_SCHEMES["general"])
    sets, scheme_reps = scheme["compound" if exercise.get("is_compound") else "isolation"]
    if str(exercise.get("movement_pattern") or "").startswith("warmup_"):
        sets, scheme_reps = _WARMUP_SCHEME
    bodyweight = exercise.get("equipment") == "bodyweight"
    rep_counting = bodyweight or exercise.get("equipment") == "kettlebell"
    history = [
        h
        for s in state_store.get_exercise_sessions(
            exercise["name"], exclude_workout_id=exclude_workout_id, limit=_PROGRESSION_LOOKBACK
        )
        if (h := _session_summary(s, scheme_reps, bodyweight, rep_counting)) is not None
    ]
    bells = sorted(float(b) for b in limits.get("kettlebell_weights_lbs") or [])
    owned_bells = exercise.get("equipment") == "kettlebell" and bool(bells)
    today_ceiling = _gear_ceiling(exercise, limits)

    def elsewhere_capped(h: Dict[str, Any]) -> bool:
        # Done at the max of a place whose gear tops out below today's: it says
        # nothing about what you can do here (home dumbbells vs the gym rack).
        ceiling = _gear_ceiling(exercise, h["limits"])
        return (
            ceiling is not None
            and h["weight"] is not None
            and h["weight"] >= ceiling - 0.01
            and (today_ceiling is None or today_ceiling > ceiling + 0.01)
        )

    relevant = [h for h in history if not elsewhere_capped(h)]
    ref = relevant[0] if relevant else (history[0] if history else None)
    # Rep-count progression (bodyweight, owned bells, maxed-out gear) carries
    # last time's reps forward; loaded lifts otherwise use the goal's scheme.
    rep_mode = ref is not None and (
        bodyweight
        or owned_bells
        or (today_ceiling is not None and ref["weight"] is not None and ref["weight"] >= today_ceiling - 0.01)
    )

    reps = scheme_reps
    weight: Optional[float] = None
    progression, note = "new", None

    if ref is not None:
        last_done = state_store.last_exercise_completed_at(exercise["name"], exclude_workout_id=exclude_workout_id)
        try:
            days_off = (now - datetime.fromisoformat(last_done or ref["started_at"])).days
        except ValueError:
            days_off = 0
        w = ref["weight"]
        prev_reps = ref["prev_reps"]
        if days_off >= _COMEBACK_DAYS:
            progression = "comeback"
            weight = _round5(w * _COMEBACK_FACTOR) if w else None
            note = f"first time in {days_off} days — easing back in"
        elif w is not None and not rep_mode and abs(prev_reps - scheme_reps) > 1:
            # Goal changed the rep range: re-base instead of progressing.
            progression = "hold"
            if scheme_reps > prev_reps:
                weight = _round5(_epley_convert(w, prev_reps, scheme_reps))
                note = "new rep range — weight adjusted to match"
            else:
                weight = w
                note = "new rep range — same weight, fewer reps"
        elif ref["outcome"] in ("miss", "adhoc", "grind"):
            streak = 0
            for h in relevant:
                if h["weight"] != w or h["outcome"] != "miss":
                    break
                streak += 1
            if streak >= _STALL_DELOAD_AFTER and w:
                progression = "stall_deload"
                weight = _round5(w * _STALL_DELOAD_FACTOR)
                note = f"stalled at {_fmt_load(exercise, w, limits)} twice — dropping ~10% to build back up"
            else:
                progression = "hold"
                weight = w
                if rep_mode:
                    reps = max(scheme_reps, prev_reps)
                note = {
                    "miss": "same as last time — finish every set to move up",
                    "grind": "holding — last time was a grinder",
                    "adhoc": None,
                }[ref["outcome"]]
        elif w is None and "bands" in (exercise.get("requires") or []) and prev_reps >= _CAPPED_REP_MAX:
            # Band move done at the rep cap: next heavier band, back to the start
            # of the range (the same name carries on, so the target must drop).
            reps, progression = scheme_reps, "up"
            note = _band_up_note(limits, scheme_reps)
        elif w is None:
            # Bodyweight (and bands below the cap): progress reps.
            reps = min(_CAPPED_REP_MAX, max(scheme_reps, prev_reps) + 1)
            progression = "reps"
            note = (
                f"at {_CAPPED_REP_MAX} reps — try a harder variation"
                if reps >= _CAPPED_REP_MAX and "bands" not in (exercise.get("requires") or [])
                else "+1 rep from last time"
            )
        elif owned_bells:
            heavier = [b for b in bells if b > w + 0.01]
            if heavier and prev_reps >= scheme_reps + _KB_REPS_BEFORE_NEXT_BELL:
                weight, progression = heavier[0], "up"
                note = f"moving up to the {_fmt_load(exercise, heavier[0], limits)} bell"
            else:
                weight, progression = w, "reps"
                reps = min(_CAPPED_REP_MAX, max(scheme_reps, prev_reps) + 1)
                note = "+1 rep from last time"
        else:
            weight, progression = w + _increment(exercise, limits), "up"

    if weight is None and progression in ("new", "comeback") and owned_bells and len(bells) == 1:
        # Nothing to go on but the gear: a single owned bell is the obvious pick.
        weight = bells[0]

    fitted, capped = _cap_load(exercise, weight, limits)
    if capped:
        # Today's gear can't reach the plan. Progress reps against the last
        # session done at this same ceiling, if there is one.
        local = next((h for h in history if h["weight"] is not None and abs(h["weight"] - fitted) < 0.01), None)
        if local and local["outcome"] == "hit":
            reps = min(_CAPPED_REP_MAX, max(scheme_reps, local["prev_reps"]) + 1)
            note = "maxed out on this gear — +1 rep from last time"
        elif local:
            reps = min(_CAPPED_REP_MAX, max(scheme_reps, local["prev_reps"]))
            note = "maxed out on this gear — same reps as last time"
        else:
            reps = min(_CAPPED_REP_MAX, scheme_reps + _CAPPED_REP_BONUS)
            note = "maxed out on this gear — go for extra reps"
        progression = "capped"
    elif progression == "up" and ref is not None and ref["weight"] is not None and fitted is not None:
        if fitted <= ref["weight"] + 0.01:
            # The jump didn't fit the gear's step: add a rep instead.
            progression = "reps"
            reps = min(_CAPPED_REP_MAX, max(scheme_reps, ref["prev_reps"]) + 1)
            note = "+1 rep from last time"
        elif note is None:
            note = f"+{fitted - ref['weight']:g} lb from last time"
    weight = fitted

    if deload:
        sets = max(2, round(sets * _DELOAD_WEEK_SETS))
        reps = scheme_reps
        base = ref["weight"] if ref is not None and ref["weight"] else None
        weight, _ = _cap_load(exercise, _round5(base * _DELOAD_WEEK_LOAD) if base else weight, limits)
        progression = "deload_week"
        note = "deload week — lighter on purpose"

    return {"sets": sets, "reps": reps, "seconds": None, "weight": weight, "progression": progression, "note": note}


def _add_exercise_sets(
    workout_id: int,
    ex: Dict[str, Any],
    goal: str,
    limits: Dict[str, Any],
    deload: bool = False,
) -> Dict[str, Any]:
    """Persist planned sets for one exercise and return its plan entry."""
    target = _plan_target(ex, goal, limits, deload=deload, exclude_workout_id=workout_id)
    rest = rest_seconds_for(ex, goal)
    WORKOUT_PROGRESSION.labels(progression=target["progression"]).inc()
    if target["progression"] in ("stall_deload", "comeback"):
        # log-safe: a built-in catalogue name; the user's own exercises log as "custom"
        name_for_log = "custom" if ex.get("is_custom") else ex["name"]
        logger.info("[WORKOUT] %s: %s → %s lb", name_for_log, target["progression"], target["weight"])
    muscle_groups = [ex["primary_muscle"]] + ex.get("secondary_muscles", [])
    sets_planned = []
    for i in range(1, target["sets"] + 1):
        state_store.add_planned_set(
            workout_id=workout_id,
            exercise_name=ex["name"],
            muscle_groups=muscle_groups,
            set_number=i,
            target_reps=target["reps"],
            target_weight_lbs=target["weight"],
            # The "why" rides on set 1 so the dashboard can show it.
            notes=target["note"] if i == 1 else None,
            target_seconds=target["seconds"],
            rest_seconds=rest,
        )
        sets_planned.append(
            {
                "set_number": i,
                "target_reps": target["reps"],
                "target_weight_lbs": target["weight"],
                "target_seconds": target["seconds"],
            }
        )
    entry = {
        "name": ex["name"],
        "primary_muscle": ex["primary_muscle"],
        "muscle_groups": muscle_groups,
        "equipment": ex.get("equipment"),
        "band": "bands" in (ex.get("requires") or []),
        "weight_unit": "kg" if kettlebell_in_kg(ex, limits) else "lb",
        "is_compound": bool(ex.get("is_compound", True)),
        "measure": "seconds" if is_timed(ex) else "reps",
        "rest_seconds": rest,
        "sets": sets_planned,
        "progression": target["progression"],
    }
    if target["note"]:
        entry["note"] = target["note"]
    return entry


def deload_status(program: Dict[str, Any]) -> Dict[str, Any]:
    """Where the program is in its deload cycle.

    Counts trained sessions (>=1 completed set). After `deload_every_weeks`
    weeks' worth of sessions, the next week's worth is a deload week.
    Returns {enabled, is_deload, sessions_until_deload}.
    """
    every = int(program.get("deload_every_weeks") or 0)
    days = int(program["days_per_week"])
    if every <= 0:
        return {"enabled": False, "is_deload": False, "sessions_until_deload": None}
    pos = state_store.count_trained_program_sessions(program["id"]) % (days * (every + 1))
    is_deload = pos >= days * every
    return {
        "enabled": True,
        "is_deload": is_deload,
        "sessions_until_deload": 0 if is_deload else days * every - pos,
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def get_program_overview() -> Dict[str, Any]:
    """Active program + its split + the next day, and the known locations."""
    program = state_store.get_active_program()
    locations = state_store.list_workout_locations()
    out: Dict[str, Any] = {"program": None, "locations": locations}
    if program:
        split = program_split(program["days_per_week"])
        nxt = next_program_day(program)
        out["program"] = {
            **program,
            "split": [_DAY_TEMPLATES[k]["label"] for k in split],
            "next_day_index": nxt,
            "next_day_label": _DAY_TEMPLATES[split[nxt]]["label"],
            "exercises_per_session": exercises_for_minutes(program["session_minutes"]),
            "deload": deload_status(program),
        }
    return out


def generate_workout(location_id: Optional[int] = None) -> Dict[str, Any]:
    """Generate today's workout, persist it, and return the full plan.

    `location_id` restricts exercises + loads to that location's gear
    (None = whole catalog, no load caps).

    Returns a dict with: workout_id, workout_type, reasoning, exercises list,
    location ({id, name} or None), program_day ({index, of, label} or None),
    notes. Each exercise has: name, primary_muscle, muscle_groups, sets (list
    of {set_number, target_reps, target_weight_lbs}), optional note.
    """
    location = None
    if location_id is not None:
        location = state_store.get_workout_location(location_id)
        if not location:
            WORKOUT_GENERATED.labels(result="bad_location").inc()
            return {"ok": False, "error": f"Workout location {location_id} not found."}
    available = location_gear(location) if location else None
    limits = (location or {}).get("limits") or {}

    program = state_store.get_active_program()
    program_day = None
    goal = "general"
    deload = False
    sticky: Optional[List[str]] = None
    if program:
        goal = program["goal"]
        split = program_split(program["days_per_week"])
        idx = next_program_day(program)
        template = _DAY_TEMPLATES[split[idx]]
        workout_type = template["workout_type"]
        deload = deload_status(program)["is_deload"]
        sticky = _block_exercises(program, idx, location["id"] if location else None, deload)
        exercises, notes = _build_program_day(split[idx], program["session_minutes"], available, sticky)
        program_day = {"index": idx, "of": len(split), "label": template["label"]}
        reasoning = (
            f"Program day {idx + 1} of {len(split)}: {template['label']} ({goal}, {program['session_minutes']} min)."
        )
        if deload:
            reasoning += " Deload week: fewer sets, lighter weights, on purpose."
        elif sticky and any(e["name"] in sticky for e in exercises):
            reasoning += " Same lifts as last time so you can progress" + (
                "; they rotate after the next deload week." if program.get("deload_every_weeks") else "."
            )
    else:
        workout_type, reasoning = _decide_workout_type()
        exercises, notes = _build_plan_for_type(workout_type, available)

    warmup: List[Dict[str, Any]] = []
    if exercises and location and "bands" in (location.get("equipment") or []):
        warmup, _ = _pick_for_slots(_BAND_WARMUP_SLOTS, available, sticky=sticky)
        exercises = warmup + exercises

    cardio: List[Dict[str, Any]] = []
    if exercises and _home_style(location):
        # Last time's cardio moves stay too (sticky), so their times can progress.
        cardio, _ = _pick_for_slots(_CARDIO_SLOTS, available, sticky=sticky)
        if cardio:
            exercises = cardio + exercises
            reasoning += f" Starts with {len(cardio)} cardio moves to get your heart rate up."
    if warmup:
        lead = "Then" if cardio else "Warms up with"
        reasoning += f" {lead} {len(warmup)} band moves for your shoulders and hips."

    if location:
        reasoning += f" At {location['name']}."
    if notes:
        reasoning += " " + " ".join(notes)

    if not exercises:
        logger.warning("[WORKOUT] Generator returned no exercises (location=%s)", location["id"] if location else None)
        WORKOUT_GENERATED.labels(result="no_exercises").inc()
        if location:
            return {
                "ok": False,
                "error": f"Nothing in the exercise catalog fits the equipment at {location['name']}. "
                "Add equipment to that location first.",
            }
        return {
            "ok": False,
            "error": "No exercises available in catalog. Seed the exercises table first.",
        }

    workout_id = state_store.create_workout(
        workout_type=workout_type,
        generated_by_jess=True,
        reasoning=reasoning,
    )
    state_store.set_workout_context(
        workout_id,
        location["id"] if location else None,
        program["id"] if program else None,
        program_day["index"] if program_day else None,
        is_deload=deload,
    )
    if location:
        state_store.touch_workout_location(location["id"])

    plan = [_add_exercise_sets(workout_id, ex, goal, limits, deload=deload) for ex in exercises]
    WORKOUT_GENERATED.labels(result="ok").inc()

    # log-safe: program and location are logged by numeric id only
    logger.info(
        "[WORKOUT] Generated %s (id=%d, %d exercises, program=%s, location=%s, deload=%s, %d notes)",
        workout_type,
        workout_id,
        len(plan),
        program["id"] if program else None,
        location["id"] if location else None,
        deload,
        len(notes),
    )
    return {
        "ok": True,
        "workout_id": workout_id,
        "workout_type": workout_type,
        "reasoning": reasoning,
        "exercises": plan,
        "location": {"id": location["id"], "name": location["name"]} if location else None,
        "program_day": program_day,
        "deload": deload,
        "notes": notes,
    }


# Planning is check-then-insert: two taps at once (the dashboard and the phone, or a phone
# retrying) must not both plan today's workout.
_generate_lock = threading.Lock()


def default_location_id(locations: Optional[List[Dict[str, Any]]] = None) -> Optional[int]:
    """Last-used location, or the only one; None when there's nothing to go on.

    locations: state_store.list_workout_locations() when the caller has it already."""
    if locations is None:
        locations = state_store.list_workout_locations()
    if len(locations) == 1:
        return locations[0]["id"]
    if locations and locations[0].get("last_used_at"):
        return locations[0]["id"]
    return None


def generate_today(
    location_id: Optional[int] = None, *, use_default: bool = False
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Plan today's workout at most once: (today's workout, None) when there is one already,
    else (None, generate_workout's answer). use_default: no location was given, so take
    default_location_id(). Used by the dashboard's and the phone's start routes; the chat
    tool calls generate_workout directly."""
    with _generate_lock:
        existing = state_store.get_todays_workout()
        if existing:
            return existing, None
        if use_default:
            location_id = default_location_id()
        return None, generate_workout(location_id)


def log_set(
    exercise_name: str,
    weight_lbs: Optional[float],
    reps: Optional[int],
    rpe: Optional[float] = None,
    workout_id: Optional[int] = None,
    set_id: Optional[int] = None,
    seconds: Optional[int] = None,
) -> Dict[str, Any]:
    """Log a completed set. Creates a workout row if none exists today.

    weight_lbs None (or 0) = bodyweight, no added load. A timed set (plank,
    jumping jacks) passes seconds; reps may then be None. set_id (a planned
    set to fill in) needs its workout_id and must belong to it and to
    exercise_name; otherwise {"ok": False, "error": ...} and nothing is written.
    """
    if set_id is not None and workout_id is None:
        return {"ok": False, "error": "workout_id is required with set_id"}
    if set_id is None:
        # "plank" logged by chat is the catalog's "Plank": same history, same progression.
        known = state_store.get_exercise(exercise_name)
        if known:
            exercise_name = known["name"]
    if workout_id is not None and state_store.get_workout(workout_id) is None:
        return {"ok": False, "error": "workout not found"}
    if workout_id is None:
        today = state_store.get_todays_workout()
        if today:
            workout_id = today["id"]
        else:
            workout_id = state_store.create_workout(
                workout_type="custom",
                generated_by_jess=False,
                reasoning="Ad-hoc workout started by logging a set.",
            )

    row = state_store.log_completed_set(
        workout_id=workout_id,
        exercise_name=exercise_name,
        weight_lbs=float(weight_lbs) if weight_lbs else None,
        reps=int(reps) if reps is not None else None,
        rpe=float(rpe) if rpe is not None else None,
        set_id=set_id,
        seconds=int(seconds) if seconds is not None else None,
    )
    if not row:
        return {"ok": False, "error": "set not found"}
    # Ids only: the exercise may be one the user named themselves.
    logger.info(
        "[WORKOUT] Logged set id=%s (workout=%d, loaded=%s, timed=%s)",
        row.get("id"),
        workout_id,
        bool(weight_lbs),
        seconds is not None,
    )
    # Bridge: lifting a set is obvious movement — reset the sitting/movement
    # nudge gate so selfcare doesn't fire "you've been sitting for 274 min"
    # while the user is actively at the gym.
    try:
        from orchestrator.selfcare_manager import record_movement_logged

        record_movement_logged(f"set:{exercise_name}")
    except Exception as e:
        # ERROR not warning — consistent with the other state bridges; if
        # this fires the selfcare API surface has drifted.
        logger.error(f"[WORKOUT] Selfcare movement bridge failed: {e}", exc_info=True)
    return {"ok": True, "workout_id": workout_id, "set": row}


def get_status() -> Dict[str, Any]:
    """Return today's workout plan + completion progress."""
    workout = state_store.get_todays_workout()
    if not workout:
        return {
            "has_workout": False,
            "message": "No workout today. Ask Jess to generate one.",
        }
    sets = workout.get("sets", [])
    completed = sum(1 for s in sets if s.get("completed"))
    location = state_store.get_workout_location(workout["location_id"]) if workout.get("location_id") else None
    return {
        "has_workout": True,
        "workout_id": workout["id"],
        "workout_type": workout["workout_type"],
        "location_id": location["id"] if location else None,
        "location": location["name"] if location else None,
        "is_deload": bool(workout.get("is_deload")),
        "reasoning": workout.get("reasoning"),
        "started_at": workout["started_at"],
        "ended_at": workout.get("ended_at"),
        "total_sets": len(sets),
        "completed_sets": completed,
        "exercises": _group_sets_by_exercise(sets, (location or {}).get("limits") or {}),
    }


def _set_amount(reps: Any, seconds: Any, weight: Any, kg: bool = False) -> Optional[str]:
    """ "8 @ 135 lb" (or "8 @ 16 kg"), "12 reps", "45 s" — None when there's nothing to say."""
    load = (f"{lb_to_kg(weight):g} kg" if kg else f"{weight:g} lb") if weight else ""
    if seconds:
        return f"{seconds} s" + (f" @ {load}" if load else "")
    if reps:
        return f"{reps} @ {load}" if load else f"{reps} reps"
    return None


def compact_status(status: Dict[str, Any]) -> Dict[str, Any]:
    """get_status() trimmed for the chat model, well under the 8000-char tool-result cap.

    Per exercise: how to log it, rest, note; per set: target and what was done
    as short text. Drops the per-row ids, muscle lists and timestamps the
    dashboard uses (a 10-exercise, 34-set plan was ~13,000 chars in full).
    """
    if not status.get("has_workout"):
        return status
    out = {
        k: status.get(k)
        for k in (
            "workout_id",
            "workout_type",
            "location",
            "is_deload",
            "reasoning",
            "ended_at",
            "total_sets",
            "completed_sets",
        )
        if status.get(k) not in (None, False)
    }
    out["has_workout"] = True
    exercises = []
    for ex in status.get("exercises") or []:
        entry: Dict[str, Any] = {"name": ex["name"]}
        if ex.get("measure") == "seconds":
            entry["timed"] = True
        if ex.get("band"):
            entry["band"] = True
        elif ex.get("equipment") == "bodyweight":
            entry["bodyweight"] = True
        for key in ("rest_seconds", "note"):
            if ex.get(key):
                entry[key] = ex[key]
        sets = []
        kg = ex.get("weight_unit") == "kg"
        if kg:
            entry["log_in_kg"] = True
        for st in ex.get("sets") or []:
            row: Dict[str, Any] = {"n": st.get("set_number")}
            target = _set_amount(st.get("target_reps"), st.get("target_seconds"), st.get("target_weight_lbs"), kg)
            if target:
                row["target"] = target
            if st.get("completed"):
                row["done"] = _set_amount(st.get("reps"), st.get("seconds"), st.get("weight_lbs"), kg) or "done"
            sets.append(row)
        entry["sets"] = sets
        exercises.append(entry)
    out["exercises"] = exercises
    return out


def exercise_measure(sets: List[Dict[str, Any]], catalog: Optional[Dict[str, Any]]) -> str:
    """How an exercise in one workout is logged: "seconds" or "reps".

    Its sets there decide first (a plan made before a catalog change still reads
    the way it was planned), the catalog only when they say nothing. The phone's
    log route uses the same rule, so the screen and the server never disagree.
    """
    if any(s.get("target_seconds") or s.get("seconds") for s in sets):
        return "seconds"
    if any(s.get("target_reps") or s.get("reps") for s in sets):
        return "reps"
    return (catalog or {}).get("measure") or "reps"


def _group_sets_by_exercise(
    sets: List[Dict[str, Any]], limits: Optional[Dict[str, Any]] = None
) -> List[Dict[str, Any]]:
    """Group a flat list of sets into one entry per exercise, in plan order.

    Each entry also says how to log it: equipment (None when the name isn't
    in the catalog), measure ("seconds" for timed sets), rest_seconds (the
    planned rest, None for unplanned sets) and is_custom. measure follows the
    sets themselves first, so a plan made before a catalog change still reads
    the way it was planned.
    """
    order: List[str] = []
    grouped: Dict[str, Dict[str, Any]] = {}
    for s in sets:
        name = s["exercise_name"]
        if name not in grouped:
            order.append(name)
            grouped[name] = {
                "name": name,
                "muscle_groups": s.get("muscle_groups", []),
                "note": None,
                "sets": [],
            }
        grouped[name]["sets"].append(s)
        if s.get("notes") and not grouped[name]["note"]:
            grouped[name]["note"] = s["notes"]
    # Plan order (the cardio warm-up first), not the A–Z order sets come back in:
    # an exercise sorts by its earliest set id, so later ad-hoc logs go last.
    order.sort(key=lambda n: min(s["id"] for s in grouped[n]["sets"]))
    for name in order:
        entry = grouped[name]
        ex = state_store.get_exercise(name)
        ex_sets = entry["sets"]
        measure = exercise_measure(ex_sets, ex)
        entry["equipment"] = ex["equipment"] if ex else None
        entry["band"] = bool(ex and "bands" in (ex.get("requires") or []))
        # Weights stay in lb in the data; "kg" tells clients to show and take kg.
        entry["weight_unit"] = "kg" if kettlebell_in_kg(ex, limits) else "lb"
        entry["measure"] = measure
        entry["is_custom"] = bool(ex and ex.get("is_custom"))
        entry["rest_seconds"] = next((s["rest_seconds"] for s in ex_sets if s.get("rest_seconds")), None)
    return [grouped[n] for n in order]


def get_history(days: int = 7) -> List[Dict[str, Any]]:
    """Return recent workouts with a compact summary per session."""
    workouts = state_store.get_recent_workouts(days=days)
    summaries = []
    for w in workouts:
        sets = w.get("sets", [])
        completed = [s for s in sets if s.get("completed")]
        total_volume = sum(float(s.get("weight_lbs") or 0) * int(s.get("reps") or 0) for s in completed)
        summaries.append(
            {
                "id": w["id"],
                "workout_type": w["workout_type"],
                "started_at": w["started_at"],
                "ended_at": w.get("ended_at"),
                "set_count": len(sets),
                "completed_set_count": len(completed),
                "total_volume_lbs": round(total_volume, 1),
                "reasoning": w.get("reasoning"),
                "exercises": sorted({s["exercise_name"] for s in sets}),
            }
        )
    return summaries


MAX_MODIFY_NAMES = 20


def _name_list(value: Any) -> Optional[List[str]]:
    """Exercise names for modify_workout: a lone string is one name; non-strings
    dropped, duplicates removed. None when over MAX_MODIFY_NAMES."""
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    names = list(dict.fromkeys(v.strip()[:200] for v in value if isinstance(v, str) and v.strip()))
    return names if len(names) <= MAX_MODIFY_NAMES else None


def modify_workout(
    workout_id: int,
    remove_exercises: Optional[List[str]] = None,
    add_exercises: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Swap/add/remove exercises on an existing workout plan.

    Removes only *planned* (not completed) sets. Added exercises get the active
    program's rep scheme and the workout location's load caps. An exercise the
    location can't support (or that isn't in the catalog) is skipped with a
    reason and up to 2 alternatives for the same movement pattern. If adds were
    requested and none fit, the removals are held too (a failed swap must not
    just delete the original).
    """
    remove_exercises = _name_list(remove_exercises)
    add_exercises = _name_list(add_exercises)
    if remove_exercises is None or add_exercises is None:
        return {"ok": False, "error": f"at most {MAX_MODIFY_NAMES} exercises to add or remove at a time"}
    workout = state_store.get_workout(workout_id)
    if not workout:
        return {"ok": False, "error": f"Workout {workout_id} not found."}

    location = state_store.get_workout_location(workout["location_id"]) if workout.get("location_id") else None
    available = location_gear(location) if location else None
    limits = (location or {}).get("limits") or {}
    program = state_store.get_active_program()
    goal = program["goal"] if program and program["id"] == workout.get("program_id") else "general"

    # Validate adds BEFORE removing anything: a swap whose replacement can't
    # be done here must not leave a hole in the plan.
    to_add: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    removing = set(remove_exercises or [])
    planned = {s["exercise_name"] for s in workout.get("sets", [])} - removing
    for name in add_exercises or []:
        ex = state_store.get_exercise(name)
        if not ex:
            skipped.append({"name": name, "reason": "not in the exercise catalog"})
            continue
        if ex["name"] in planned or any(a["name"] == ex["name"] for a in to_add):
            skipped.append({"name": ex["name"], "reason": "already in today's plan"})
            continue
        if available is not None and not set(ex["requires"]) <= available:
            missing = sorted(_gear_label(t) for t in set(ex["requires"]) - available)
            alternatives = [
                c["name"]
                for c in state_store.get_exercises(
                    movement_pattern=ex["movement_pattern"], available_equipment=available
                )
                if c["name"] != ex["name"]
            ]
            skipped.append(
                {
                    "name": ex["name"],
                    "reason": f"needs {', '.join(missing)}, which {location['name']} doesn't have",
                    "alternatives": random.sample(alternatives, min(2, len(alternatives))),
                }
            )
            continue
        to_add.append(ex)

    removed_count = 0
    removal_held = bool(add_exercises) and not to_add and bool(remove_exercises)
    if remove_exercises and not removal_held:
        for s in workout.get("sets", []):
            if (
                s["exercise_name"] in remove_exercises
                and not s.get("completed")
                and state_store.delete_workout_set(s["id"])
            ):
                removed_count += 1

    added: List[str] = []
    for ex in to_add:
        _add_exercise_sets(workout_id, ex, goal, limits, deload=bool(workout.get("is_deload")))
        added.append(ex["name"])

    return {
        "ok": True,
        "workout_id": workout_id,
        "removed_sets": removed_count,
        "added_exercises": added,
        "skipped_exercises": skipped,
        # True when nothing was removed because none of the replacements fit.
        "removal_held": removal_held,
    }
