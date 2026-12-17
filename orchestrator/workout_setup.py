"""
Workout program builder setup — workout locations (what gear each place has),
the weekly training program, and the user's own exercises (a machine or a
variation the built-in list doesn't have).

A location's gear is the built-in equipment list (EQUIPMENT_TOKENS, which the
planner understands) plus the user's own equipment: free-text names for gear
the list doesn't have ("Resistance bands"). Own equipment only gates the
user's own exercises (`needs`); the planner never plans around it. A name that
is a built-in piece ("plyo box" = Step / box) is refused with a pointer to the
built-in one, so the planner isn't left blind to gear the user has.

An adjustable kettlebell is stored as `limits.kettlebell_adjustable`
{lightest_lbs, heaviest_lbs, step_lbs} plus the weights it expands to in
`kettlebell_weights_lbs`, which is all the planner reads.

One validation layer shared by the dashboard routes (`routes_workout.py`) and
the `workout_setup` chat tool, so both paths enforce the same rules. Every
function returns `{"ok": True, ...}` or `{"ok": False, "error": ...}` and
never raises for bad input.
"""

from __future__ import annotations

import logging
import math
import re
import sqlite3
import unicodedata
from typing import Any, Dict, List, Optional

from orchestrator import state_store
from orchestrator.exercises_seed import (
    CUSTOM_GEAR_PREFIX,
    EQUIPMENT_LABELS,
    EQUIPMENT_TOKENS,
    EXERCISE_EQUIPMENT,
    LB_PER_KG,
    LOCATION_TEMPLATES,
    MEASURES,
    MUSCLES,
    custom_gear_token,
    exercise_requires,
    kg_to_lb,
)

logger = logging.getLogger(__name__)

GOALS = ("strength", "muscle", "general")
MIN_DAYS, MAX_DAYS = 2, 6
MIN_MINUTES, MAX_MINUTES = 20, 120
MAX_LOCATIONS = 20
DEFAULT_DELOAD_WEEKS = 6
MIN_DELOAD_WEEKS, MAX_DELOAD_WEEKS = 3, 12  # 0 = no scheduled deload weeks
_MAX_NAME_LEN = 60
# Bells in a set, or settings of one adjustable kettlebell (5–50 lb by 2.5 = 19).
_MAX_KETTLEBELLS = 20
MAX_CUSTOM_EQUIPMENT = 20  # own equipment names per location
_MAX_LIST_INPUT = 100  # list length looked at before refusing outright
_MAX_LOAD_LBS = 300.0
_MAX_STEP_LBS = 50.0
MAX_CUSTOM_EXERCISES = 200
# Own-exercise names: letters/digits in any script, spaces and plain
# punctuation. No brackets/markup: the name is echoed into tool results.
_EXERCISE_NAME_RE = re.compile(r"\w[\w '’().,/&+\-]*")
# Main muscles whose own exercises default to a compound lift (3×8, longer rest).
_COMPOUND_MUSCLES = frozenset({"chest", "back", "quads", "hamstrings", "glutes"})


def _err(msg: str) -> Dict[str, Any]:
    return {"ok": False, "error": msg}


def _audit(before: Optional[dict], after: Optional[dict], changed_by: str) -> None:
    from orchestrator.config_writer import log_config_change

    log_config_change("workouts", before, after, changed_by=changed_by)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def clean_name(raw: Any) -> Optional[str]:
    """Strip control chars + whitespace; None if empty or too long."""
    if not isinstance(raw, str):
        return None
    # Controls, invisible format chars (zero-width, bidi overrides) and line/
    # paragraph separators → space: a name is echoed into tool results.
    raw = "".join(" " if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") else ch for ch in raw)
    name = " ".join(raw.split())
    if not name or len(name) > _MAX_NAME_LEN:
        return None
    return name


# Default-ignorable letters that render blank ("Plankㅤ", "ㅤ"): Hangul fillers,
# Khmer inherent vowels. Variation selectors are marks, which the name regex refuses.
_INVISIBLE_LETTERS = frozenset("\u115f\u1160\u17b4\u17b5\u3164\uffa0")
# Scripts that have look-alikes of Latin letters ("Рlank" with a Cyrillic Р).
_LATIN_LOOKALIKE_SCRIPTS = frozenset({"CYRILLIC", "GREEK"})


def normalize_exercise_name(raw: Any) -> Optional[str]:
    """clean_name plus NFKC (fullwidth / math-bold letters → plain) and no blank-looking letters.

    So "Ｐｌａｎｋ" or "𝐏𝐥𝐚𝐧𝐤" is "Plank" (and matches the built-in one).
    """
    name = clean_name(raw)
    if not name:
        return None
    name = unicodedata.normalize("NFKC", name)
    return clean_name("".join(" " if ch in _INVISIBLE_LETTERS else ch for ch in name))


def valid_exercise_name(raw: Any) -> Optional[str]:
    """An exercise name safe to store and echo, or None.

    Letters/digits in any one script, spaces and plain punctuation (no
    brackets or markup: names are echoed into tool results), at most 60
    characters, and no Latin mixed with Cyrillic/Greek look-alikes.
    """
    name = normalize_exercise_name(raw)
    if not name or not _EXERCISE_NAME_RE.fullmatch(name):
        return None
    scripts = {unicodedata.name(ch, "?").split(" ")[0] for ch in name if ch.isalpha()}
    if "LATIN" in scripts and scripts & _LATIN_LOOKALIKE_SCRIPTS:
        return None
    return name


EXERCISE_NAME_RULE = (
    f"max {_MAX_NAME_LEN} characters: letters, numbers, spaces and - ' ( ) . , / & +, "
    "without mixing Latin and Cyrillic/Greek letters"
)


def clean_equipment(raw: Any) -> tuple[Optional[List[str]], List[str]]:
    """Return (tokens in vocabulary order, unknown tokens). (None, []) if not a list."""
    if not isinstance(raw, list):
        return None, []
    wanted = {t.strip().lower() if isinstance(t, str) else repr(t) for t in raw}
    unknown = sorted(t[:30] for t in wanted - set(EQUIPMENT_TOKENS))[:5]
    return [t for t in EQUIPMENT_TOKENS if t in wanted], unknown


def _norm_gear(text: str) -> str:
    """Lowercase words, singular-ish ("Dumbbells", "plyo boxes", "benches"), for the built-in check."""
    key = re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()
    if re.search(r"(?:x|ch|sh)es$", key):
        return key[:-2]
    return key[:-1] if key.endswith("s") and not key.endswith("ss") else key


# Other names people use for built-in gear. Typing one as own equipment gets
# "turn on X instead": own equipment is invisible to the planner. The
# dashboard gets this list (GET /api/workouts/locations) to warn before Save.
BUILTIN_GEAR_ALIASES: Dict[str, tuple[str, ...]] = {
    "step": ("box", "plyo box", "step platform", "aerobic step", "step up box", "step up platform", "stepper"),
    "pull_up_bar": ("pullup bar", "chin up bar", "chinup bar"),
    "kettlebell": ("adjustable kettlebell", "kb"),
    "dumbbells": ("adjustable dumbbell",),
    "cable": ("cable machine", "cables"),
    "squat_rack": ("power rack", "rack", "squat stand"),
    "ab_wheel": ("ab roller",),
    "bench": ("weight bench", "flat bench", "adjustable bench"),
    "bands": ("band", "resistance band", "theraband", "thera band", "exercise band", "loop band", "mini band"),
}
_BUILTIN_GEAR_INDEX: Dict[str, str] = {
    _norm_gear(name): token
    for token in EQUIPMENT_TOKENS
    for name in (token.replace("_", " "), EQUIPMENT_LABELS[token], *BUILTIN_GEAR_ALIASES.get(token, ()))
}


def builtin_gear_for(name: str) -> Optional[str]:
    """The built-in equipment token a name means ("Plyo box" → "step"), or None."""
    return _BUILTIN_GEAR_INDEX.get(_norm_gear(name))


def clean_custom_equipment(raw: Any, stored: Optional[List[str]] = None) -> tuple[Optional[List[str]], Optional[str]]:
    """Validate a list of own equipment names. Returns (names, None) or (None, error).

    Same character rules as an exercise name (the names are echoed into tool
    results). Duplicates (any case) collapse to the first spelling. A name the
    location already has (`stored`) skips the built-in check, so a later alias
    or token can't make every save of that location fail.
    """
    keep = {custom_gear_token(n) for n in stored or [] if isinstance(n, str)}
    if not isinstance(raw, list) or len(raw) > _MAX_LIST_INPUT:
        return None, "own equipment must be a list of names"
    out: List[str] = []
    seen: set[str] = set()
    for item in raw:
        name = valid_exercise_name(item)
        if not name:
            return None, f"own equipment names: {EXERCISE_NAME_RULE}"
        key = custom_gear_token(name)
        builtin = None if key in keep else builtin_gear_for(name)
        if builtin:
            how = (
                " and set it as an adjustable kettlebell"
                if builtin == "kettlebell" and "adjust" in name.lower()
                else ""
            )
            label = EQUIPMENT_LABELS[builtin]
            return None, f"'{name}' is already in the equipment list: turn on {label} ('{builtin}'){how} instead"
        if key not in seen:
            seen.add(key)
            out.append(name)
    if len(out) > MAX_CUSTOM_EQUIPMENT:
        return None, f"at most {MAX_CUSTOM_EQUIPMENT} pieces of own equipment per location"
    return out, None


def _num(value: Any, lo: float, hi: float) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):  # OverflowError: a 400-digit JSON integer
        return None
    return f if math.isfinite(f) and lo <= f <= hi else None


LIMIT_KEYS = (
    "dumbbell_max_lbs",
    "dumbbell_step_lbs",
    "kettlebell_weights_lbs",
    "kettlebell_adjustable",
    "band_colors",
    "kettlebell_unit",
)
MAX_BANDS = 8
_MAX_BAND_NAME = 20
# A band's name: letters in any script, words split by one space or hyphen ("yellow", "extra-heavy").
_BAND_NAME_RE = re.compile(r"[^\W\d_]+(?:[ -][^\W\d_]+)*")
_KB_KEYS = ("kettlebell_weights_lbs", "kettlebell_adjustable")
_ADJUSTABLE_KEYS = {
    "lb": frozenset({"lightest_lbs", "heaviest_lbs", "step_lbs"}),
    "kg": frozenset({"lightest_kg", "heaviest_kg", "step_kg"}),
}
KETTLEBELL_UNITS = ("lb", "kg")


def _empty(value: Any) -> bool:
    return value is None or (isinstance(value, (str, list, dict)) and not value)


def _bell_set(value: Any) -> tuple[Optional[List[float]], Optional[str]]:
    if not isinstance(value, list) or len(value) > _MAX_KETTLEBELLS:
        return None, f"kettlebell_weights_lbs must be a list of up to {_MAX_KETTLEBELLS} weights"
    weights = [_num(v, 1, _MAX_LOAD_LBS) for v in value]
    if any(w is None for w in weights):
        return None, f"each kettlebell weight must be 1–{_MAX_LOAD_LBS:.0f} lb"
    return sorted(set(weights)), None  # type: ignore[arg-type]


def _adjustable_bell(value: Any) -> tuple[Optional[Dict[str, float]], Optional[List[float]], Optional[str]]:
    """{lightest_lbs, heaviest_lbs, step_lbs} or {lightest_kg, heaviest_kg, step_kg} →
    (spec, the weights it sets to in lb, error).

    Weights run lightest, lightest + step, … in the spec's own unit and always
    end at the heaviest, even when the range isn't a whole number of steps;
    a kg spec's settings are then converted to lb (what the planner reads).
    """
    unit = next((u for u, keys in _ADJUSTABLE_KEYS.items() if isinstance(value, dict) and set(value) == keys), None)
    if unit is None:
        return (
            None,
            None,
            (
                "kettlebell_adjustable must be {lightest_lbs, heaviest_lbs, step_lbs} or {lightest_kg, heaviest_kg, step_kg}"
            ),
        )
    f, suffix = (LB_PER_KG, "kg") if unit == "kg" else (1.0, "lbs")
    lo = _num(value[f"lightest_{suffix}"], 1 / f, _MAX_LOAD_LBS / f)
    hi = _num(value[f"heaviest_{suffix}"], 1 / f, _MAX_LOAD_LBS / f)
    step = _num(value[f"step_{suffix}"], 0.5 / f, _MAX_STEP_LBS / f)
    if lo is None or hi is None:
        return (
            None,
            None,
            f"adjustable kettlebell: lightest and heaviest must be 1–{_MAX_LOAD_LBS:.0f} lb (or kg equivalent)",
        )
    if step is None:
        return None, None, f"adjustable kettlebell: step must be 0.5–{_MAX_STEP_LBS:.0f} lb (or kg equivalent)"
    if hi < lo:
        return None, None, "adjustable kettlebell: heaviest must be at least the lightest"
    n = int((hi - lo) / step + 1e-9) + 1
    if n > _MAX_KETTLEBELLS:
        return None, None, f"adjustable kettlebell: more than {_MAX_KETTLEBELLS} settings, use a bigger step"
    weights = [round(lo + i * step, 2) for i in range(n)]
    if hi - weights[-1] > 0.01:
        if n == _MAX_KETTLEBELLS:
            return None, None, f"adjustable kettlebell: more than {_MAX_KETTLEBELLS} settings, use a bigger step"
        weights.append(round(hi, 2))
    if unit == "kg":
        return {"lightest_kg": lo, "heaviest_kg": hi, "step_kg": step}, [kg_to_lb(w) for w in weights], None
    return {"lightest_lbs": lo, "heaviest_lbs": hi, "step_lbs": step}, weights, None


def _band_colors(value: Any) -> tuple[Optional[List[str]], Optional[str]]:
    """Band names, lightest first, as given (brands order colors differently). Lowercased, deduped."""
    rule = f"band_colors must be a list of up to {MAX_BANDS} names (letters, max {_MAX_BAND_NAME} each), lightest first"
    if not isinstance(value, list) or len(value) > MAX_BANDS:
        return None, rule
    out: List[str] = []
    for raw in value:
        # Same clean-up as names echoed into tool results: NFKC, no blank-looking letters.
        name = normalize_exercise_name(raw)
        name = name.lower() if name else None
        if (
            not name
            or len(name) > _MAX_BAND_NAME
            or not _BAND_NAME_RE.fullmatch(name)
            or not all(ch.isalpha() for ch in name if ch not in " -")
            or not valid_exercise_name(name)  # its script rule: no Latin mixed with Cyrillic/Greek look-alikes
        ):
            return None, rule
        if name not in out:
            out.append(name)
    return out, None


def _is_own_expansion(values: Dict[str, Any]) -> bool:
    """True when kettlebell_weights_lbs is exactly what kettlebell_adjustable expands to."""
    _, weights, err = _adjustable_bell(values.get("kettlebell_adjustable"))
    given = values.get("kettlebell_weights_lbs")
    if err or not isinstance(given, list):
        return False
    bells, err = _bell_set(given)
    return err is None and bells == weights


def merge_limits(existing: Dict[str, Any], raw: Any) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Merge a limits patch onto existing limits.

    Keys: dumbbell_max_lbs, dumbbell_step_lbs, kettlebell_weights_lbs (a set
    of bells), kettlebell_adjustable ({lightest_lbs, heaviest_lbs, step_lbs}:
    one adjustable bell, stored with the weights it expands to), band_colors
    (resistance bands, lightest first: only named in "go up a band" notes). A key set to
    null / "" / [] clears it. The two kettlebell keys replace each other; give
    at most one with a value (null for the other is fine; both is accepted only
    when the weights are exactly the adjustable bell's settings, as `get`
    returns them). Clearing kettlebell_weights_lbs clears both; clearing
    kettlebell_adjustable clears both only if an adjustable bell is stored.
    Unknown keys are an error.
    """
    if not isinstance(raw, dict):
        return None, "limits must be an object"
    out = dict(existing)
    for key, value in raw.items():
        if key not in LIMIT_KEYS:
            return None, f"unknown limit '{str(key)[:40]}'"
        if key in _KB_KEYS:
            continue
        if _empty(value):
            out.pop(key, None)
            continue
        if key == "kettlebell_unit":
            if value not in KETTLEBELL_UNITS:
                return None, "kettlebell_unit must be lb or kg"
            out[key] = value
        elif key == "band_colors":
            colors, err = _band_colors(value)
            if err:
                return None, err
            out[key] = colors
        elif key == "dumbbell_max_lbs":
            n = _num(value, 1, _MAX_LOAD_LBS)
            if n is None:
                return None, f"dumbbell_max_lbs must be 1–{_MAX_LOAD_LBS:.0f}"
            out[key] = n
        else:
            n = _num(value, 0.5, _MAX_STEP_LBS)
            if n is None:
                return None, f"dumbbell_step_lbs must be 0.5–{_MAX_STEP_LBS:.0f}"
            out[key] = n
    given = {k: raw[k] for k in _KB_KEYS if k in raw}
    if given:
        values = {k: v for k, v in given.items() if not _empty(v)}
        if len(values) > 1 and _is_own_expansion(values):
            # Both keys exactly as `get` returned them (a model echoing the limits back).
            values.pop("kettlebell_weights_lbs")
        if len(values) > 1:
            return (
                None,
                "give kettlebell_weights_lbs (a set of bells) or kettlebell_adjustable (one adjustable bell), not both",
            )
        if not values and "kettlebell_weights_lbs" not in given and "kettlebell_adjustable" not in out:
            # A lone kettlebell_adjustable: null where no adjustable bell is stored: keep the set of bells.
            return out, None
        for k in _KB_KEYS:
            out.pop(k, None)
        if "kettlebell_weights_lbs" in values:
            bells, err = _bell_set(values["kettlebell_weights_lbs"])
            if err:
                return None, err
            out["kettlebell_weights_lbs"] = bells
        elif "kettlebell_adjustable" in values:
            spec, bells, err = _adjustable_bell(values["kettlebell_adjustable"])
            if err:
                return None, err
            out["kettlebell_adjustable"] = spec
            out["kettlebell_weights_lbs"] = bells
            if spec and "lightest_kg" in spec:
                out["kettlebell_unit"] = "kg"  # a range given in kg is shown in kg
    return out, None


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def find_location(query: str, exact: bool = False) -> tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Resolve a spoken location name.

    Exact (case/punctuation-insensitive) match first, then a unique
    containment match either way ("downtown" → "Downtown Gym", "at home" →
    "Home"). Returns (match or None, all locations).
    """
    locations = state_store.list_workout_locations()
    q = _norm(query or "")
    if not q:
        return None, locations
    for loc in locations:
        if _norm(loc["name"]) == q:
            return loc, locations
    if exact:
        return None, locations
    padded_q = f" {q} "
    # Name inside the query as whole words ("at home"), or query inside the name ("downtown").
    hits = [loc for loc in locations if (n := _norm(loc["name"])) and (f" {n} " in padded_q or q in n)]
    if len(hits) == 1:
        return hits[0], locations
    return None, locations


def add_location(
    name: Any,
    template: Any = "commercial_gym",
    equipment: Any = None,
    limits: Any = None,
    changed_by: str = "user",
    custom_equipment: Any = None,
) -> Dict[str, Any]:
    clean = clean_name(name)
    if not clean:
        return _err(f"name is required (max {_MAX_NAME_LEN} characters)")
    own: List[str] = []
    if custom_equipment is not None:
        own_or_none, err = clean_custom_equipment(custom_equipment)
        if err or own_or_none is None:
            return _err(err or "own equipment must be a list of names")
        own = own_or_none
    if equipment is not None:
        tokens, unknown = clean_equipment(equipment)
        if tokens is None or unknown:
            return _err(f"unknown equipment: {', '.join(unknown) or 'equipment must be a list'}")
    else:
        tmpl = str(template or "commercial_gym")
        if tmpl not in LOCATION_TEMPLATES:
            return _err(f"template must be one of: {', '.join(LOCATION_TEMPLATES)}")
        tokens = list(LOCATION_TEMPLATES[tmpl])
    merged: Dict[str, Any] = {}
    if limits is not None:
        merged, err = merge_limits({}, limits)
        if err:
            return _err(err)
    if len(state_store.list_workout_locations()) >= MAX_LOCATIONS:
        return _err(f"at most {MAX_LOCATIONS} locations")
    try:
        loc = state_store.create_workout_location(clean, tokens, merged or {}, own)
    except sqlite3.IntegrityError:
        return _err(f"a location named '{clean}' already exists")
    _audit(None, loc, changed_by)
    logger.info("[WORKOUT] Location added: id=%d equipment=%d tokens own=%d", loc["id"], len(tokens), len(own))
    return {"ok": True, "location": loc}


def update_location(
    location_id: int,
    name: Any = None,
    equipment: Any = None,
    add_equipment: Any = None,
    remove_equipment: Any = None,
    limits: Any = None,
    changed_by: str = "user",
    custom_equipment: Any = None,
    add_custom_equipment: Any = None,
    remove_custom_equipment: Any = None,
) -> Dict[str, Any]:
    """Change a location. `custom_equipment` replaces the own-equipment list;
    `add_custom_equipment` / `remove_custom_equipment` edit it (applied after a replace).
    """
    before = state_store.get_workout_location(location_id)
    if not before:
        return _err("location not found")

    new_name = None
    if name is not None:
        new_name = clean_name(name)
        if not new_name:
            return _err(f"name must be 1–{_MAX_NAME_LEN} characters")

    new_equipment: Optional[List[str]] = None
    if equipment is not None:
        new_equipment, unknown = clean_equipment(equipment)
        if new_equipment is None or unknown:
            return _err(f"unknown equipment: {', '.join(unknown) or 'equipment must be a list'}")
    if add_equipment is not None or remove_equipment is not None:
        add, unknown_a = clean_equipment(add_equipment if add_equipment is not None else [])
        rem, unknown_r = clean_equipment(remove_equipment if remove_equipment is not None else [])
        if add is None or rem is None or unknown_a or unknown_r:
            bad = unknown_a + unknown_r
            return _err(f"unknown equipment: {', '.join(bad) or 'equipment lists must be lists'}")
        current = set(new_equipment if new_equipment is not None else before["equipment"])
        current = (current | set(add)) - set(rem)
        new_equipment = [t for t in EQUIPMENT_TOKENS if t in current]

    new_custom, err = _edit_custom_equipment(
        before.get("custom_equipment") or [], custom_equipment, add_custom_equipment, remove_custom_equipment
    )
    if err:
        return _err(err)

    new_limits = None
    if limits is not None:
        new_limits, err = merge_limits(before.get("limits") or {}, limits)
        if err:
            return _err(err)

    try:
        after = state_store.update_workout_location(location_id, new_name, new_equipment, new_limits, new_custom)
    except sqlite3.IntegrityError:
        return _err(f"a location named '{new_name}' already exists")
    if not after:
        return _err("location not found")
    _audit(before, after, changed_by)
    logger.info(
        "[WORKOUT] Location updated: id=%d equipment=%d tokens own=%d",
        location_id,
        len(after["equipment"]),
        len(after.get("custom_equipment") or []),
    )
    return {"ok": True, "location": after}


def _edit_custom_equipment(
    current: List[str], replace: Any, add: Any, remove: Any
) -> tuple[Optional[List[str]], Optional[str]]:
    """The new own-equipment list, None for unchanged, or an error."""
    if replace is None and add is None and remove is None:
        return None, None
    result = list(current)
    if replace is not None:
        replaced, err = clean_custom_equipment(replace, stored=current)
        if err or replaced is None:
            return None, err or "own equipment must be a list of names"
        result = replaced
    if remove is not None:
        if not isinstance(remove, list) or len(remove) > _MAX_LIST_INPUT:
            return None, "remove_custom_equipment must be a list of names"
        keys = set()
        for raw in remove:
            name = normalize_exercise_name(raw)
            key = custom_gear_token(name) if name else None
            if key not in {custom_gear_token(c) for c in result}:
                have = ", ".join(result) or "none"
                return None, f"not in this location's own equipment (it has: {have})"
            keys.add(key)
        result = [c for c in result if custom_gear_token(c) not in keys]
    if add is not None:
        added, err = clean_custom_equipment(add)
        if err or added is None:
            return None, err or "add_custom_equipment must be a list of names"
        have = {custom_gear_token(c) for c in result}
        result += [a for a in added if custom_gear_token(a) not in have]
    if len(result) > MAX_CUSTOM_EQUIPMENT:
        return None, f"at most {MAX_CUSTOM_EQUIPMENT} pieces of own equipment per location"
    return result, None


def remove_location(location_id: int, changed_by: str = "user") -> Dict[str, Any]:
    before = state_store.get_workout_location(location_id)
    if not before or not state_store.delete_workout_location(location_id):
        return _err("location not found")
    _audit(before, None, changed_by)
    logger.info("[WORKOUT] Location removed: id=%d", location_id)
    return {"ok": True, "removed": before["name"]}


# ---------------------------------------------------------------------------
# Program
# ---------------------------------------------------------------------------


def set_program(
    goal: Any,
    days_per_week: Any,
    session_minutes: Any,
    deload_every_weeks: Any = None,
    changed_by: str = "user",
) -> Dict[str, Any]:
    """Save the program. `deload_every_weeks`: 0 = off, 3–12; None keeps the current value.

    The deload cycle counts trained sessions in this program, so changing the
    cadence in place re-reads the position against the new cycle length (the
    next deload can move earlier or later).
    """
    goal_s = str(goal or "general").strip().lower()
    if goal_s not in GOALS:
        return _err(f"goal must be one of: {', '.join(GOALS)}")
    try:
        days = int(days_per_week)
        minutes = int(session_minutes)
    except (TypeError, ValueError, OverflowError):
        return _err("days_per_week and session_minutes must be whole numbers")
    if not (MIN_DAYS <= days <= MAX_DAYS):
        return _err(f"days_per_week must be {MIN_DAYS}–{MAX_DAYS}")
    if not (MIN_MINUTES <= minutes <= MAX_MINUTES):
        return _err(f"session_minutes must be {MIN_MINUTES}–{MAX_MINUTES}")
    before = state_store.get_active_program()
    if deload_every_weeks is None:
        deload = int(before["deload_every_weeks"]) if before else DEFAULT_DELOAD_WEEKS
    else:
        try:
            deload = int(deload_every_weeks)
        except (TypeError, ValueError, OverflowError):
            deload = -1
        if isinstance(deload_every_weeks, float) and not deload_every_weeks.is_integer():
            deload = -1
        if isinstance(deload_every_weeks, bool) or not (deload == 0 or MIN_DELOAD_WEEKS <= deload <= MAX_DELOAD_WEEKS):
            return _err(f"deload_every_weeks must be 0 (off) or {MIN_DELOAD_WEEKS}–{MAX_DELOAD_WEEKS}")
    if before and before["days_per_week"] == days:
        if before["goal"] == goal_s and before["session_minutes"] == minutes and before["deload_every_weeks"] == deload:
            return {"ok": True, "program": before, "unchanged": True}
        # Same split → update in place so the next-day position isn't reset.
        program = state_store.update_active_program(before["id"], goal_s, minutes, deload)
    else:
        program = state_store.set_active_program(goal_s, days, minutes, deload)
    _audit(before, program, changed_by)
    logger.info("[WORKOUT] Program set: %s, %d days/week, %d min, deload every %d wk", goal_s, days, minutes, deload)
    return {"ok": True, "program": program}


def clear_program(changed_by: str = "user") -> Dict[str, Any]:
    before = state_store.get_active_program()
    if not before:
        return _err("no active program")
    state_store.clear_active_program()
    _audit(before, None, changed_by)
    logger.info("[WORKOUT] Program cleared: id=%d", before["id"])
    return {"ok": True}


# ---------------------------------------------------------------------------
# The user's own exercises
# ---------------------------------------------------------------------------


def add_custom_exercise(
    name: Any,
    primary_muscle: Any,
    equipment: Any,
    measure: Any = "reps",
    is_compound: Any = None,
    changed_by: str = "user",
    needs: Any = None,
) -> Dict[str, Any]:
    """Save one of the user's own exercises so it can be added to workouts and logged.

    equipment is what the load is (bodyweight, dumbbell, barbell, kettlebell,
    cable, machine); it decides which locations offer the exercise, the same
    way as for the built-in list. needs (optional) is one more piece of gear it
    takes: a built-in one ("step", "Bench") or the name of the user's own
    equipment on some location ("Resistance bands"); only places with it then
    offer the exercise. measure: reps or seconds (holds, cardio).
    is_compound defaults by main muscle (chest/back/legs/glutes = compound).
    The planner never picks these on its own.
    """
    clean = valid_exercise_name(name)
    if not clean:
        return _err(f"name is required ({EXERCISE_NAME_RULE})")
    muscle = str(primary_muscle or "").strip().lower()
    if muscle not in MUSCLES:
        return _err(f"muscle must be one of: {', '.join(MUSCLES)}")
    equip = str(equipment or "").strip().lower()
    if equip not in EXERCISE_EQUIPMENT:
        return _err(f"equipment must be one of: {', '.join(EXERCISE_EQUIPMENT)}")
    meas = str(measure or "reps").strip().lower()
    if meas not in MEASURES:
        return _err(f"measure must be one of: {', '.join(MEASURES)}")
    compound = is_compound if isinstance(is_compound, bool) else (muscle in _COMPOUND_MUSCLES and meas == "reps")
    requires = exercise_requires({"equipment": equip})
    needs_given = not (needs is None or (isinstance(needs, str) and not needs.strip()))
    if needs_given:
        extra, err = _resolve_needs(needs)
        if err or extra is None:
            return _err(err or "unknown equipment")
        if extra not in requires:
            requires.append(extra)
    try:
        ex = state_store.create_custom_exercise(
            clean,
            muscle,
            equip,
            requires,
            compound,
            meas,
            max_custom=MAX_CUSTOM_EXERCISES,
        )
    except state_store.CustomExerciseLimitReached:
        return _err(f"at most {MAX_CUSTOM_EXERCISES} of your own exercises")
    if ex is None:
        return _err(f"'{clean}' is already in the exercise list")
    _audit(None, {"exercise": ex}, changed_by)
    logger.info(
        "[WORKOUT] Own exercise added: equipment=%s measure=%s needs=%s",
        equip,
        meas,
        "own" if any(t.startswith(CUSTOM_GEAR_PREFIX) for t in requires) else ("builtin" if needs_given else "none"),
    )
    return {"ok": True, "exercise": ex}


def _resolve_needs(raw: Any) -> tuple[Optional[str], Optional[str]]:
    """A `needs` value → its requires token: a built-in token/name, or own equipment some location has."""
    if not isinstance(raw, str):
        return None, "needs must be an equipment name"
    if raw.strip().lower() in EQUIPMENT_TOKENS:
        return raw.strip().lower(), None
    name = normalize_exercise_name(raw)
    if not name:
        return None, "needs must be an equipment name"
    builtin = builtin_gear_for(name)
    if builtin:
        return builtin, None
    owned = {
        custom_gear_token(n): n
        for loc in state_store.list_workout_locations()
        for n in loc.get("custom_equipment") or []
        if isinstance(n, str)
    }
    token = custom_gear_token(name)
    if token in owned:
        return token, None
    if not owned:
        return None, "needs: no location has own equipment yet; add it to a location first"
    return None, f"needs must be built-in equipment or your own equipment ({', '.join(sorted(set(owned.values())))})"


def remove_custom_exercise(name: Any, changed_by: str = "user") -> Dict[str, Any]:
    """Delete one of the user's own exercises (built-in ones can't be removed). History is kept."""
    clean = normalize_exercise_name(name)
    if not clean:
        return _err("name is required")
    removed = state_store.delete_custom_exercise(clean)
    if not removed:
        return _err("exercise not found")
    _audit({"exercise": removed}, None, changed_by)
    logger.info("[WORKOUT] Own exercise removed")
    return {"ok": True, "removed": removed}
