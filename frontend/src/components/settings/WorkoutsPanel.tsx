'use client';

import { useState, useEffect, useCallback, useRef } from 'react';
import { Loader2, Plus, Trash2, Save, X, Check } from 'lucide-react';
import { settingsApi, SettingsApiError, type LocationTemplate } from '@/lib/settings-api';
import type { WorkoutGoal, WorkoutLocation, WorkoutProgram } from '@/lib/types';
import { Button } from '@/components/ui';
import type { DirtyRegister } from '@/app/(private)/settings/page';
import { friendlyError } from '@/lib/errors';
import {
  EQUIPMENT_LABELS,
  MAX_GEAR_NAME,
  bandColorsProblem,
  builtInGearFor,
  checkAdjustableKettlebell,
  gearNameProblem,
  kgToLb,
  lbToKg,
  type WeightUnit,
  parseBandColors,
} from '@/lib/workout-gear';

const GOAL_LABELS: Record<WorkoutGoal, string> = {
  general: 'General fitness',
  strength: 'Strength (heavier, fewer reps)',
  muscle: 'Muscle (moderate weight, more reps)',
};

const TEMPLATE_LABELS: Record<LocationTemplate, string> = {
  commercial_gym: 'Full commercial gym',
  home_basic: 'Home: dumbbells + kettlebell',
  empty: 'Nothing (bodyweight only)',
};

interface ProgramDraft {
  goal: WorkoutGoal;
  days_per_week: number;
  session_minutes: number;
  deload_every_weeks: number;
}

const DEFAULT_PROGRAM: ProgramDraft = { goal: 'general', days_per_week: 3, session_minutes: 45, deload_every_weeks: 6 };

const DELOAD_OPTIONS = [0, 4, 5, 6, 8];

const MINUTE_OPTIONS = [20, 30, 45, 60, 75, 90, 120];

function programToDraft(p: WorkoutProgram | null): ProgramDraft {
  return p
    ? {
        goal: p.goal,
        days_per_week: p.days_per_week,
        session_minutes: p.session_minutes,
        deload_every_weeks: p.deload_every_weeks ?? DEFAULT_PROGRAM.deload_every_weeks,
      }
    : DEFAULT_PROGRAM;
}

type KettlebellMode = 'set' | 'adjustable';

interface LocationDraft {
  equipment: string[];
  custom_equipment: string[];
  dumbbell_max_lbs: string;
  dumbbell_step_lbs: string;
  kettlebell_mode: KettlebellMode;
  /** The unit the kettlebell numbers below are typed in (stored in lb either way). */
  kettlebell_unit: WeightUnit;
  /** Comma list in kettlebell_unit. */
  kettlebell_weights_lbs: string;
  kb_lightest: string;
  kb_heaviest: string;
  kb_step: string;
  /** Comma list, lightest first. */
  band_colors: string;
}

function toDraft(loc: WorkoutLocation): LocationDraft {
  const adj = loc.limits.kettlebell_adjustable;
  const unit: WeightUnit = loc.limits.kettlebell_unit === 'kg' ? 'kg' : 'lb';
  const fromLb = (lb: number) => (unit === 'kg' ? lbToKg(lb) : lb);
  // A range keeps the unit it was given in; one in lb shown in kg is converted.
  const range =
    adj && 'lightest_kg' in adj
      ? [adj.lightest_kg, adj.heaviest_kg, adj.step_kg]
      : adj
        ? [fromLb(adj.lightest_lbs), fromLb(adj.heaviest_lbs), unit === 'kg' ? lbToKg(adj.step_lbs) : adj.step_lbs]
        : null;
  return {
    equipment: [...loc.equipment],
    custom_equipment: [...(loc.custom_equipment ?? [])],
    dumbbell_max_lbs: loc.limits.dumbbell_max_lbs?.toString() ?? '',
    dumbbell_step_lbs: loc.limits.dumbbell_step_lbs?.toString() ?? '',
    kettlebell_mode: adj ? 'adjustable' : 'set',
    kettlebell_unit: unit,
    // For an adjustable bell this is what it sets to: switching to "a set"
    // starts from those weights instead of an empty box.
    kettlebell_weights_lbs: (loc.limits.kettlebell_weights_lbs ?? []).map(fromLb).join(', '),
    kb_lightest: String(range?.[0] ?? ''),
    kb_heaviest: String(range?.[1] ?? ''),
    kb_step: String(range?.[2] ?? ''),
    band_colors: (loc.limits.band_colors ?? []).join(', '),
  };
}

function sameDraft(a: LocationDraft, b: LocationDraft): boolean {
  const sameKettlebell =
    a.kettlebell_mode === b.kettlebell_mode &&
    a.kettlebell_unit === b.kettlebell_unit &&
    (a.kettlebell_mode === 'set'
      ? a.kettlebell_weights_lbs.replace(/\s/g, '') === b.kettlebell_weights_lbs.replace(/\s/g, '')
      : a.kb_lightest === b.kb_lightest && a.kb_heaviest === b.kb_heaviest && a.kb_step === b.kb_step);
  return (
    a.equipment.slice().sort().join() === b.equipment.slice().sort().join() &&
    a.custom_equipment.join('\n') === b.custom_equipment.join('\n') &&
    a.dumbbell_max_lbs === b.dumbbell_max_lbs &&
    a.dumbbell_step_lbs === b.dumbbell_step_lbs &&
    parseBandColors(a.band_colors).join('\n') === parseBandColors(b.band_colors).join('\n') &&
    sameKettlebell
  );
}

/** '' → null (clears the limit), otherwise a number (NaN is rejected by the backend). */
function numOrNull(raw: string): number | null {
  return raw.trim() === '' ? null : Number(raw);
}

const KB_MODES: Array<{ value: KettlebellMode; label: string }> = [
  { value: 'set', label: 'A set of kettlebells' },
  { value: 'adjustable', label: 'One adjustable kettlebell' },
];

const KB_FIELDS = [
  ['kb_lightest', 'Lightest', { lb: 'e.g. 10', kg: 'e.g. 12' }],
  ['kb_heaviest', 'Heaviest', { lb: 'e.g. 40', kg: 'e.g. 32' }],
  ['kb_step', 'Goes up by', { lb: 'e.g. 5', kg: 'e.g. 2' }],
] as const;

const KB_UNITS: WeightUnit[] = ['lb', 'kg'];

/** The typed kettlebell numbers, converted when the unit is switched (so 12 kg doesn't become 12 lb). */
function convertKettlebellDraft(d: LocationDraft, unit: WeightUnit): Partial<LocationDraft> {
  if (unit === d.kettlebell_unit) return {};
  const conv = (raw: string) => {
    const n = Number(raw);
    if (raw.trim() === '' || !Number.isFinite(n)) return raw;
    return String(unit === 'kg' ? lbToKg(n) : kgToLb(n));
  };
  return {
    kettlebell_unit: unit,
    kb_lightest: conv(d.kb_lightest),
    kb_heaviest: conv(d.kb_heaviest),
    kb_step: conv(d.kb_step),
    kettlebell_weights_lbs: d.kettlebell_weights_lbs
      .split(',')
      .map((x) => conv(x.trim()))
      .filter(Boolean)
      .join(', '),
  };
}

/** Why the kettlebell part of a draft can't be saved, or null. An adjustable bell needs all three numbers. */
function kettlebellProblem(d: LocationDraft): string | null {
  if (!d.equipment.includes('kettlebell') || d.kettlebell_mode !== 'adjustable') return null;
  if ([d.kb_lightest, d.kb_heaviest, d.kb_step].some((v) => v.trim() === '')) {
    return 'Fill in all three numbers, or pick “A set of kettlebells”.';
  }
  return (
    checkAdjustableKettlebell(Number(d.kb_lightest), Number(d.kb_heaviest), Number(d.kb_step), d.kettlebell_unit)
      .error ?? null
  );
}

/** Kettlebell weights: the bells you own, or one adjustable bell's range. */
function KettlebellFields({
  locationId,
  draft: d,
  onChange,
}: {
  locationId: number;
  draft: LocationDraft;
  onChange: (change: Partial<LocationDraft>) => void;
}) {
  const blank = [d.kb_lightest, d.kb_heaviest, d.kb_step].every((v) => v.trim() === '');
  const problem = kettlebellProblem(d);
  const unit = d.kettlebell_unit;
  const check = problem
    ? null
    : checkAdjustableKettlebell(Number(d.kb_lightest), Number(d.kb_heaviest), Number(d.kb_step), unit);
  const hintId = `kb-hint-${locationId}`;

  // WAI-ARIA radiogroup (as in AppearancePanel): arrows move the choice, Tab enters/leaves once.
  const onKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    const move = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
    if (!move) return;
    e.preventDefault();
    const i = KB_MODES.findIndex((m) => m.value === d.kettlebell_mode);
    const next = KB_MODES[(i + move + KB_MODES.length) % KB_MODES.length].value;
    onChange({ kettlebell_mode: next });
    e.currentTarget.querySelector<HTMLButtonElement>(`[data-value="${next}"]`)?.focus();
  };

  return (
    <fieldset className="space-y-2">
      <legend className="text-xs uppercase tracking-wider text-content-muted mb-2">Kettlebell</legend>
      <div role="radiogroup" aria-label="Kettlebell weights in" className="segmented inline-flex">
        {KB_UNITS.map((u) => (
          <button
            key={u}
            type="button"
            role="radio"
            aria-checked={unit === u}
            onClick={() => onChange(convertKettlebellDraft(d, u))}
            className={`segmented-item px-4 ${unit === u ? 'segmented-item-active' : ''}`}
          >
            {u}
          </button>
        ))}
      </div>
      <div role="radiogroup" aria-label="Kind of kettlebell" onKeyDown={onKeyDown} className="segmented sm:max-w-md">
        {KB_MODES.map((m) => {
          const selected = d.kettlebell_mode === m.value;
          return (
            <button
              key={m.value}
              type="button"
              role="radio"
              data-value={m.value}
              aria-checked={selected}
              tabIndex={selected ? 0 : -1}
              onClick={() => onChange({ kettlebell_mode: m.value })}
              className={`segmented-item ${selected ? 'segmented-item-active' : ''}`}
            >
              {m.label}
            </button>
          );
        })}
      </div>
      {d.kettlebell_mode === 'set' ? (
        <label className="flex flex-col gap-1.5 sm:max-w-xs">
          <span className="text-xs uppercase tracking-wider text-content-muted">Weights you have ({unit})</span>
          <input
            type="text"
            inputMode="decimal"
            value={d.kettlebell_weights_lbs}
            onChange={(e) => onChange({ kettlebell_weights_lbs: e.target.value })}
            placeholder={unit === 'kg' ? 'e.g. 16, 24' : 'e.g. 35, 53'}
            className="input"
          />
        </label>
      ) : (
        <>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            {KB_FIELDS.map(([field, label, placeholders]) => (
              <label key={field} className="flex flex-col gap-1.5">
                <span className="text-xs uppercase tracking-wider text-content-muted">
                  {label} ({unit})
                </span>
                <input
                  type="number"
                  inputMode="decimal"
                  min={unit === 'kg' ? 0.25 : field === 'kb_step' ? 0.5 : 1}
                  max={field === 'kb_step' ? (unit === 'kg' ? 22 : 50) : unit === 'kg' ? 136 : 300}
                  step={unit === 'kg' ? 0.25 : 0.5}
                  value={d[field]}
                  onChange={(e) => onChange({ [field]: e.target.value })}
                  placeholder={placeholders[unit]}
                  aria-describedby={hintId}
                  className="input"
                />
              </label>
            ))}
          </div>
          <p id={hintId} aria-live="polite" className={`text-xs ${problem && !blank ? 'text-danger' : 'text-content-muted'}`}>
            {blank
              ? 'Its lightest and heaviest setting, and how much each step adds.'
              : (problem ?? `Jess will use: ${check?.weights?.join(', ')} ${unit}.`)}
          </p>
          <p className="text-xs text-content-muted">
            If the jumps aren’t even (8, 12, 20, 25…), pick “A set of kettlebells” and list each setting.
          </p>
        </>
      )}
    </fieldset>
  );
}

/** "Your bands, lightest first", with the order Jess will name (or why it won't be accepted). */
function BandColorsField({
  locationId,
  value,
  onChange,
}: {
  locationId: number;
  value: string;
  onChange: (value: string) => void;
}) {
  const colors = parseBandColors(value);
  const problem = bandColorsProblem(colors);
  const hintId = `band-hint-${locationId}`;
  let hint = 'Sessions here start with two short band moves. When one gets easy, Jess tells you to go up a band.';
  if (problem) hint = problem;
  else if (colors.length === 1 && colors[0].includes(' ')) {
    hint = `That’s one band called “${colors[0]}”. Separate bands with commas.`;
  } else if (colors.length > 1) hint = `Lightest to heaviest: ${colors.join(' → ')}.`;
  return (
    <div className="flex flex-col gap-1.5 sm:max-w-sm">
      <label htmlFor={`band-colors-${locationId}`} className="text-xs uppercase tracking-wider text-content-muted">
        Your bands, lightest first
      </label>
      <input
        id={`band-colors-${locationId}`}
        type="text"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder="e.g. yellow, red, green"
        aria-describedby={hintId}
        className="input"
      />
      <p id={hintId} aria-live="polite" className={`text-xs ${problem ? 'text-danger' : 'text-content-muted'}`}>
        {hint}
      </p>
    </div>
  );
}

interface PanelProps {
  registerDirty?: DirtyRegister;
}

export default function WorkoutsPanel({ registerDirty }: PanelProps = {}) {
  const [loading, setLoading] = useState(true);
  const [disabled, setDisabled] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [working, setWorking] = useState(false);

  const [program, setProgram] = useState<WorkoutProgram | null>(null);
  const [programDraft, setProgramDraft] = useState<ProgramDraft>(DEFAULT_PROGRAM);

  const [locations, setLocations] = useState<WorkoutLocation[]>([]);
  const [vocabulary, setVocabulary] = useState<string[]>(Object.keys(EQUIPMENT_LABELS));
  const [labels, setLabels] = useState<Record<string, string>>(EQUIPMENT_LABELS);
  const [aliases, setAliases] = useState<Record<string, string[]>>({});
  const [maxOwnGear, setMaxOwnGear] = useState(20);
  const [drafts, setDrafts] = useState<Record<number, LocationDraft>>({});
  // The "add your own equipment" text box, per location.
  const [gearInput, setGearInput] = useState<Record<number, string>>({});
  const gearInputRefs = useRef<Record<number, HTMLInputElement | null>>({});
  // Errors shown on the location's own card (the top banner is off-screen on a phone).
  const [locError, setLocError] = useState<Record<number, string>>({});
  const [newName, setNewName] = useState('');
  const [newTemplate, setNewTemplate] = useState<LocationTemplate>('commercial_gym');

  // `refresh` re-reads server state after a save WITHOUT the full-panel
  // spinner, keeping unsaved edits elsewhere on the panel: drafts are only
  // replaced for `resetIds`, and the program draft only when `resetProgram`.
  const load = useCallback(
    async (refresh?: { resetIds: number[]; resetProgram: boolean }) => {
      if (!refresh) setLoading(true);
      setError(null);
      try {
        const [prog, locs] = await Promise.all([
          settingsApi.getWorkoutProgram(),
          settingsApi.listWorkoutLocations(),
        ]);
        setProgram(prog.program);
        if (!refresh || refresh.resetProgram) setProgramDraft(programToDraft(prog.program));
        setLocations(locs.locations);
        setVocabulary(locs.equipment_vocabulary);
        setLabels({ ...EQUIPMENT_LABELS, ...(locs.equipment_labels ?? {}) });
        setAliases(locs.equipment_aliases ?? {});
        if (locs.max_custom_equipment) setMaxOwnGear(locs.max_custom_equipment);
        setDrafts((prev) =>
          Object.fromEntries(
            locs.locations.map((l) => [
              l.id,
              refresh && prev[l.id] && !refresh.resetIds.includes(l.id) ? prev[l.id] : toDraft(l),
            ]),
          ),
        );
      } catch (e) {
        // Workout routes aren't mounted when the feature is off.
        if (e instanceof SettingsApiError && e.status === 404) setDisabled(true);
        else setError(friendlyError(e, 'Couldn’t load workout settings.'));
      } finally {
        if (!refresh) setLoading(false);
      }
    },
    [],
  );

  useEffect(() => {
    load();
  }, [load]);

  const programBaseline = programToDraft(program);
  const programDirty =
    programBaseline.goal !== programDraft.goal ||
    programBaseline.days_per_week !== programDraft.days_per_week ||
    programBaseline.session_minutes !== programDraft.session_minutes ||
    programBaseline.deload_every_weeks !== programDraft.deload_every_weeks;
  const dirtyLocationIds = locations
    .filter((l) => drafts[l.id] && !sameDraft(drafts[l.id], toDraft(l)))
    .map((l) => l.id);

  const gearTyped = locations.some((l) => (gearInput[l.id] ?? '').trim() !== '');

  useEffect(() => {
    registerDirty?.(
      'workouts',
      programDirty || dirtyLocationIds.length > 0 || newName.trim() !== '' || gearTyped,
    );
  }, [programDirty, dirtyLocationIds.length, newName, gearTyped, registerDirty]);

  async function run(
    action: () => Promise<unknown>,
    success: string,
    failure: string,
    reset: { resetIds: number[]; resetProgram: boolean } = { resetIds: [], resetProgram: false },
    locId?: number,
  ) {
    setWorking(true);
    setError(null);
    setStatusMsg(null);
    if (locId !== undefined) showLocError(locId, null);
    try {
      await action();
      setStatusMsg(success);
      await load(reset);
    } catch (e) {
      const msg = friendlyError(e, failure, { preferDetail: true });
      if (locId !== undefined) showLocError(locId, msg);
      else setError(msg);
    } finally {
      setWorking(false);
    }
  }

  function saveProgram() {
    return run(() => settingsApi.setWorkoutProgram(programDraft), 'Program saved.', 'Couldn’t save the program.', {
      resetIds: [],
      resetProgram: true,
    });
  }

  function clearProgram() {
    if (!confirm('Turn off the weekly program? Jess goes back to planning day by day.')) return;
    return run(() => settingsApi.clearWorkoutProgram(), 'Program turned off.', 'Couldn’t turn off the program.', {
      resetIds: [],
      resetProgram: true,
    });
  }

  function addLocation() {
    const name = newName.trim();
    if (!name) {
      setError('Give the location a name.');
      return;
    }
    return run(
      async () => {
        await settingsApi.createWorkoutLocation(name, newTemplate);
        setNewName('');
      },
      `Added ${name}.`,
      'Couldn’t add that location.',
    );
  }

  function showLocError(id: number, msg: string | null) {
    setLocError((prev) => {
      if (msg) return { ...prev, [id]: msg };
      if (!(id in prev)) return prev;
      const next = { ...prev };
      delete next[id];
      return next;
    });
  }

  function kettlebellLimits(d: LocationDraft) {
    // The two kettlebell keys replace each other: send one, null the other.
    // (kettlebellProblem has already refused a half-filled adjustable one.)
    if (!d.equipment.includes('kettlebell')) return { kettlebell_weights_lbs: null, kettlebell_adjustable: null };
    const kg = d.kettlebell_unit === 'kg';
    // Stored in lb; kettlebell_unit says to show and log this place's kettlebells in kg.
    const unit = { kettlebell_unit: kg ? ('kg' as const) : null };
    if (d.kettlebell_mode === 'adjustable') {
      const [lo, hi, step] = [Number(d.kb_lightest), Number(d.kb_heaviest), Number(d.kb_step)];
      return {
        ...unit,
        kettlebell_weights_lbs: null,
        kettlebell_adjustable: kg
          ? { lightest_kg: lo, heaviest_kg: hi, step_kg: step }
          : { lightest_lbs: lo, heaviest_lbs: hi, step_lbs: step },
      };
    }
    const bells = d.kettlebell_weights_lbs
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean)
      .map(Number)
      .map((n) => (kg ? kgToLb(n) : n));
    return { ...unit, kettlebell_weights_lbs: bells.length ? bells : null, kettlebell_adjustable: null };
  }

  function saveLocation(loc: WorkoutLocation) {
    const d = drafts[loc.id];
    const kbProblem = kettlebellProblem(d);
    if (kbProblem) {
      showLocError(loc.id, kbProblem);
      return;
    }
    // Text typed in the own-equipment box but never Added is saved too.
    let own = d.custom_equipment;
    if ((gearInput[loc.id] ?? '').trim()) {
      const typed = checkGearName(loc.id, gearInput[loc.id]);
      if ('error' in typed) {
        showLocError(loc.id, typed.error);
        return;
      }
      own = [...own, typed.name];
      updateDraft(loc.id, { custom_equipment: own });
      setGearInput((prev) => ({ ...prev, [loc.id]: '' }));
    }
    const hasDumbbells = d.equipment.includes('dumbbells');
    return run(
      () =>
        settingsApi.updateWorkoutLocation(loc.id, {
          equipment: d.equipment,
          custom_equipment: own,
          // Limits for gear that's toggled off are cleared, not sent hidden.
          limits: {
            dumbbell_max_lbs: hasDumbbells ? numOrNull(d.dumbbell_max_lbs) : null,
            dumbbell_step_lbs: hasDumbbells ? numOrNull(d.dumbbell_step_lbs) : null,
            band_colors: d.equipment.includes('bands') && parseBandColors(d.band_colors).length
              ? parseBandColors(d.band_colors)
              : null,
            ...kettlebellLimits(d),
          },
        }),
      `Saved ${loc.name}.`,
      `Couldn’t save ${loc.name}.`,
      { resetIds: [loc.id], resetProgram: false },
      loc.id,
    );
  }

  function undoLocation(loc: WorkoutLocation) {
    updateDraft(loc.id, toDraft(loc));
    setGearInput((prev) => ({ ...prev, [loc.id]: '' }));
    showLocError(loc.id, null);
  }

  function deleteLocation(loc: WorkoutLocation) {
    if (!confirm(`Delete ${loc.name}? Past workouts there are kept.`)) return;
    return run(() => settingsApi.deleteWorkoutLocation(loc.id), `Deleted ${loc.name}.`, `Couldn’t delete ${loc.name}.`, {
      resetIds: [loc.id],
      resetProgram: false,
    });
  }

  function updateDraft(id: number, change: Partial<LocationDraft>) {
    setDrafts((prev) => ({ ...prev, [id]: { ...prev[id], ...change } }));
    showLocError(id, null);
  }

  /** A typed own-equipment name, tidied and checked against this location's draft. */
  function checkGearName(id: number, raw: string): { name: string } | { error: string } {
    const name = raw.trim().replace(/\s+/g, ' ');
    const problem = gearNameProblem(name);
    if (problem) return { error: problem };
    const builtIn = builtInGearFor(name, labels, aliases);
    if (builtIn) {
      const label = labels[builtIn] ?? builtIn;
      const adjustable = builtIn === 'kettlebell' && /adjust/i.test(name) ? ', then pick “One adjustable kettlebell”' : '';
      return { error: `${label} is already in the list above: turn it on there${adjustable}.` };
    }
    const current = drafts[id]?.custom_equipment ?? [];
    if (current.some((g) => g.toLocaleLowerCase() === name.toLocaleLowerCase())) {
      return { error: `${name} is already on this list.` };
    }
    if (current.length >= maxOwnGear) return { error: `At most ${maxOwnGear} pieces of your own equipment per place.` };
    return { name };
  }

  function addOwnGear(id: number) {
    if (!(gearInput[id] ?? '').trim()) return;
    const checked = checkGearName(id, gearInput[id]);
    if ('error' in checked) {
      showLocError(id, checked.error);
      return;
    }
    updateDraft(id, { custom_equipment: [...(drafts[id]?.custom_equipment ?? []), checked.name] });
    setGearInput((prev) => ({ ...prev, [id]: '' }));
    gearInputRefs.current[id]?.focus();
  }

  function removeOwnGear(id: number, name: string) {
    updateDraft(id, { custom_equipment: (drafts[id]?.custom_equipment ?? []).filter((g) => g !== name) });
    // The removed chip's button is gone: keep keyboard focus in this card.
    gearInputRefs.current[id]?.focus();
  }

  function toggleEquipment(id: number, token: string) {
    const current = drafts[id]?.equipment ?? [];
    updateDraft(id, {
      equipment: current.includes(token) ? current.filter((t) => t !== token) : [...current, token],
    });
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center py-10">
        <Loader2 className="animate-spin text-brand-500" size={24} />
      </div>
    );
  }

  if (disabled) {
    return (
      <div className="space-y-2">
        <h2 className="text-lg font-semibold text-content-primary">Workouts</h2>
        <p className="text-sm text-content-secondary">Workout tracking isn’t enabled on this install.</p>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-lg font-semibold text-content-primary">Workouts</h2>
        <p className="text-sm text-content-secondary mt-1">
          Your weekly program, and what equipment each place you train has. Jess only plans
          exercises the place you’re at can support.
        </p>
      </div>

      {(error || statusMsg) && (
        <div
          role={error ? 'alert' : 'status'}
          className={`text-sm rounded-md px-3 py-2 ${
            error ? 'bg-danger/10 border border-danger/30 text-danger' : 'bg-success/10 border border-success/30 text-success'
          }`}
        >
          {error ?? statusMsg}
        </div>
      )}

      {/* Program */}
      <section className="space-y-3">
        <h3 className="text-sm font-semibold text-content-primary">Weekly program</h3>
        {program ? (
          <p className="text-sm text-content-secondary">
            {program.split.join(' / ')} · next up: <span className="text-content-primary">{program.next_day_label}</span> ·
            about {program.exercises_per_session} exercises per session
            {program.deload?.is_deload
              ? ' · this week is a deload week'
              : program.deload?.sessions_until_deload != null &&
                ` · deload week in ${program.deload.sessions_until_deload} session${
                  program.deload.sessions_until_deload === 1 ? '' : 's'
                }`}
          </p>
        ) : (
          <p className="text-sm text-content-muted italic">
            No program yet. Jess plans each workout from what you trained recently.
          </p>
        )}
        <div className="grid sm:grid-cols-2 gap-3">
          <label className="flex flex-col gap-1.5">
            <span className="text-xs uppercase tracking-wider text-content-muted">Goal</span>
            <select
              value={programDraft.goal}
              onChange={(e) => setProgramDraft({ ...programDraft, goal: e.target.value as WorkoutGoal })}
              className="input"
            >
              {(Object.keys(GOAL_LABELS) as WorkoutGoal[]).map((g) => (
                <option key={g} value={g}>
                  {GOAL_LABELS[g]}
                </option>
              ))}
            </select>
          </label>
          <label className="flex flex-col gap-1.5">
            <span className="text-xs uppercase tracking-wider text-content-muted">Days per week</span>
            <select
              value={programDraft.days_per_week}
              onChange={(e) => setProgramDraft({ ...programDraft, days_per_week: Number(e.target.value) })}
              className="input"
            >
              {[2, 3, 4, 5, 6].map((d) => (
                <option key={d} value={d}>
                  {d}
                </option>
              ))}
            </select>
          </label>
          <label className="flex flex-col gap-1.5">
            <span className="text-xs uppercase tracking-wider text-content-muted">Minutes per session</span>
            <select
              value={programDraft.session_minutes}
              onChange={(e) => setProgramDraft({ ...programDraft, session_minutes: Number(e.target.value) })}
              className="input"
            >
              {/* Keep a value set by chat (e.g. 50) selectable. */}
              {Array.from(new Set([...MINUTE_OPTIONS, programDraft.session_minutes]))
                .sort((a, b) => a - b)
                .map((m) => (
                  <option key={m} value={m}>
                    {m} min
                  </option>
                ))}
            </select>
          </label>
          <label className="flex flex-col gap-1.5">
            <span className="text-xs uppercase tracking-wider text-content-muted">Lighter deload week</span>
            <select
              value={programDraft.deload_every_weeks}
              onChange={(e) => setProgramDraft({ ...programDraft, deload_every_weeks: Number(e.target.value) })}
              className="input"
            >
              {Array.from(new Set([...DELOAD_OPTIONS, programDraft.deload_every_weeks]))
                .sort((a, b) => a - b)
                .map((w) => (
                  <option key={w} value={w}>
                    {w === 0 ? 'Never' : `After every ${w} weeks of training`}
                  </option>
                ))}
            </select>
          </label>
        </div>
        <p className="text-xs text-content-muted">
          Weights go up when you finish every set, hold when you miss, and drop ~10% after two misses in a row.
          A deload week is lighter on purpose so you recover; it counts weeks of planned sessions you actually
          trained, not calendar weeks. Exercises stay the same until the next deload, then rotate.
        </p>
        <div className="flex items-center gap-2">
          <Button type="button" variant="primary" onClick={saveProgram} disabled={working || (!!program && !programDirty)}>
            {working ? <Loader2 size={14} className="animate-spin" /> : <Save size={14} />}
            {program ? 'Save program' : 'Start program'}
          </Button>
          {program && (
            <Button type="button" variant="secondary" onClick={clearProgram} disabled={working}>
              <X size={14} />
              Turn off
            </Button>
          )}
        </div>
      </section>

      {/* Locations */}
      <section className="space-y-3">
        <h3 className="text-sm font-semibold text-content-primary">Where you train</h3>
        {locations.length === 0 && (
          <p className="text-sm text-content-muted italic">
            No locations yet. Without one, Jess assumes a full gym.
          </p>
        )}
        <ul className="space-y-3">
          {locations.map((loc) => {
            const d = drafts[loc.id];
            if (!d) return null;
            const typedGear = (gearInput[loc.id] ?? '').trim() !== '';
            const dirty = dirtyLocationIds.includes(loc.id) || typedGear;
            const kbProblem = kettlebellProblem(d);
            const bandProblem = d.equipment.includes('bands') ? bandColorsProblem(parseBandColors(d.band_colors)) : null;
            return (
              <li key={loc.id} className="rounded-lg border border-line bg-surface-base/40 p-4 space-y-3">
                <div className="flex items-center justify-between gap-3">
                  <p className="text-sm font-medium text-content-primary truncate">{loc.name}</p>
                  <button
                    type="button"
                    onClick={() => deleteLocation(loc)}
                    disabled={working}
                    aria-label={`Delete ${loc.name}`}
                    className="p-2.5 rounded-md border border-line text-content-primary hover:bg-danger/20 hover:text-danger hover:border-danger/40 disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-500"
                  >
                    <Trash2 size={14} />
                  </button>
                </div>
                <fieldset>
                  <legend className="text-xs uppercase tracking-wider text-content-muted mb-2">Equipment</legend>
                  <div className="flex flex-wrap gap-2">
                    {vocabulary.map((token) => {
                      const on = d.equipment.includes(token);
                      return (
                        <button
                          key={token}
                          type="button"
                          onClick={() => toggleEquipment(loc.id, token)}
                          aria-pressed={on}
                          className={`inline-flex items-center gap-1.5 px-3 py-2 min-h-[40px] rounded-full text-sm border transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-500 ${
                            on
                              ? 'border-brand-500/60 bg-brand-500/15 text-brand-500'
                              : 'border-line text-content-secondary hover:border-line-strong hover:text-content-primary'
                          }`}
                        >
                          {on && <Check size={12} aria-hidden="true" />}
                          {labels[token] ?? token}
                        </button>
                      );
                    })}
                  </div>
                </fieldset>
                {d.equipment.includes('dumbbells') && (
                  <div className="grid sm:grid-cols-2 gap-3">
                    <label className="flex flex-col gap-1.5">
                      <span className="text-xs uppercase tracking-wider text-content-muted">Heaviest dumbbell (lb)</span>
                      <input
                        type="number"
                        min={1}
                        max={300}
                        step={0.5}
                        value={d.dumbbell_max_lbs}
                        onChange={(e) => updateDraft(loc.id, { dumbbell_max_lbs: e.target.value })}
                        placeholder="no limit"
                        className="input"
                      />
                    </label>
                    <label className="flex flex-col gap-1.5">
                      <span className="text-xs uppercase tracking-wider text-content-muted">Dumbbell step (lb)</span>
                      <input
                        type="number"
                        min={0.5}
                        max={50}
                        step={0.5}
                        value={d.dumbbell_step_lbs}
                        onChange={(e) => updateDraft(loc.id, { dumbbell_step_lbs: e.target.value })}
                        placeholder="e.g. 2.5"
                        className="input"
                      />
                    </label>
                  </div>
                )}
                {d.equipment.includes('kettlebell') && (
                  <KettlebellFields locationId={loc.id} draft={d} onChange={(change) => updateDraft(loc.id, change)} />
                )}
                {d.equipment.includes('bands') && (
                  <BandColorsField locationId={loc.id} value={d.band_colors} onChange={(band_colors) => updateDraft(loc.id, { band_colors })} />
                )}
                <fieldset>
                  <legend className="text-xs uppercase tracking-wider text-content-muted mb-1">
                    Your own equipment
                  </legend>
                  <p className="text-xs text-content-muted mb-2">
                    For gear that isn’t in the list above. Jess doesn’t plan around it, but an exercise you
                    create can need it: then it’s only offered at places that have it.
                  </p>
                  {d.custom_equipment.length > 0 && (
                    <ul className="flex flex-wrap gap-2 mb-2">
                      {d.custom_equipment.map((name) => (
                        <li
                          key={name}
                          className="inline-flex items-center pl-3 min-h-[40px] rounded-full text-sm border border-brand-500/60 bg-brand-500/15 text-brand-500"
                        >
                          {name}
                          <button
                            type="button"
                            onClick={() => removeOwnGear(loc.id, name)}
                            aria-label={`Remove ${name}`}
                            className="inline-flex items-center justify-center min-h-[40px] min-w-[40px] -my-px rounded-full hover:bg-brand-500/20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-500"
                          >
                            <X size={14} aria-hidden="true" />
                          </button>
                        </li>
                      ))}
                    </ul>
                  )}
                  <div className="flex items-center gap-2">
                    <input
                      ref={(el) => {
                        gearInputRefs.current[loc.id] = el;
                      }}
                      type="text"
                      value={gearInput[loc.id] ?? ''}
                      onChange={(e) => {
                        setGearInput((prev) => ({ ...prev, [loc.id]: e.target.value }));
                        showLocError(loc.id, null);
                      }}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') {
                          e.preventDefault();
                          addOwnGear(loc.id);
                        }
                      }}
                      maxLength={MAX_GEAR_NAME}
                      placeholder="e.g. Foam roller"
                      aria-label={`Add your own equipment to ${loc.name}`}
                      className="input flex-1 min-w-0"
                    />
                    <Button
                      type="button"
                      variant="secondary"
                      onClick={() => addOwnGear(loc.id)}
                      disabled={working || !(gearInput[loc.id] ?? '').trim()}
                    >
                      <Plus size={14} />
                      Add
                    </Button>
                  </div>
                </fieldset>
                {locError[loc.id] && (
                  <p role="alert" className="text-sm text-danger">
                    {locError[loc.id]}
                  </p>
                )}
                {dirty && (
                  <div className="flex items-center gap-2">
                    <Button
                      type="button"
                      variant="primary"
                      onClick={() => saveLocation(loc)}
                      disabled={working || !!kbProblem || !!bandProblem}
                    >
                      {working ? <Loader2 size={14} className="animate-spin" /> : <Save size={14} />}
                      Save
                    </Button>
                    <Button
                      type="button"
                      variant="secondary"
                      onClick={() => undoLocation(loc)}
                      disabled={working}
                    >
                      <X size={14} />
                      Undo
                    </Button>
                  </div>
                )}
              </li>
            );
          })}
        </ul>

        <form
          className="rounded-lg border border-dashed border-line p-4 space-y-3"
          onSubmit={(e) => {
            e.preventDefault();
            addLocation();
          }}
        >
          <div className="grid sm:grid-cols-2 gap-3">
            <label className="flex flex-col gap-1.5">
              <span className="text-xs uppercase tracking-wider text-content-muted">New location</span>
              <input
                type="text"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                maxLength={60}
                placeholder="e.g. Home, or your gym's name"
                className="input"
              />
            </label>
            <label className="flex flex-col gap-1.5">
              <span className="text-xs uppercase tracking-wider text-content-muted">Start from</span>
              <select
                value={newTemplate}
                onChange={(e) => setNewTemplate(e.target.value as LocationTemplate)}
                className="input"
              >
                {(Object.keys(TEMPLATE_LABELS) as LocationTemplate[]).map((t) => (
                  <option key={t} value={t}>
                    {TEMPLATE_LABELS[t]}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <Button type="submit" variant="primary" disabled={working}>
            <Plus size={14} />
            Add location
          </Button>
        </form>
      </section>
    </div>
  );
}
