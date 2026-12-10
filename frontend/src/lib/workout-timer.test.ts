import { afterEach, describe, expect, it, vi } from 'vitest';
import type { WorkoutExerciseGroup, WorkoutSet } from '@/lib/types';
import {
  adjustRest,
  describeSet,
  formatClock,
  formatRest,
  keepScreenAwake,
  loadRest,
  nextPendingSet,
  saveRest,
  STALE_AFTER_MS,
  startRest,
  suspendChime,
} from './workout-timer';

function set(id: number, n: number, extra: Partial<WorkoutSet> = {}): WorkoutSet {
  return {
    id,
    workout_id: 1,
    exercise_name: 'x',
    muscle_groups: [],
    set_number: n,
    target_reps: 8,
    target_weight_lbs: null,
    weight_lbs: null,
    reps: null,
    rpe: null,
    completed: false,
    completed_at: null,
    notes: null,
    target_seconds: null,
    seconds: null,
    rest_seconds: 60,
    ...extra,
  };
}

function exercise(name: string, sets: WorkoutSet[], extra: Partial<WorkoutExerciseGroup> = {}): WorkoutExerciseGroup {
  return {
    name,
    muscle_groups: [],
    note: null,
    equipment: 'bodyweight',
    measure: 'reps',
    rest_seconds: 60,
    is_custom: false,
    sets,
    ...extra,
  };
}

describe('formatClock / formatRest', () => {
  it('formats m:ss', () => {
    expect(formatClock(0)).toBe('0:00');
    expect(formatClock(45)).toBe('0:45');
    expect(formatClock(90)).toBe('1:30');
    expect(formatClock(-3)).toBe('0:00');
  });

  it('formats rest lengths the way a person says them', () => {
    expect(formatRest(45)).toBe('45 s');
    expect(formatRest(60)).toBe('1 min');
    expect(formatRest(90)).toBe('1:30 min');
    expect(formatRest(120)).toBe('2 min');
  });
});

describe('rest state', () => {
  afterEach(() => localStorage.clear());

  it('round-trips through localStorage', () => {
    const rest = startRest(90, 'Plank · set 2 · 30 s', 1_000_000);
    saveRest(rest);
    expect(loadRest(1_000_000)).toEqual(rest);
    saveRest(null);
    expect(loadRest(1_000_000)).toBeNull();
  });

  it('brings back a rest that ended while the phone was locked, but not an old one', () => {
    saveRest(startRest(30, null, 0));
    // iOS often reloads the tab on wake: a rest that ended 2 min ago still shows its overtime.
    expect(loadRest(30_000 + 120_000)?.endsAt).toBe(30_000);
    expect(loadRest(30_000 + STALE_AFTER_MS + 1_000)).toBeNull();
    expect(localStorage.length).toBe(0);
  });

  it('ignores junk in storage', () => {
    localStorage.setItem('jess.workouts.rest', '{"endsAt":"soon","total":30}');
    expect(loadRest()).toBeNull();
    localStorage.setItem('jess.workouts.rest', 'not json');
    expect(loadRest()).toBeNull();
  });

  it('adjusts by 15 s but never into the past', () => {
    const rest = startRest(30, null, 0);
    expect(adjustRest(rest, 15, 0).endsAt).toBe(45_000);
    expect(adjustRest(rest, -15, 0).endsAt).toBe(15_000);
    expect(adjustRest(rest, -60, 10_000).endsAt).toBe(10_000);
  });
});

describe('nextPendingSet', () => {
  const plank = exercise('Plank', [set(1, 1, { completed: true }), set(2, 2), set(3, 3)], { measure: 'seconds' });
  const pushUp = exercise('Push-Up', [set(4, 1), set(5, 2)]);

  it('is the next set of the same exercise', () => {
    expect(nextPendingSet([plank, pushUp], 2)?.set.id).toBe(3);
  });

  it('moves on to the next exercise after its last set', () => {
    expect(nextPendingSet([plank, pushUp], 3)?.set.id).toBe(4);
  });

  it('wraps to a set that was skipped earlier', () => {
    const done = exercise('Push-Up', [set(4, 1, { completed: true }), set(5, 2)]);
    expect(nextPendingSet([plank, done], 5)?.set.id).toBe(2);
  });

  it('is null when nothing else is left', () => {
    const only = exercise('Plank', [set(1, 1, { completed: true }), set(2, 2)]);
    expect(nextPendingSet([only], 2)).toBeNull();
  });
});

describe('describeSet', () => {
  it('says seconds for a timed set, reps and weight otherwise', () => {
    const plank = exercise('Plank', [], { measure: 'seconds' });
    expect(describeSet({ exercise: plank, set: set(1, 2, { target_reps: null, target_seconds: 35 }) })).toBe(
      'Plank · set 2 · 35 s',
    );
    const bench = exercise('Bench Press', [], { equipment: 'barbell' });
    expect(describeSet({ exercise: bench, set: set(2, 1, { target_reps: 5, target_weight_lbs: 135 }) })).toBe(
      'Bench Press · set 1 · 5 × 135 lb',
    );
    const pushUp = exercise('Push-Up', []);
    expect(describeSet({ exercise: pushUp, set: set(3, 3, { target_reps: 10 }) })).toBe('Push-Up · set 3 · 10 reps');
  });
});

describe('keepScreenAwake', () => {
  function fakeWakeLock() {
    const release = vi.fn(() => Promise.resolve());
    const request = vi.fn(() => Promise.resolve({ release }));
    Object.defineProperty(navigator, 'wakeLock', { value: { request }, configurable: true });
    return { request, release };
  }

  afterEach(() => {
    keepScreenAwake(false);
    delete (navigator as unknown as { wakeLock?: unknown }).wakeLock;
  });

  it('takes one lock while wanted and releases it when done', async () => {
    const { request, release } = fakeWakeLock();
    keepScreenAwake(true);
    keepScreenAwake(true); // a second ask while one is pending/held doesn't stack
    await Promise.resolve();
    await Promise.resolve();
    expect(request).toHaveBeenCalledTimes(1);
    keepScreenAwake(false);
    expect(release).toHaveBeenCalledTimes(1);
  });

  it('releases a lock that arrives after it stopped being wanted', async () => {
    const { request, release } = fakeWakeLock();
    keepScreenAwake(true);
    keepScreenAwake(false);
    await Promise.resolve();
    await Promise.resolve();
    expect(request).toHaveBeenCalledTimes(1);
    expect(release).toHaveBeenCalledTimes(1);
  });

  it('is a no-op where the browser has no wake lock', () => {
    expect(() => keepScreenAwake(true)).not.toThrow();
  });
});

describe('suspendChime', () => {
  it('is safe before any chime was primed', () => {
    expect(() => suspendChime()).not.toThrow();
  });
});
