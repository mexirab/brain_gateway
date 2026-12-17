"""
Seed catalog of ~70 common strength exercises (gym + kettlebell/dumbbell home work).

Muscle groups are normalized to: chest, back, shoulders, biceps, triceps,
quads, hamstrings, glutes, calves, core, traps, forearms, plus "cardio" for the
conditioning moves (so a round of jumping jacks doesn't count as leg volume).

Movement patterns: squat, hinge, push_horizontal, push_vertical,
pull_horizontal, pull_vertical, lunge, carry, core, isolation, and
conditioning (jumping jacks, high knees, … — only the planner's cardio block
picks these, never a strength slot), and warmup_upper / warmup_lower (band
warm-up moves, only for the band warm-up block).

`measure` is "reps" (the default) or "seconds" for holds and cardio moves
(Plank, Wall Sit, Jumping Jacks): those sets are planned and logged in seconds.

Band moves (`requires` ["bands"]) are bodyweight for weights and progression
(no lb; reps go up to 20, then "go up a band"). The warm-up ones have their own
patterns, `warmup_upper` / `warmup_lower`: only the planner's band warm-up block
asks for those, so they never take a lifting slot.

`requires` lists the EQUIPMENT_TOKENS an exercise needs. Most entries omit it
and get it derived from `equipment` (see `exercise_requires`); it's spelled out
only where the gear is more than the implement itself (a bench, a rack, a bar).
An exercise is available at a workout location when its requires ⊆ the
location's gear (`location_gear`): its built-in EQUIPMENT_TOKENS plus a
`gear:<name>` token for each piece of the user's own equipment there. Only the
user's own exercises ever require a `gear:` token; the planner never picks
those, so own equipment only gates what the user added by hand.
"""

from typing import Any, Dict, List

# Fixed vocabulary for workout-location equipment. Order is display order.
EQUIPMENT_TOKENS: tuple[str, ...] = (
    "barbell",
    "squat_rack",
    "bench",
    "step",
    "trap_bar",
    "dumbbells",
    "kettlebell",
    "cable",
    "machines",
    "leg_press",
    "pull_up_bar",
    "dip_station",
    "ab_wheel",
    "bands",
)

# Display names (dashboard chips, chat replies, the "that's built in" check
# for the user's own equipment). One per EQUIPMENT_TOKENS entry (CI test).
EQUIPMENT_LABELS: Dict[str, str] = {
    "barbell": "Barbell",
    "squat_rack": "Squat rack",
    "bench": "Bench",
    "step": "Step / box",
    "trap_bar": "Trap bar",
    "dumbbells": "Dumbbells",
    "kettlebell": "Kettlebell",
    "cable": "Cable station",
    "machines": "Machines",
    "leg_press": "Leg press",
    "pull_up_bar": "Pull-up bar",
    "dip_station": "Dip station",
    "ab_wheel": "Ab wheel",
    "bands": "Resistance bands",
}

# Weights are stored in lb everywhere. A location can show and take its
# kettlebell weights in kg (limits.kettlebell_unit): converted at the edges.
LB_PER_KG = 2.20462262


def kg_to_lb(kg: float) -> float:
    return round(kg * LB_PER_KG, 2)


def lb_to_kg(lb: float) -> float:
    """To the nearest 0.5 kg: bells and plates come in whole or half kilos."""
    return round(lb / LB_PER_KG * 2) / 2


# Requires-token prefix for the user's own equipment (free-text names on a
# location). Matched case-insensitively: "gear:" + casefolded, space-collapsed name.
CUSTOM_GEAR_PREFIX = "gear:"


def custom_gear_token(name: str) -> str:
    """The requires token for one piece of the user's own equipment."""
    return CUSTOM_GEAR_PREFIX + " ".join(name.casefold().split())


def location_gear(location: Dict[str, Any]) -> set[str]:
    """Everything a location offers for the `requires ⊆ gear` check: built-in tokens + own-gear tokens."""
    gear = {t for t in location.get("equipment") or [] if isinstance(t, str)}
    gear |= {custom_gear_token(n) for n in location.get("custom_equipment") or [] if isinstance(n, str)}
    return gear


# Starting points for a new location; the user edits the differences.
# A gym starts without bands: at a place with bands every session opens with a
# short band warm-up, which a gym user turns on by choice.
LOCATION_TEMPLATES: Dict[str, List[str]] = {
    "commercial_gym": [t for t in EQUIPMENT_TOKENS if t != "bands"],
    "home_basic": ["dumbbells", "kettlebell"],
    "empty": [],
}

# Floor substitutes for bench/bar movements and bodyweight variations. The
# planner only picks these when nothing else fits the slot, so a full gym never
# gets "floor pullover" or "pike push-up" — but a bodyweight-only day does.
FALLBACK_VARIANTS: frozenset[str] = frozenset(
    {
        "Dumbbell Floor Press",
        "Kettlebell Floor Press",
        "Dumbbell Floor Pullover",
        "Dumbbell Floor Skull Crusher",
        "Wide Push-Up",
        "Diamond Push-Up",
        "Pike Push-Up",
        "Single-Leg Glute Bridge",
        "Superman",
        "Wall Sit",
        # Bodyweight step moves: a gym (which has a box) keeps its loaded lunge
        # and press; a home with a step still gets the dumbbell / kettlebell
        # step-ups, which aren't fallbacks.
        "Step-Up",
        "Lateral Step-Up",
        "Decline Push-Up",
        # Light band strength moves (therapy-band weights): for a place with
        # nothing better, like a hotel room with a band.
        "Band Seated Row",
        "Band Biceps Curl",
        "Band Overhead Triceps Extension",
        "Band Lateral Raise",
    }
)

MEASURES: tuple[str, ...] = ("reps", "seconds")

# Muscle vocabulary (custom exercises pick their main muscle from this).
MUSCLES: tuple[str, ...] = (
    "chest",
    "back",
    "shoulders",
    "biceps",
    "triceps",
    "quads",
    "hamstrings",
    "glutes",
    "calves",
    "core",
    "traps",
    "forearms",
    "cardio",
)

# Values of an exercise's `equipment` field (what the load is), in display order.
EXERCISE_EQUIPMENT: tuple[str, ...] = ("bodyweight", "dumbbell", "barbell", "kettlebell", "cable", "machine")

_EQUIPMENT_TO_TOKENS: Dict[str, List[str]] = {
    "barbell": ["barbell"],
    "dumbbell": ["dumbbells"],
    "kettlebell": ["kettlebell"],
    "cable": ["cable"],
    "machine": ["machines"],
    "bodyweight": [],
}


def exercise_requires(ex: Dict[str, Any]) -> List[str]:
    """Equipment tokens an exercise needs: explicit `requires`, else derived from `equipment`."""
    if "requires" in ex and ex["requires"] is not None:
        return list(ex["requires"])
    return list(_EQUIPMENT_TO_TOKENS.get(ex.get("equipment", ""), [ex.get("equipment", "")]))


EXERCISES: List[Dict[str, Any]] = [
    # --- Squat / quad-dominant ---
    {
        "name": "Back Squat",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes", "core", "hamstrings"],
        "equipment": "barbell",
        "requires": ["barbell", "squat_rack"],
        "movement_pattern": "squat",
    },
    {
        "name": "Front Squat",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes", "core"],
        "equipment": "barbell",
        "requires": ["barbell", "squat_rack"],
        "movement_pattern": "squat",
    },
    {
        "name": "Goblet Squat",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes", "core"],
        "equipment": "dumbbell",
        "movement_pattern": "squat",
    },
    {
        "name": "Leg Press",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes", "hamstrings"],
        "equipment": "machine",
        "requires": ["leg_press"],
        "movement_pattern": "squat",
    },
    {
        "name": "Bulgarian Split Squat",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes", "hamstrings"],
        "equipment": "dumbbell",
        "movement_pattern": "lunge",
    },
    {
        "name": "Walking Lunge",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes", "hamstrings"],
        "equipment": "dumbbell",
        "movement_pattern": "lunge",
    },
    {
        "name": "Leg Extension",
        "primary_muscle": "quads",
        "secondary_muscles": [],
        "equipment": "machine",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    # --- Hinge / posterior chain ---
    {
        "name": "Deadlift",
        "primary_muscle": "hamstrings",
        "secondary_muscles": ["glutes", "back", "core", "traps"],
        "equipment": "barbell",
        "movement_pattern": "hinge",
    },
    {
        "name": "Romanian Deadlift",
        "primary_muscle": "hamstrings",
        "secondary_muscles": ["glutes", "back"],
        "equipment": "barbell",
        "movement_pattern": "hinge",
    },
    {
        "name": "Dumbbell RDL",
        "primary_muscle": "hamstrings",
        "secondary_muscles": ["glutes", "back"],
        "equipment": "dumbbell",
        "movement_pattern": "hinge",
    },
    {
        "name": "Trap Bar Deadlift",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes", "hamstrings", "back", "traps"],
        "equipment": "barbell",
        "requires": ["trap_bar"],
        "movement_pattern": "hinge",
    },
    {
        "name": "Hip Thrust",
        "primary_muscle": "glutes",
        "secondary_muscles": ["hamstrings", "core"],
        "equipment": "barbell",
        "requires": ["barbell", "bench"],
        "movement_pattern": "hinge",
    },
    {
        "name": "Kettlebell Swing",
        "primary_muscle": "glutes",
        "secondary_muscles": ["hamstrings", "core", "back"],
        "equipment": "kettlebell",
        "movement_pattern": "hinge",
    },
    {
        "name": "Leg Curl",
        "primary_muscle": "hamstrings",
        "secondary_muscles": [],
        "equipment": "machine",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    {
        "name": "Good Morning",
        "primary_muscle": "hamstrings",
        "secondary_muscles": ["glutes", "back"],
        "equipment": "barbell",
        "movement_pattern": "hinge",
    },
    # --- Horizontal push ---
    {
        "name": "Bench Press",
        "primary_muscle": "chest",
        "secondary_muscles": ["triceps", "shoulders"],
        "equipment": "barbell",
        "requires": ["barbell", "bench"],
        "movement_pattern": "push_horizontal",
    },
    {
        "name": "Incline Bench Press",
        "primary_muscle": "chest",
        "secondary_muscles": ["shoulders", "triceps"],
        "equipment": "barbell",
        "requires": ["barbell", "bench"],
        "movement_pattern": "push_horizontal",
    },
    {
        "name": "Dumbbell Bench Press",
        "primary_muscle": "chest",
        "secondary_muscles": ["triceps", "shoulders"],
        "equipment": "dumbbell",
        "requires": ["dumbbells", "bench"],
        "movement_pattern": "push_horizontal",
    },
    {
        "name": "Incline Dumbbell Press",
        "primary_muscle": "chest",
        "secondary_muscles": ["shoulders", "triceps"],
        "equipment": "dumbbell",
        "requires": ["dumbbells", "bench"],
        "movement_pattern": "push_horizontal",
    },
    {
        "name": "Push-Up",
        "primary_muscle": "chest",
        "secondary_muscles": ["triceps", "shoulders", "core"],
        "equipment": "bodyweight",
        "movement_pattern": "push_horizontal",
    },
    {
        "name": "Dips",
        "primary_muscle": "chest",
        "secondary_muscles": ["triceps", "shoulders"],
        "equipment": "bodyweight",
        "requires": ["dip_station"],
        "movement_pattern": "push_horizontal",
    },
    {
        "name": "Cable Chest Fly",
        "primary_muscle": "chest",
        "secondary_muscles": ["shoulders"],
        "equipment": "cable",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    # --- Vertical push ---
    {
        "name": "Overhead Press",
        "primary_muscle": "shoulders",
        "secondary_muscles": ["triceps", "core"],
        "equipment": "barbell",
        "requires": ["barbell", "squat_rack"],
        "movement_pattern": "push_vertical",
    },
    {
        "name": "Dumbbell Shoulder Press",
        "primary_muscle": "shoulders",
        "secondary_muscles": ["triceps"],
        "equipment": "dumbbell",
        "movement_pattern": "push_vertical",
    },
    {
        "name": "Arnold Press",
        "primary_muscle": "shoulders",
        "secondary_muscles": ["triceps"],
        "equipment": "dumbbell",
        "movement_pattern": "push_vertical",
    },
    {
        "name": "Lateral Raise",
        "primary_muscle": "shoulders",
        "secondary_muscles": [],
        "equipment": "dumbbell",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    {
        "name": "Rear Delt Fly",
        "primary_muscle": "shoulders",
        "secondary_muscles": ["back"],
        "equipment": "dumbbell",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    # --- Horizontal pull ---
    {
        "name": "Barbell Row",
        "primary_muscle": "back",
        "secondary_muscles": ["biceps", "traps"],
        "equipment": "barbell",
        "movement_pattern": "pull_horizontal",
    },
    {
        "name": "Dumbbell Row",
        "primary_muscle": "back",
        "secondary_muscles": ["biceps"],
        "equipment": "dumbbell",
        "movement_pattern": "pull_horizontal",
    },
    {
        "name": "Seated Cable Row",
        "primary_muscle": "back",
        "secondary_muscles": ["biceps", "traps"],
        "equipment": "cable",
        "movement_pattern": "pull_horizontal",
    },
    {
        "name": "T-Bar Row",
        "primary_muscle": "back",
        "secondary_muscles": ["biceps", "traps"],
        "equipment": "barbell",
        "movement_pattern": "pull_horizontal",
    },
    {
        "name": "Chest-Supported Row",
        "primary_muscle": "back",
        "secondary_muscles": ["biceps"],
        "equipment": "machine",
        "movement_pattern": "pull_horizontal",
    },
    {
        "name": "Face Pull",
        "primary_muscle": "shoulders",
        "secondary_muscles": ["back", "traps"],
        "equipment": "cable",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    # --- Vertical pull ---
    {
        "name": "Pull-Up",
        "primary_muscle": "back",
        "secondary_muscles": ["biceps", "forearms"],
        "equipment": "bodyweight",
        "requires": ["pull_up_bar"],
        "movement_pattern": "pull_vertical",
    },
    {
        "name": "Chin-Up",
        "primary_muscle": "back",
        "secondary_muscles": ["biceps", "forearms"],
        "equipment": "bodyweight",
        "requires": ["pull_up_bar"],
        "movement_pattern": "pull_vertical",
    },
    {
        "name": "Lat Pulldown",
        "primary_muscle": "back",
        "secondary_muscles": ["biceps"],
        "equipment": "cable",
        "movement_pattern": "pull_vertical",
    },
    # --- Arms ---
    {
        "name": "Barbell Curl",
        "primary_muscle": "biceps",
        "secondary_muscles": ["forearms"],
        "equipment": "barbell",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    {
        "name": "Dumbbell Curl",
        "primary_muscle": "biceps",
        "secondary_muscles": ["forearms"],
        "equipment": "dumbbell",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    {
        "name": "Hammer Curl",
        "primary_muscle": "biceps",
        "secondary_muscles": ["forearms"],
        "equipment": "dumbbell",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    {
        "name": "Preacher Curl",
        "primary_muscle": "biceps",
        "secondary_muscles": [],
        "equipment": "machine",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    {
        "name": "Tricep Pushdown",
        "primary_muscle": "triceps",
        "secondary_muscles": [],
        "equipment": "cable",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    {
        "name": "Skull Crusher",
        "primary_muscle": "triceps",
        "secondary_muscles": [],
        "equipment": "barbell",
        "requires": ["barbell", "bench"],
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    {
        "name": "Overhead Tricep Extension",
        "primary_muscle": "triceps",
        "secondary_muscles": [],
        "equipment": "dumbbell",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    # --- Core ---
    {
        "name": "Plank",
        "primary_muscle": "core",
        "secondary_muscles": ["shoulders"],
        "equipment": "bodyweight",
        "movement_pattern": "core",
        "measure": "seconds",
    },
    {
        "name": "Side Plank",
        "primary_muscle": "core",
        "secondary_muscles": ["shoulders"],
        "equipment": "bodyweight",
        "is_compound": False,
        "movement_pattern": "core",
        "measure": "seconds",
    },
    {
        "name": "Hollow Body Hold",
        "primary_muscle": "core",
        "secondary_muscles": [],
        "equipment": "bodyweight",
        "is_compound": False,
        "movement_pattern": "core",
        "measure": "seconds",
    },
    {
        "name": "Hanging Leg Raise",
        "primary_muscle": "core",
        "secondary_muscles": [],
        "equipment": "bodyweight",
        "requires": ["pull_up_bar"],
        "is_compound": False,
        "movement_pattern": "core",
    },
    {
        "name": "Cable Crunch",
        "primary_muscle": "core",
        "secondary_muscles": [],
        "equipment": "cable",
        "is_compound": False,
        "movement_pattern": "core",
    },
    {
        "name": "Ab Wheel Rollout",
        "primary_muscle": "core",
        "secondary_muscles": ["shoulders"],
        "equipment": "bodyweight",
        "requires": ["ab_wheel"],
        "movement_pattern": "core",
    },
    {
        "name": "Russian Twist",
        "primary_muscle": "core",
        "secondary_muscles": [],
        "equipment": "dumbbell",
        "is_compound": False,
        "movement_pattern": "core",
    },
    # --- Calves / misc ---
    {
        "name": "Standing Calf Raise",
        "primary_muscle": "calves",
        "secondary_muscles": [],
        "equipment": "machine",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    {
        "name": "Seated Calf Raise",
        "primary_muscle": "calves",
        "secondary_muscles": [],
        "equipment": "machine",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    {
        "name": "Farmer's Carry",
        "primary_muscle": "traps",
        "secondary_muscles": ["forearms", "core", "back"],
        "equipment": "dumbbell",
        "movement_pattern": "carry",
    },
    {
        "name": "Shrug",
        "primary_muscle": "traps",
        "secondary_muscles": ["forearms"],
        "equipment": "barbell",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    # --- Home-friendly: kettlebell / dumbbells / floor only ---
    {
        "name": "Bodyweight Squat",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes"],
        "equipment": "bodyweight",
        "movement_pattern": "squat",
    },
    {
        "name": "Bodyweight Reverse Lunge",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes", "hamstrings"],
        "equipment": "bodyweight",
        "movement_pattern": "lunge",
    },
    {
        "name": "Kettlebell Goblet Squat",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes", "core"],
        "equipment": "kettlebell",
        "movement_pattern": "squat",
    },
    {
        "name": "Kettlebell Deadlift",
        "primary_muscle": "glutes",
        "secondary_muscles": ["hamstrings", "back"],
        "equipment": "kettlebell",
        "movement_pattern": "hinge",
    },
    {
        "name": "Kettlebell Clean",
        "primary_muscle": "glutes",
        "secondary_muscles": ["hamstrings", "shoulders", "core"],
        "equipment": "kettlebell",
        "movement_pattern": "hinge",
    },
    {
        "name": "Single-Leg Dumbbell RDL",
        "primary_muscle": "hamstrings",
        "secondary_muscles": ["glutes", "core"],
        "equipment": "dumbbell",
        "movement_pattern": "hinge",
    },
    {
        "name": "Dumbbell Reverse Lunge",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes", "hamstrings"],
        "equipment": "dumbbell",
        "movement_pattern": "lunge",
    },
    {
        "name": "Kettlebell Front-Rack Lunge",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes", "core"],
        "equipment": "kettlebell",
        "movement_pattern": "lunge",
    },
    # --- Step / box (a bench-height box or an aerobic step platform) ---
    {
        "name": "Step-Up",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes", "hamstrings"],
        "equipment": "bodyweight",
        "requires": ["step"],
        "movement_pattern": "lunge",
    },
    {
        "name": "Lateral Step-Up",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes"],
        "equipment": "bodyweight",
        "requires": ["step"],
        "movement_pattern": "lunge",
    },
    {
        "name": "Dumbbell Step-Up",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes", "hamstrings"],
        "equipment": "dumbbell",
        "requires": ["dumbbells", "step"],
        "movement_pattern": "lunge",
    },
    {
        "name": "Kettlebell Goblet Step-Up",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes", "core"],
        "equipment": "kettlebell",
        "requires": ["kettlebell", "step"],
        "movement_pattern": "lunge",
    },
    {
        "name": "Decline Push-Up",
        "primary_muscle": "chest",
        "secondary_muscles": ["shoulders", "triceps", "core"],
        "equipment": "bodyweight",
        "requires": ["step"],
        "movement_pattern": "push_horizontal",
    },
    {
        "name": "Dumbbell Floor Press",
        "primary_muscle": "chest",
        "secondary_muscles": ["triceps", "shoulders"],
        "equipment": "dumbbell",
        "movement_pattern": "push_horizontal",
    },
    {
        "name": "Kettlebell Floor Press",
        "primary_muscle": "chest",
        "secondary_muscles": ["triceps", "shoulders"],
        "equipment": "kettlebell",
        "movement_pattern": "push_horizontal",
    },
    {
        "name": "Kettlebell Overhead Press",
        "primary_muscle": "shoulders",
        "secondary_muscles": ["triceps", "core"],
        "equipment": "kettlebell",
        "movement_pattern": "push_vertical",
    },
    {
        "name": "Kettlebell Push Press",
        "primary_muscle": "shoulders",
        "secondary_muscles": ["triceps", "quads"],
        "equipment": "kettlebell",
        "movement_pattern": "push_vertical",
    },
    {
        "name": "Kettlebell Single-Arm Row",
        "primary_muscle": "back",
        "secondary_muscles": ["biceps", "core"],
        "equipment": "kettlebell",
        "movement_pattern": "pull_horizontal",
    },
    {
        "name": "Dumbbell Renegade Row",
        "primary_muscle": "back",
        "secondary_muscles": ["core", "biceps"],
        "equipment": "dumbbell",
        "movement_pattern": "pull_horizontal",
    },
    {
        "name": "Dumbbell Floor Pullover",
        "primary_muscle": "back",
        "secondary_muscles": ["chest", "triceps"],
        "equipment": "dumbbell",
        "movement_pattern": "pull_vertical",
    },
    {
        "name": "Turkish Get-Up",
        "primary_muscle": "core",
        "secondary_muscles": ["shoulders", "glutes"],
        "equipment": "kettlebell",
        "movement_pattern": "core",
    },
    {
        "name": "Kettlebell Suitcase Carry",
        "primary_muscle": "core",
        "secondary_muscles": ["forearms", "traps"],
        "equipment": "kettlebell",
        "movement_pattern": "carry",
    },
    {
        "name": "Dumbbell Floor Skull Crusher",
        "primary_muscle": "triceps",
        "secondary_muscles": [],
        "equipment": "dumbbell",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    {
        "name": "Single-Leg Dumbbell Calf Raise",
        "primary_muscle": "calves",
        "secondary_muscles": [],
        "equipment": "dumbbell",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    {
        "name": "Glute Bridge",
        "primary_muscle": "glutes",
        "secondary_muscles": ["hamstrings"],
        "equipment": "bodyweight",
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    # --- Bodyweight variations (FALLBACK_VARIANTS: picked when nothing else fits) ---
    {
        "name": "Wide Push-Up",
        "primary_muscle": "chest",
        "secondary_muscles": ["shoulders", "triceps"],
        "equipment": "bodyweight",
        "movement_pattern": "push_horizontal",
    },
    {
        "name": "Diamond Push-Up",
        "primary_muscle": "triceps",
        "secondary_muscles": ["chest", "shoulders"],
        "equipment": "bodyweight",
        "movement_pattern": "push_horizontal",
    },
    {
        "name": "Pike Push-Up",
        "primary_muscle": "shoulders",
        "secondary_muscles": ["triceps", "core"],
        "equipment": "bodyweight",
        "movement_pattern": "push_vertical",
    },
    {
        "name": "Single-Leg Glute Bridge",
        "primary_muscle": "glutes",
        "secondary_muscles": ["hamstrings", "core"],
        "equipment": "bodyweight",
        "movement_pattern": "hinge",
    },
    {
        "name": "Superman",
        "primary_muscle": "back",
        "secondary_muscles": ["glutes", "hamstrings"],
        "equipment": "bodyweight",
        "is_compound": False,
        "movement_pattern": "hinge",
    },
    {
        "name": "Wall Sit",
        "primary_muscle": "quads",
        "secondary_muscles": ["glutes"],
        "equipment": "bodyweight",
        "is_compound": False,
        "movement_pattern": "squat",
        "measure": "seconds",
    },
    # --- Conditioning: timed cardio moves for the home / bodyweight cardio block ---
    {
        "name": "Jumping Jacks",
        "primary_muscle": "cardio",
        "secondary_muscles": [],
        "equipment": "bodyweight",
        "is_compound": False,
        "movement_pattern": "conditioning",
        "measure": "seconds",
    },
    {
        "name": "High Knees",
        "primary_muscle": "cardio",
        "secondary_muscles": [],
        "equipment": "bodyweight",
        "is_compound": False,
        "movement_pattern": "conditioning",
        "measure": "seconds",
    },
    {
        "name": "Butt Kicks",
        "primary_muscle": "cardio",
        "secondary_muscles": [],
        "equipment": "bodyweight",
        "is_compound": False,
        "movement_pattern": "conditioning",
        "measure": "seconds",
    },
    {
        "name": "Mountain Climbers",
        "primary_muscle": "cardio",
        "secondary_muscles": [],
        "equipment": "bodyweight",
        "is_compound": False,
        "movement_pattern": "conditioning",
        "measure": "seconds",
    },
    {
        "name": "Squat Jumps",
        "primary_muscle": "cardio",
        "secondary_muscles": [],
        "equipment": "bodyweight",
        "is_compound": False,
        "movement_pattern": "conditioning",
        "measure": "seconds",
    },
    {
        "name": "Burpees",
        "primary_muscle": "cardio",
        "secondary_muscles": [],
        "equipment": "bodyweight",
        "is_compound": False,
        "movement_pattern": "conditioning",
        "measure": "seconds",
    },
    # --- Resistance bands (flat therapy bands or loops; see the module docstring) ---
    {
        "name": "Band Pull-Apart",
        "primary_muscle": "back",
        "secondary_muscles": ["shoulders", "traps"],
        "equipment": "bodyweight",
        "requires": ["bands"],
        "is_compound": False,
        "movement_pattern": "warmup_upper",
    },
    {
        "name": "Band External Rotation",
        "primary_muscle": "shoulders",
        "secondary_muscles": [],
        "equipment": "bodyweight",
        "requires": ["bands"],
        "is_compound": False,
        "movement_pattern": "warmup_upper",
    },
    {
        "name": "Band Shoulder Pass-Through",
        "primary_muscle": "shoulders",
        "secondary_muscles": ["back"],
        "equipment": "bodyweight",
        "requires": ["bands"],
        "is_compound": False,
        "movement_pattern": "warmup_upper",
    },
    {
        "name": "Banded Glute Bridge",
        "primary_muscle": "glutes",
        "secondary_muscles": ["hamstrings"],
        "equipment": "bodyweight",
        "requires": ["bands"],
        "is_compound": False,
        "movement_pattern": "warmup_lower",
    },
    {
        "name": "Banded Side Step",
        "primary_muscle": "glutes",
        "secondary_muscles": [],
        "equipment": "bodyweight",
        "requires": ["bands"],
        "is_compound": False,
        "movement_pattern": "warmup_lower",
    },
    {
        "name": "Banded Clamshell",
        "primary_muscle": "glutes",
        "secondary_muscles": [],
        "equipment": "bodyweight",
        "requires": ["bands"],
        "is_compound": False,
        "movement_pattern": "warmup_lower",
    },
    {
        "name": "Band Seated Row",
        "primary_muscle": "back",
        "secondary_muscles": ["biceps"],
        "equipment": "bodyweight",
        "requires": ["bands"],
        "is_compound": False,
        "movement_pattern": "pull_horizontal",
    },
    {
        "name": "Band Biceps Curl",
        "primary_muscle": "biceps",
        "secondary_muscles": ["forearms"],
        "equipment": "bodyweight",
        "requires": ["bands"],
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    {
        "name": "Band Overhead Triceps Extension",
        "primary_muscle": "triceps",
        "secondary_muscles": [],
        "equipment": "bodyweight",
        "requires": ["bands"],
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    {
        "name": "Band Lateral Raise",
        "primary_muscle": "shoulders",
        "secondary_muscles": [],
        "equipment": "bodyweight",
        "requires": ["bands"],
        "is_compound": False,
        "movement_pattern": "isolation",
    },
    {
        "name": "Step-Up with Knee Raise",
        "primary_muscle": "cardio",
        "secondary_muscles": [],
        "equipment": "bodyweight",
        "requires": ["step"],
        "is_compound": False,
        "movement_pattern": "conditioning",
        "measure": "seconds",
    },
]
