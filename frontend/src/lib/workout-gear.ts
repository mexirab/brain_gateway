// Workout equipment helpers shared by Settings → Workouts and the workouts page.
// The backend (orchestrator/exercises_seed.py + workout_setup.py) is the source
// of truth: labels come from /api/workouts/locations when it sends them, and
// the server re-validates everything this file only previews.

import type { WorkoutLocation } from './types';

/** Fallback labels, same as exercises_seed.EQUIPMENT_LABELS. */
export const EQUIPMENT_LABELS: Record<string, string> = {
  barbell: 'Barbell',
  squat_rack: 'Squat rack',
  bench: 'Bench',
  step: 'Step / box',
  trap_bar: 'Trap bar',
  dumbbells: 'Dumbbells',
  kettlebell: 'Kettlebell',
  cable: 'Cable station',
  machines: 'Machines',
  leg_press: 'Leg press',
  pull_up_bar: 'Pull-up bar',
  dip_station: 'Dip station',
  ab_wheel: 'Ab wheel',
  bands: 'Resistance bands',
};

/** Same cap as workout_setup._MAX_KETTLEBELLS. */
export const MAX_KETTLEBELL_SETTINGS = 20;

export type AdjustableCheck = { weights: number[]; error?: undefined } | { weights?: undefined; error: string };

/**
 * The weights an adjustable kettlebell sets to (lightest, lightest + step, …,
 * always ending at the heaviest), or why the numbers don't work. Mirrors
 * workout_setup._adjustable_bell, which is what's actually saved.
 */
export type WeightUnit = 'lb' | 'kg';

/** Weights are stored in lb; a location can show its kettlebells in kg. Same as exercises_seed. */
export const LB_PER_KG = 2.20462262;
export const kgToLb = (kg: number) => Math.round(kg * LB_PER_KG * 100) / 100;
/** To the nearest 0.5 kg: bells and plates come in whole or half kilos. */
export const lbToKg = (lb: number) => Math.round((lb / LB_PER_KG) * 2) / 2;

export function checkAdjustableKettlebell(
  lightest: number,
  heaviest: number,
  step: number,
  unit: WeightUnit = 'lb',
): AdjustableCheck {
  if (![lightest, heaviest, step].every(Number.isFinite)) return { error: 'Fill in all three numbers.' };
  // The server's limits are in lb (1–300, steps 0.5–50); check the kg numbers against the same.
  const f = unit === 'kg' ? LB_PER_KG : 1;
  if (lightest * f < 1 || lightest * f > 300 || heaviest * f > 300) {
    return { error: unit === 'kg' ? 'Weights go from 0.5 to 136 kg.' : 'Weights go from 1 to 300 lb.' };
  }
  if (step * f < 0.5 || step * f > 50) {
    return { error: unit === 'kg' ? 'It has to go up by 0.25 to 22 kg.' : 'It has to go up by 0.5 to 50 lb.' };
  }
  if (heaviest < lightest) return { error: 'The heaviest has to be at least the lightest.' };
  const tooMany = { error: `That’s more than ${MAX_KETTLEBELL_SETTINGS} settings: use a bigger jump.` };
  const n = Math.floor((heaviest - lightest) / step + 1e-9) + 1;
  if (n > MAX_KETTLEBELL_SETTINGS) return tooMany;
  const weights = Array.from({ length: n }, (_, i) => Math.round((lightest + i * step) * 100) / 100);
  if (heaviest - weights[weights.length - 1] > 0.01) {
    if (n === MAX_KETTLEBELL_SETTINGS) return tooMany;
    weights.push(Math.round(heaviest * 100) / 100);
  }
  return { weights };
}

/** Same rule as workout_setup.valid_exercise_name (the server decides; this only warns early). */
const GEAR_NAME_RE = /^[\p{L}\p{N}_][\p{L}\p{N}_ '’().,/&+-]*$/u;
export const MAX_GEAR_NAME = 60;

/** Why a typed own-equipment name won't be accepted, or null. */
export function gearNameProblem(name: string): string | null {
  if (!name) return 'Type a name first.';
  if (name.length > MAX_GEAR_NAME || !GEAR_NAME_RE.test(name)) {
    return `Use letters, numbers, spaces and - ' ( ) . , / & + (up to ${MAX_GEAR_NAME} characters).`;
  }
  return null;
}

/** Same caps as workout_setup._band_colors. */
export const MAX_BANDS = 8;
const MAX_BAND_NAME = 20;
const BAND_NAME_RE = /^\p{L}+(?:[ -]\p{L}+)*$/u;

/** "yellow, red; green" → ["yellow", "red", "green"] (commas or semicolons; spaces inside a name kept). */
export function parseBandColors(raw: string): string[] {
  return raw
    .split(/[,;]/)
    .map((s) => s.trim().replace(/\s+/g, ' ').toLocaleLowerCase())
    .filter(Boolean);
}

/** Why a bands list won't be accepted, or null. Mirrors the server rule in plain words. */
export function bandColorsProblem(colors: string[]): string | null {
  if (colors.length > MAX_BANDS) return `At most ${MAX_BANDS} bands.`;
  if (colors.some((c) => c.length > MAX_BAND_NAME || !BAND_NAME_RE.test(c))) {
    return `Band names are letters only (up to ${MAX_BAND_NAME} each), separated by commas.`;
  }
  return null;
}

/** Every own-equipment name across locations, first spelling wins (case-insensitive), A–Z. */
export function ownGearNames(locations: WorkoutLocation[]): string[] {
  const byKey = new Map<string, string>();
  for (const loc of locations) {
    for (const name of loc.custom_equipment ?? []) {
      const key = name.toLocaleLowerCase();
      if (!byKey.has(key)) byKey.set(key, name);
    }
  }
  return [...byKey.values()].sort((a, b) => a.localeCompare(b));
}

/** Same as workout_setup._norm_gear: lowercase words, a plural ending dropped ("boxes", "dumbbells"). */
function normGear(text: string): string {
  const key = text.toLocaleLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
  if (/(?:x|ch|sh)es$/.test(key)) return key.slice(0, -2);
  return key.endsWith('s') && !key.endsWith('ss') ? key.slice(0, -1) : key;
}

/**
 * The built-in token a typed name means — by token, label or one of the
 * server's aliases ("plyo box" → step) — else null.
 */
export function builtInGearFor(
  name: string,
  labels: Record<string, string>,
  aliases: Record<string, string[]> = {},
): string | null {
  const key = normGear(name);
  if (!key) return null;
  for (const [token, label] of Object.entries(labels)) {
    const names = [token.replace(/_/g, ' '), label, ...(aliases[token] ?? [])];
    if (names.some((n) => normGear(n) === key)) return token;
  }
  return null;
}
