'use client';

import { useState } from 'react';
import { Button } from '@/components/ui';
import { api } from '@/lib/api';
import { friendlyError } from '@/lib/errors';
import type { ExerciseCatalogEntry } from '@/lib/types';

type Kind = 'weights' | 'bodyweight' | 'timed';

const KINDS: Array<{ value: Kind; label: string }> = [
  { value: 'weights', label: 'Weights (lb × reps)' },
  { value: 'bodyweight', label: 'Bodyweight (reps)' },
  { value: 'timed', label: 'Timed (seconds)' },
];

const EQUIPMENT: Array<{ value: string; label: string }> = [
  { value: 'machine', label: 'Machine' },
  { value: 'cable', label: 'Cable' },
  { value: 'dumbbell', label: 'Dumbbells' },
  { value: 'barbell', label: 'Barbell' },
  { value: 'kettlebell', label: 'Kettlebell' },
];

// Same vocabulary as the backend's exercises_seed.MUSCLES.
const MUSCLES = [
  'chest',
  'back',
  'shoulders',
  'biceps',
  'triceps',
  'quads',
  'hamstrings',
  'glutes',
  'calves',
  'core',
  'traps',
  'forearms',
  'cardio',
];

const MAX_NAME = 60;

/**
 * "Create your own exercise": a machine or variation the built-in list lacks.
 * Saved for good (it shows in the Add exercise list from then on and its sets
 * progress like any other); Jess's planner never picks it by itself.
 *
 * "Also needs" ties it to one more piece of gear — built-in (a step, a bench)
 * or the user's own equipment from Settings → Workouts — so only places with
 * that gear offer it.
 */
export function CustomExerciseForm({
  onCreated,
  onCancel,
  builtInGear = [],
  ownGear = [],
}: {
  onCreated: (exercise: ExerciseCatalogEntry) => void;
  onCancel: () => void;
  /** Built-in equipment that can be "also needs": token + label. */
  builtInGear?: Array<{ value: string; label: string }>;
  /** The user's own equipment names across locations. */
  ownGear?: string[];
}) {
  const [name, setName] = useState('');
  const [kind, setKind] = useState<Kind>('weights');
  const [equipment, setEquipment] = useState('machine');
  const [muscle, setMuscle] = useState('');
  const [needs, setNeeds] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim() || !muscle) return;
    setSaving(true);
    setError(null);
    try {
      const res = await api.createExercise({
        name: name.trim(),
        primary_muscle: muscle,
        equipment: kind === 'weights' ? equipment : 'bodyweight',
        measure: kind === 'timed' ? 'seconds' : 'reps',
        ...(needs ? { needs } : {}),
      });
      if (!res.ok || !res.exercise) {
        setError(res.error && !res.error.startsWith('http_') ? res.error : 'Couldn’t save that exercise.');
        return;
      }
      onCreated(res.exercise);
    } catch (err) {
      setError(friendlyError(err, 'Couldn’t save that exercise.'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <form onSubmit={submit} className="space-y-3 border border-line-subtle rounded-lg p-3">
      <div className="text-sm font-medium text-content-primary">Create your own exercise</div>
      <label className="block text-xs text-content-secondary">
        Name
        <input
          type="text"
          value={name}
          onChange={(e) => setName(e.target.value)}
          maxLength={MAX_NAME}
          placeholder="e.g. Hack Squat Machine, One-Arm Push-Up"
          className="input w-full text-sm mt-1"
          autoFocus
          required
        />
      </label>
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <label className="block text-xs text-content-secondary">
          How you log it
          <select
            value={kind}
            onChange={(e) => setKind(e.target.value as Kind)}
            className="input w-full text-sm mt-1"
          >
            {KINDS.map((k) => (
              <option key={k.value} value={k.value}>
                {k.label}
              </option>
            ))}
          </select>
        </label>
        {kind === 'weights' && (
          <label className="block text-xs text-content-secondary">
            Equipment
            <select
              value={equipment}
              onChange={(e) => setEquipment(e.target.value)}
              className="input w-full text-sm mt-1"
            >
              {EQUIPMENT.map((eq) => (
                <option key={eq.value} value={eq.value}>
                  {eq.label}
                </option>
              ))}
            </select>
          </label>
        )}
        <label className="block text-xs text-content-secondary">
          Main muscle
          <select
            value={muscle}
            onChange={(e) => setMuscle(e.target.value)}
            className="input w-full text-sm mt-1"
            required
          >
            <option value="">Pick one…</option>
            {MUSCLES.map((m) => (
              <option key={m} value={m}>
                {m[0].toUpperCase() + m.slice(1)}
              </option>
            ))}
          </select>
        </label>
        {(builtInGear.length > 0 || ownGear.length > 0) && (
          <label className="block text-xs text-content-secondary">
            Also needs
            <select value={needs} onChange={(e) => setNeeds(e.target.value)} className="input w-full text-sm mt-1">
              <option value="">Nothing else</option>
              {ownGear.length > 0 && (
                <optgroup label="Your own equipment">
                  {ownGear.map((g) => (
                    <option key={`own:${g}`} value={g}>
                      {g}
                    </option>
                  ))}
                </optgroup>
              )}
              {builtInGear.length > 0 && (
                <optgroup label="Built-in equipment">
                  {builtInGear.map((g) => (
                    <option key={g.value} value={g.value}>
                      {g.label}
                    </option>
                  ))}
                </optgroup>
              )}
            </select>
            {needs && <span className="block mt-1 text-content-muted">Only offered at places that have it.</span>}
          </label>
        )}
      </div>
      {error && (
        <p className="text-xs text-danger/80" role="alert">
          {error}
        </p>
      )}
      <div className="flex items-center gap-2">
        <Button type="submit" variant="primary" size="sm" disabled={saving || !name.trim() || !muscle}>
          {saving ? 'Saving…' : 'Save and add'}
        </Button>
        <Button type="button" variant="ghost" size="sm" onClick={onCancel}>
          Cancel
        </Button>
      </div>
    </form>
  );
}
