'use client';

import { useCallback, useEffect, useState } from 'react';
import { Dumbbell, Sparkles, Check, Trash2, History, Plus, X, Info, Timer } from 'lucide-react';
import { api } from '@/lib/api';
import { Button, Card, Skeleton } from '@/components/ui';
import { friendlyError } from '@/lib/errors';
import { ExerciseInfoModal } from '@/components/workouts/ExerciseInfoModal';
import { CustomExerciseForm } from '@/components/workouts/CustomExerciseForm';
import { EQUIPMENT_LABELS, lbToKg, ownGearNames } from '@/lib/workout-gear';
import { HoldTimerButton } from '@/components/workouts/HoldTimerButton';
import { RestTimer } from '@/components/workouts/RestTimer';
import {
  DEFAULT_REST_SECONDS,
  describeSet,
  formatRest,
  keepScreenAwake,
  loadRest,
  nextPendingSet,
  primeChime,
  saveRest,
  startRest,
  suspendChime,
  type RestState,
} from '@/lib/workout-timer';
import type {
  WorkoutTodayResponse,
  WorkoutToday,
  WorkoutHistorySession,
  WorkoutSet,
  WorkoutExerciseGroup,
  ExerciseCatalogEntry,
  WorkoutLocation,
  WorkoutProgram,
} from '@/lib/types';

type SetField = 'weight' | 'reps' | 'seconds';
type SetInputs = Record<number, Record<SetField, string>>;

const EMPTY_INPUT: Record<SetField, string> = { weight: '', reps: '', seconds: '' };
/** Add-exercise picker value that opens the "create your own" form. */
const NEW_EXERCISE = '__new__';

function heldSeconds(startedAt: number): number {
  return Math.max(1, Math.floor((Date.now() - startedAt) / 1000));
}

/** "Bodyweight · 30 s per set · rest 45 s between sets" under the exercise name. */
function ExerciseSummary({ ex }: { ex: WorkoutExerciseGroup }) {
  const parts: string[] = [];
  if (ex.band) parts.push('Resistance band');
  else if (ex.equipment === 'bodyweight') parts.push('Bodyweight');
  if (ex.measure === 'seconds') {
    const target = (ex.sets.find((s) => !s.completed) ?? ex.sets[0])?.target_seconds;
    if (target) parts.push(`${target} s per set`);
  }
  if (ex.rest_seconds) parts.push(`rest ${formatRest(ex.rest_seconds)} between sets`);
  if (parts.length === 0) return null;
  const text = parts.join(' · ');
  return (
    <p className="text-xs text-content-muted mt-0.5 flex items-center gap-1">
      {ex.rest_seconds ? <Timer size={11} className="shrink-0" aria-hidden /> : null}
      {text[0].toUpperCase() + text.slice(1)}
    </p>
  );
}

function isActiveWorkout(w: WorkoutTodayResponse | null): w is WorkoutToday {
  return !!w && w.has_workout === true;
}

export default function WorkoutsPage() {
  const [today, setToday] = useState<WorkoutTodayResponse | null>(null);
  const [history, setHistory] = useState<WorkoutHistorySession[]>([]);
  const [catalog, setCatalog] = useState<ExerciseCatalogEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [generating, setGenerating] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [inputs, setInputs] = useState<SetInputs>({});
  const [addPickerOpen, setAddPickerOpen] = useState(false);
  const [addSelection, setAddSelection] = useState('');
  const [locations, setLocations] = useState<WorkoutLocation[]>([]);
  // Built-in equipment as {token, label}, for "Also needs" on your own exercises.
  const [builtInGear, setBuiltInGear] = useState<Array<{ value: string; label: string }>>([]);
  const [program, setProgram] = useState<WorkoutProgram | null>(null);
  // '' = no location chosen (whole catalog). Defaults to the most recently used.
  const [locationId, setLocationId] = useState<string>('');
  const [howTo, setHowTo] = useState<string | null>(null);
  const [creatingExercise, setCreatingExercise] = useState(false);
  const [rest, setRestState] = useState<RestState | null>(null);
  // The one timed set (plank, jumping jacks) whose stopwatch is running.
  const [hold, setHold] = useState<{ setId: number; startedAt: number } | null>(null);

  const updateRest = useCallback((next: RestState | null) => {
    setRestState(next);
    saveRest(next);
  }, []);

  // A rest that was running before a reload picks up where it was.
  useEffect(() => {
    setRestState(loadRest());
  }, []);

  // Keep the phone from locking while a rest or hold runs: a locked iPhone
  // stops the page, so the end would go unseen. The browser drops the lock
  // whenever the page is hidden; take it again when it's back.
  const timing = rest !== null || hold !== null;
  useEffect(() => {
    keepScreenAwake(timing);
    if (!timing) return;
    const onVisible = () => {
      if (document.visibilityState === 'visible') keepScreenAwake(true);
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => document.removeEventListener('visibilitychange', onVisible);
  }, [timing]);
  useEffect(
    () => () => {
      keepScreenAwake(false);
      suspendChime();
    },
    [],
  );

  const fetchAll = useCallback(async () => {
    try {
      const [t, h] = await Promise.all([
        api.workoutToday(),
        api.workoutHistory(14),
      ]);
      setToday(t);
      setHistory(h.sessions);
      setError(null);

      if (isActiveWorkout(t)) {
        const next: SetInputs = {};
        for (const ex of t.exercises) {
          for (const s of ex.sets) {
            const lbs = s.weight_lbs ?? s.target_weight_lbs;
            next[s.id] = {
              // Shown (and typed) in kg for a kettlebell at a place set to kg.
              weight: lbs == null ? '' : ex.weight_unit === 'kg' ? String(lbToKg(lbs)) : String(lbs),
              reps:
                s.reps?.toString() ?? s.target_reps?.toString() ?? '',
              seconds:
                s.seconds?.toString() ?? s.target_seconds?.toString() ?? '',
            };
          }
        }
        setInputs(next);
      }
    } catch (e) {
      setError(friendlyError(e, 'Couldn’t load your workout.'));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchAll();
  }, [fetchAll]);

  // Program + locations are optional extras — a failure here must not break
  // logging sets, so it only warns.
  const loadSetup = useCallback(() => {
    Promise.all([api.workoutLocations(), api.workoutProgram()])
      .then(([locs, prog]) => {
        setLocations(locs.locations);
        const labels = { ...EQUIPMENT_LABELS, ...(locs.equipment_labels ?? {}) };
        setBuiltInGear(locs.equipment_vocabulary.map((t) => ({ value: t, label: labels[t] ?? t })));
        setProgram(prog.program);
        // List is most-recently-used first. Only preselect when that means
        // something (the only location, or one you've used) — otherwise an
        // alphabetical first entry would silently pick the wrong gear.
        const first = locs.locations[0];
        if (first && (locs.locations.length === 1 || first.last_used_at)) {
          setLocationId((cur) => cur || String(first.id));
        }
      })
      .catch((e) => console.warn('Workout program/locations load failed', e));
  }, []);

  useEffect(() => {
    loadSetup();
  }, [loadSetup]);

  // The add-exercise picker only offers what today's location supports.
  const todayLocationId = isActiveWorkout(today) ? today.location_id : null;
  const loadCatalog = useCallback(() => {
    api
      .workoutExercises(todayLocationId)
      .then(setCatalog)
      .catch((e) => {
        console.warn('Exercise catalog load failed', e);
      });
  }, [todayLocationId]);
  useEffect(() => {
    loadCatalog();
  }, [loadCatalog]);

  const handleGenerate = async () => {
    setGenerating(true);
    setError(null);
    try {
      const res = await api.generateWorkout(locationId ? Number(locationId) : null);
      if (!res.ok) {
        setError(res.error || 'Failed to generate workout');
      } else {
        if (res.location_mismatch) {
          setError('Today’s workout is already planned for another location — delete it to plan a new one here.');
        }
        await fetchAll();
      }
    } catch (e) {
      setError(friendlyError(e, 'Couldn’t generate a workout.'));
      // The picked location may have been deleted elsewhere — refresh the list.
      setLocationId('');
      loadSetup();
    } finally {
      setGenerating(false);
    }
  };

  const handleLogSet = async (s: WorkoutSet, ex: WorkoutExerciseGroup) => {
    const vals = inputs[s.id];
    if (!vals) return;
    const timed = ex.measure === 'seconds';
    // Bodyweight and timed moves have no weight to enter (a value is still
    // taken as added load, e.g. a weighted dip). Everything else needs one.
    const weightOptional = timed || ex.equipment === 'bodyweight';
    const unit = ex.weight_unit === 'kg' ? 'kg' : 'lb';
    let weight: number | null = null;
    if (vals.weight.trim() !== '') {
      weight = parseFloat(vals.weight);
      if (isNaN(weight) || weight < 0) {
        setError(`Enter a valid weight in ${unit}`);
        return;
      }
      if (weight === 0) {
        if (!weightOptional) {
          setError(`Enter the weight in ${unit}`);
          return;
        }
        weight = null;
      }
    } else if (!weightOptional) {
      setError(`Enter the weight in ${unit}`);
      return;
    }
    let reps: number | null = null;
    let seconds: number | null = null;
    if (timed) {
      // Ticked while the stopwatch runs: the time on the clock is the set.
      seconds = hold?.setId === s.id ? heldSeconds(hold.startedAt) : parseInt(vals.seconds, 10);
      if (isNaN(seconds) || seconds < 1) {
        setError('Enter how many seconds you held it');
        return;
      }
    } else {
      reps = parseInt(vals.reps, 10);
      if (isNaN(reps) || reps < 1) {
        setError('Enter the reps');
        return;
      }
    }
    primeChime(); // a tap: lets the rest timer's chime play on iOS
    if (hold?.setId === s.id) {
      // Kept in the box: if the save fails, a retry logs the time held, not the target.
      updateInput(s.id, 'seconds', String(seconds));
      setHold(null);
    }
    try {
      await api.logSet({
        exercise: ex.name,
        ...(unit === 'kg' ? { weight_kg: weight } : { weight_lbs: weight }),
        reps,
        seconds,
        set_id: s.id,
        workout_id: s.workout_id,
      });
      setError(null);
      if (isActiveWorkout(today) && !today.ended_at) {
        const next = nextPendingSet(today.exercises, s.id);
        updateRest(
          next
            ? startRest(ex.rest_seconds ?? s.rest_seconds ?? DEFAULT_REST_SECONDS, describeSet(next))
            : null,
        );
      }
      await fetchAll();
    } catch (e) {
      setError(friendlyError(e, 'Couldn’t log that set.'));
    }
  };

  const startHold = (s: WorkoutSet) => {
    if (hold && hold.setId !== s.id) {
      // Only one stopwatch at a time: the other set keeps what it reached.
      updateInput(hold.setId, 'seconds', String(heldSeconds(hold.startedAt)));
    }
    setHold({ setId: s.id, startedAt: Date.now() });
  };

  const stopHold = (s: WorkoutSet, seconds: number) => {
    updateInput(s.id, 'seconds', String(seconds));
    setHold(null);
  };

  const handleDeleteSet = async (id: number) => {
    try {
      await api.deleteWorkoutSet(id);
      await fetchAll();
    } catch (e) {
      setError(friendlyError(e, 'Couldn’t delete that set.'));
    }
  };

  const handleEndWorkout = async () => {
    if (!isActiveWorkout(today)) return;
    try {
      await api.endWorkout(today.workout_id);
      updateRest(null);
      setHold(null);
      await fetchAll();
    } catch (e) {
      setError(friendlyError(e, 'Couldn’t end the workout.'));
    }
  };

  const handleDeleteWorkout = async (workoutId: number, label: string) => {
    if (!confirm(`Delete ${label} and all its sets? This cannot be undone.`)) return;
    try {
      const res = await api.deleteWorkout(workoutId);
      if (!res.ok) {
        setError('Workout could not be deleted (already gone?)');
        await fetchAll();
        return;
      }
      if (isActiveWorkout(today) && workoutId === today.workout_id) {
        updateRest(null);
        setHold(null);
      }
      await fetchAll();
    } catch (e) {
      setError(friendlyError(e, 'Couldn’t delete that workout.'));
    }
  };

  const handleRemoveExercise = async (workoutId: number, name: string) => {
    if (!confirm(`Remove ${name} from today's workout? Completed sets are kept.`)) return;
    try {
      const res = await api.modifyWorkout(workoutId, { remove_exercises: [name] });
      if (!res.ok) {
        setError(`Could not remove ${name}`);
        await fetchAll();
        return;
      }
      await fetchAll();
    } catch (e) {
      setError(friendlyError(e, 'Couldn’t remove that exercise.'));
    }
  };

  const addExercise = async (name: string) => {
    if (!isActiveWorkout(today) || !name) return;
    try {
      const res = await api.modifyWorkout(today.workout_id, {
        add_exercises: [name],
      });
      if (!res.ok) {
        setError(`Could not add ${name}`);
        return;
      }
      const skipped = res.skipped_exercises?.[0];
      if (skipped) {
        const alts = skipped.alternatives?.length ? ` Try ${skipped.alternatives.join(' or ')}.` : '';
        setError(`${skipped.name} wasn’t added: ${skipped.reason}.${alts}`);
        return;
      }
      setAddSelection('');
      setAddPickerOpen(false);
      await fetchAll();
    } catch (e) {
      setError(friendlyError(e, 'Couldn’t add that exercise.'));
    }
  };

  const handleAddExercise = () => addExercise(addSelection);

  const handleExerciseCreated = async (ex: ExerciseCatalogEntry) => {
    setCreatingExercise(false);
    loadCatalog();
    await addExercise(ex.name);
  };

  const handleDeleteOwnExercise = async (name: string) => {
    if (!confirm(`Delete ${name} from your exercises? Sets you already logged are kept.`)) return;
    try {
      const res = await api.deleteExercise(name);
      if (!res.ok) {
        setError(`Could not delete ${name}`);
        return;
      }
      setAddSelection('');
      loadCatalog();
    } catch (e) {
      setError(friendlyError(e, 'Couldn’t delete that exercise.'));
    }
  };

  const updateInput = (id: number, field: SetField, value: string) => {
    setInputs((prev) => ({
      ...prev,
      [id]: { ...(prev[id] || EMPTY_INPUT), [field]: value },
    }));
  };

  const ownExercises = catalog.filter((ex) => ex.is_custom);
  const builtInExercises = catalog.filter((ex) => !ex.is_custom);
  const selectedIsOwn = ownExercises.some((ex) => ex.name === addSelection);

  return (
    // Extra bottom room while the rest bar is up, so it never hides the last set.
    <div className={`max-w-3xl mx-auto space-y-6 ${rest ? 'pb-32 md:pb-24' : ''}`}>
      {/* Header */}
      <div className="flex items-center justify-between">
        <h1 className="text-2xl font-bold text-content-primary flex items-center gap-3">
          <Dumbbell size={24} className="text-success" />
          Workouts
        </h1>
        {isActiveWorkout(today) && (
          <span className="text-sm text-content-muted">
            {today.completed_sets}/{today.total_sets} sets
          </span>
        )}
      </div>

      {error && (
        <Card padding="none" className="p-3 text-sm text-danger/80 border-danger/30">
          {error}
        </Card>
      )}

      {/* Empty state */}
      {!loading && !isActiveWorkout(today) && (
        <Card padding="none" className="p-8 text-center space-y-4">
          <p className="text-content-muted">No workout today yet.</p>
          {program && (
            <p className="text-sm text-content-secondary">
              Next in your program: <span className="text-content-primary">{program.next_day_label}</span>{' '}
              ({program.split.join(' / ')})
              {program.deload?.is_deload && ' · deload week, lighter on purpose'}
            </p>
          )}
          {locations.length > 0 && (
            <label className="flex items-center justify-center gap-2 text-sm text-content-secondary">
              Where are you training?
              <select
                value={locationId}
                onChange={(e) => setLocationId(e.target.value)}
                className="input w-auto text-sm"
              >
                <option value="">Not sure (full gym)</option>
                {locations.map((loc) => (
                  <option key={loc.id} value={loc.id}>
                    {loc.name}
                  </option>
                ))}
              </select>
            </label>
          )}
          <Button
            variant="primary"
            onClick={handleGenerate}
            disabled={generating}
          >
            <Sparkles size={16} />
            {generating ? 'Asking Jess…' : 'Ask Jess for a workout'}
          </Button>
        </Card>
      )}

      {/* Today's plan */}
      {isActiveWorkout(today) && (
        <Card className="space-y-4">
          <div className="flex items-start justify-between gap-3">
            <div>
              <div className="text-xs uppercase tracking-wider text-content-muted">
                {today.workout_type.replace(/_/g, ' ')}
                {today.location && <span className="normal-case tracking-normal"> · at {today.location}</span>}
                {today.is_deload && <span className="normal-case tracking-normal"> · deload week</span>}
              </div>
              {today.reasoning && (
                <p className="text-sm text-content-secondary mt-1">{today.reasoning}</p>
              )}
            </div>
            <div className="flex items-center gap-3">
              {!today.ended_at && (
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={handleEndWorkout}
                  className="whitespace-nowrap"
                >
                  End session
                </Button>
              )}
              <button
                type="button"
                onClick={() =>
                  handleDeleteWorkout(today.workout_id, "today's workout")
                }
                className="p-1.5 text-content-muted hover:text-danger"
                aria-label="Delete today's workout"
                title="Delete today's workout"
              >
                <Trash2 size={14} />
              </button>
            </div>
          </div>

          {today.exercises.map((ex) => (
            <div
              key={ex.name}
              className="border border-line-subtle rounded-lg p-4 space-y-3"
            >
              <div className="flex items-center justify-between gap-2">
                <div className="min-w-0">
                  <h3 className="font-semibold text-content-primary">
                    <button
                      type="button"
                      onClick={() => setHowTo(ex.name)}
                      className="inline-flex items-center gap-1.5 text-left py-1 -my-1 rounded underline decoration-dotted decoration-content-muted underline-offset-4 hover:text-info focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand/50"
                      title="How to do this exercise"
                    >
                      {ex.name}
                      <Info size={14} className="text-content-muted shrink-0" aria-hidden />
                      <span className="sr-only">: how to</span>
                    </button>
                  </h3>
                  {ex.note && <p className="text-xs text-content-muted mt-0.5">{ex.note}</p>}
                  {!today.ended_at && (
                    <ExerciseSummary ex={ex} />
                  )}
                </div>
                <div className="flex items-center gap-2">
                  <span className="text-[10px] text-content-muted uppercase tracking-wide">
                    {ex.muscle_groups.slice(0, 3).join(' · ')}
                  </span>
                  {!today.ended_at && (
                    <button
                      type="button"
                      onClick={() =>
                        handleRemoveExercise(today.workout_id, ex.name)
                      }
                      className="p-2 text-content-muted/60 hover:text-danger"
                      aria-label={`Remove ${ex.name}`}
                      title="Remove exercise (completed sets are kept)"
                    >
                      <X size={14} />
                    </button>
                  )}
                </div>
              </div>
              <div className="space-y-1.5">
                {ex.sets.map((s) => {
                  const vals = inputs[s.id] || EMPTY_INPUT;
                  const timed = ex.measure === 'seconds';
                  const bodyweight = ex.equipment === 'bodyweight';
                  return (
                    <div
                      key={s.id}
                      className={`flex flex-wrap items-center gap-x-2 gap-y-1.5 text-sm ${
                        s.completed ? 'opacity-60' : ''
                      }`}
                    >
                      <span className="w-6 text-xs text-content-muted">
                        {s.set_number}
                      </span>
                      {bodyweight ? (
                        // No weight box ("do I put in my body weight?" — no);
                        // the header says "Bodyweight". Added load logged by chat shows here.
                        s.weight_lbs ? (
                          <span className="text-xs text-content-muted">+{s.weight_lbs} lb</span>
                        ) : null
                      ) : (
                        <input
                          type="number"
                          inputMode="decimal"
                          placeholder={`${timed ? '+' : ''}${ex.weight_unit === 'kg' ? 'kg' : 'lb'}`}
                          aria-label={`Set ${s.set_number} weight in ${ex.weight_unit === 'kg' ? 'kg' : 'lb'}`}
                          value={vals.weight}
                          onChange={(e) =>
                            updateInput(s.id, 'weight', e.target.value)
                          }
                          className="input w-20 text-sm"
                          disabled={s.completed}
                        />
                      )}
                      {timed ? (
                        <>
                          {!s.completed && (
                            <HoldTimerButton
                              setNumber={s.set_number}
                              startedAt={hold?.setId === s.id ? hold.startedAt : null}
                              target={s.target_seconds}
                              disabled={!!today.ended_at}
                              onStart={() => startHold(s)}
                              onStop={(sec) => stopHold(s, sec)}
                            />
                          )}
                          <input
                            type="number"
                            inputMode="numeric"
                            placeholder="sec"
                            aria-label={`Set ${s.set_number} seconds`}
                            value={vals.seconds}
                            onChange={(e) =>
                              updateInput(s.id, 'seconds', e.target.value)
                            }
                            className="input w-16 text-sm"
                            disabled={s.completed}
                          />
                          <span className="text-content-muted text-xs">s</span>
                        </>
                      ) : (
                        <>
                          <span className="text-content-muted">×</span>
                          <input
                            type="number"
                            inputMode="numeric"
                            placeholder="reps"
                            aria-label={`Set ${s.set_number} reps`}
                            value={vals.reps}
                            onChange={(e) =>
                              updateInput(s.id, 'reps', e.target.value)
                            }
                            className="input w-16 text-sm"
                            disabled={s.completed}
                          />
                          {s.target_reps && !s.completed && (
                            <span className="text-[10px] text-content-muted">
                              target {s.target_reps}
                              {s.target_weight_lbs
                                ? ex.weight_unit === 'kg'
                                  ? ` @ ${lbToKg(s.target_weight_lbs)} kg`
                                  : ` @ ${s.target_weight_lbs}`
                                : ''}
                            </span>
                          )}
                        </>
                      )}
                      <div className="ml-auto flex items-center gap-1">
                        {!s.completed ? (
                          <button
                            onClick={() => handleLogSet(s, ex)}
                            className="p-1.5 rounded bg-success/20 text-success border border-success/30 hover:bg-success/30"
                            aria-label="log set"
                          >
                            <Check size={14} />
                          </button>
                        ) : (
                          <span className="text-success/60 p-1.5">
                            <Check size={14} />
                          </span>
                        )}
                        <button
                          onClick={() => handleDeleteSet(s.id)}
                          className="p-1.5 text-content-muted/60 hover:text-danger focus:text-danger"
                          aria-label="delete set"
                        >
                          <Trash2 size={12} />
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          ))}

          {!today.ended_at && (
            <div className="pt-1">
              {creatingExercise ? (
                <CustomExerciseForm
                  onCreated={handleExerciseCreated}
                  onCancel={() => setCreatingExercise(false)}
                  builtInGear={builtInGear}
                  ownGear={ownGearNames(locations)}
                />
              ) : !addPickerOpen ? (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => setAddPickerOpen(true)}
                  disabled={catalog.length === 0}
                  className="w-full border border-dashed border-line-subtle"
                >
                  <Plus size={12} />
                  {catalog.length === 0 ? 'Exercise catalog unavailable' : 'Add exercise'}
                </Button>
              ) : (
                <div className="flex items-center gap-2">
                  <select
                    value={addSelection}
                    onChange={(e) => {
                      if (e.target.value === NEW_EXERCISE) {
                        setAddSelection('');
                        setCreatingExercise(true);
                      } else {
                        setAddSelection(e.target.value);
                      }
                    }}
                    className="input flex-1 min-w-0 text-sm"
                    aria-label="Exercise to add"
                  >
                    <option value="">Pick an exercise…</option>
                    <option value={NEW_EXERCISE}>+ Create your own…</option>
                    {ownExercises.length > 0 && (
                      <optgroup label="Your exercises">
                        {ownExercises.map((ex) => (
                          <option key={ex.name} value={ex.name}>
                            {ex.name} ({ex.primary_muscle})
                          </option>
                        ))}
                      </optgroup>
                    )}
                    <optgroup label="All exercises">
                      {builtInExercises.map((ex) => (
                        <option key={ex.name} value={ex.name}>
                          {ex.name} ({ex.primary_muscle})
                        </option>
                      ))}
                    </optgroup>
                  </select>
                  {selectedIsOwn && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      icon
                      onClick={() => handleDeleteOwnExercise(addSelection)}
                      aria-label={`Delete ${addSelection} from your exercises`}
                      title="Delete from your exercises"
                    >
                      <Trash2 size={14} />
                    </Button>
                  )}
                  <Button
                    type="button"
                    variant="primary"
                    size="sm"
                    onClick={handleAddExercise}
                    disabled={!addSelection}
                  >
                    Add
                  </Button>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    onClick={() => {
                      setAddPickerOpen(false);
                      setAddSelection('');
                    }}
                  >
                    Cancel
                  </Button>
                </div>
              )}
            </div>
          )}

          <Button
            variant="ghost"
            size="sm"
            onClick={handleGenerate}
            disabled={generating}
            className="w-full"
          >
            <Sparkles size={12} />
            Regenerate today&apos;s workout
          </Button>
        </Card>
      )}

      {/* History */}
      {history.length > 0 && (
        <div className="space-y-2">
          <div className="flex items-center gap-2 text-xs uppercase tracking-wider text-content-muted">
            <History size={12} />
            Recent sessions
          </div>
          {history.map((h) => (
            <Card key={h.id} padding="none" className="p-3 text-sm">
              <div className="flex items-center justify-between gap-2">
                <span className="text-content-primary">
                  {new Date(h.started_at).toLocaleDateString()} ·{' '}
                  <span className="text-content-muted">
                    {h.workout_type.replace(/_/g, ' ')}
                  </span>
                </span>
                <div className="flex items-center gap-2">
                  <span className="text-xs text-content-muted">
                    {h.completed_set_count}/{h.set_count} sets ·{' '}
                    {h.total_volume_lbs.toLocaleString()} lb volume
                  </span>
                  <button
                    type="button"
                    onClick={() =>
                      handleDeleteWorkout(
                        h.id,
                        `${new Date(h.started_at).toLocaleDateString()} ${h.workout_type.replace(/_/g, ' ')}`,
                      )
                    }
                    className="p-2 text-content-muted/60 hover:text-danger"
                    aria-label={`Delete ${new Date(h.started_at).toLocaleDateString()} workout`}
                    title="Delete this workout"
                  >
                    <Trash2 size={12} />
                  </button>
                </div>
              </div>
              <div className="text-[11px] text-content-muted mt-1">
                {h.exercises.slice(0, 5).join(', ')}
                {h.exercises.length > 5 ? '…' : ''}
              </div>
            </Card>
          ))}
        </div>
      )}

      {loading && (
        <div className="space-y-2">
          {[...Array(3)].map((_, i) => (
            <Skeleton key={i} className="h-24" />
          ))}
        </div>
      )}

      <ExerciseInfoModal name={howTo} onClose={() => setHowTo(null)} />
      {rest && <RestTimer rest={rest} onChange={updateRest} />}
    </div>
  );
}
