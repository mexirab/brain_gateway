/**
 * Workout timers: the rest countdown between sets and the hold stopwatch for
 * timed sets (plank, jumping jacks). Pure helpers plus a short chime.
 *
 * Timers run off wall-clock timestamps (Date.now()), never a tick counter, so
 * they stay right when the phone screen sleeps or the tab is in the
 * background. The rest timer is kept in localStorage so a reload doesn't lose it.
 */
import { lbToKg } from './workout-gear';
import type { WorkoutExerciseGroup, WorkoutSet } from '@/lib/types';

/** Used when a set has no planned rest (an unplanned or pre-rest-timer set). */
export const DEFAULT_REST_SECONDS = 60;

/** 0:45, 1:30, 12:05 */
export function formatClock(totalSeconds: number): string {
  const s = Math.max(0, Math.round(totalSeconds));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

/** 45 s, 1 min, 1:30 min */
export function formatRest(seconds: number): string {
  if (seconds < 60) return `${seconds} s`;
  if (seconds % 60 === 0) return `${seconds / 60} min`;
  return `${formatClock(seconds)} min`;
}

// ---------- Rest between sets ----------

export interface RestState {
  /** Epoch ms when the rest is over. */
  endsAt: number;
  /** Planned length in seconds (for the progress bar). */
  total: number;
  /** "Push-Up · set 2 · 8 reps", or null when it's the last set. */
  next: string | null;
}

const REST_KEY = 'jess.workouts.rest';
/** A rest that ended longer ago than this isn't brought back after a reload.
 *  Long on purpose: iOS often reloads the tab when the phone wakes, and the
 *  "rest's up, +1:20" overtime is the cue that the rest ended while it was locked. */
export const STALE_AFTER_MS = 10 * 60_000;

export function saveRest(rest: RestState | null): void {
  try {
    if (rest) localStorage.setItem(REST_KEY, JSON.stringify(rest));
    else localStorage.removeItem(REST_KEY);
  } catch {
    /* private mode / storage full: the timer just won't survive a reload */
  }
}

export function loadRest(now = Date.now()): RestState | null {
  try {
    const raw = localStorage.getItem(REST_KEY);
    if (!raw) return null;
    const v = JSON.parse(raw) as Partial<RestState>;
    if (
      typeof v.endsAt !== 'number' ||
      typeof v.total !== 'number' ||
      !Number.isFinite(v.endsAt) ||
      !Number.isFinite(v.total) ||
      v.total <= 0 ||
      v.total > 3600 ||
      now - v.endsAt > STALE_AFTER_MS
    ) {
      localStorage.removeItem(REST_KEY);
      return null;
    }
    return { endsAt: v.endsAt, total: v.total, next: typeof v.next === 'string' ? v.next : null };
  } catch {
    return null;
  }
}

export function startRest(seconds: number, next: string | null, now = Date.now()): RestState {
  return { endsAt: now + seconds * 1000, total: seconds, next };
}

/** Shift the end of a rest by deltaSeconds (−15 / +15), never into the past. */
export function adjustRest(rest: RestState, deltaSeconds: number, now = Date.now()): RestState {
  const endsAt = Math.max(now, rest.endsAt + deltaSeconds * 1000);
  return { ...rest, endsAt, total: Math.max(1, rest.total + deltaSeconds) };
}

// ---------- What's next ----------

export interface PendingSet {
  exercise: WorkoutExerciseGroup;
  set: WorkoutSet;
}

/** The next set still to do after `afterSetId`, in plan order (wrapping to
 *  any earlier set that was skipped). Null when everything else is done. */
export function nextPendingSet(exercises: WorkoutExerciseGroup[], afterSetId: number): PendingSet | null {
  const flat: PendingSet[] = exercises.flatMap((exercise) => exercise.sets.map((set) => ({ exercise, set })));
  const at = flat.findIndex((p) => p.set.id === afterSetId);
  const ordered = at < 0 ? flat : [...flat.slice(at + 1), ...flat.slice(0, at)];
  return ordered.find((p) => !p.set.completed && p.set.id !== afterSetId) ?? null;
}

/** "Bench Press · set 2 · 8 × 135 lb", "Plank · set 1 · 30 s" */
export function describeSet({ exercise, set }: PendingSet): string {
  const parts = [exercise.name, `set ${set.set_number}`];
  if (exercise.measure === 'seconds' && set.target_seconds) {
    parts.push(`${set.target_seconds} s`);
  } else if (set.target_reps) {
    parts.push(
      set.target_weight_lbs
        ? exercise.weight_unit === 'kg'
          ? `${set.target_reps} × ${lbToKg(set.target_weight_lbs)} kg`
          : `${set.target_reps} × ${set.target_weight_lbs} lb`
        : `${set.target_reps} reps`,
    );
  }
  return parts.join(' · ');
}

// ---------- Keep the screen on ----------

interface WakeLockSentinelLike {
  release: () => Promise<void>;
  addEventListener?: (type: 'release', cb: () => void) => void;
}

let wakeLock: WakeLockSentinelLike | null = null;
let wakeLockWanted = false;
let wakeLockPending = false;

/** Keep the screen from auto-locking while a rest or hold timer runs (a
 *  locked iPhone stops the page, so the end of a rest would go unseen).
 *  Safari 16.4+; a no-op where unsupported or refused. The browser drops the
 *  lock whenever the page is hidden, so call it again on visibilitychange. */
export function keepScreenAwake(on: boolean): void {
  wakeLockWanted = on;
  if (!on) {
    const lock = wakeLock;
    wakeLock = null;
    lock?.release().catch(() => {});
    return;
  }
  if (wakeLock || wakeLockPending || typeof document === 'undefined' || document.visibilityState !== 'visible') return;
  const wl = (navigator as unknown as { wakeLock?: { request: (t: 'screen') => Promise<WakeLockSentinelLike> } })
    .wakeLock;
  if (!wl) return;
  wakeLockPending = true;
  let request: Promise<WakeLockSentinelLike>;
  try {
    request = wl.request('screen');
  } catch {
    wakeLockPending = false;
    return;
  }
  request.then(
    (lock) => {
      wakeLockPending = false;
      if (!wakeLockWanted) {
        lock.release().catch(() => {});
        return;
      }
      wakeLock = lock;
      lock.addEventListener?.('release', () => {
        if (wakeLock === lock) wakeLock = null;
      });
    },
    () => {
      wakeLockPending = false;
    },
  );
}

// ---------- Chime ----------

let audioCtx: AudioContext | null = null;

/** Call from a tap handler: iOS only lets a page make sound after a gesture.
 *  Leaves `navigator.audioSession` alone (page-global; see audio-session.ts),
 *  so the chime mixes with the user's music instead of stopping it. */
export function primeChime(): void {
  try {
    const Ctor =
      window.AudioContext ??
      (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!Ctor) return;
    if (!audioCtx) audioCtx = new Ctor();
    clearTimeout(suspendTimer);
    suspendTimer = undefined;
    if (audioCtx.state === 'suspended') void audioCtx.resume();
  } catch {
    audioCtx = null;
  }
}

let suspendTimer: ReturnType<typeof setTimeout> | undefined;

/** Stop the chime's audio engine. It's only awake around a chime: a running
 *  AudioContext left over from this page must not sit beside the chat mic
 *  (iOS audio sessions are page-global). primeChime wakes it on the next tap. */
export function suspendChime(): void {
  clearTimeout(suspendTimer);
  suspendTimer = undefined;
  if (audioCtx && audioCtx.state === 'running') void audioCtx.suspend().catch(() => {});
}

/** Two short beeps plus a buzz where the phone supports it (not iOS).
 *  iPhone: the Ring/Silent switch mutes it (Web Audio plays in the ambient
 *  category, which mixes with music instead of pausing it), so the timers'
 *  on-screen state is the cue that always works. */
export function chime(): void {
  try {
    navigator.vibrate?.([200, 100, 200]);
  } catch {
    /* no vibration */
  }
  const ctx = audioCtx;
  if (!ctx || ctx.state !== 'running') return;
  try {
    const t0 = ctx.currentTime;
    for (const offset of [0, 0.28]) {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = 'sine';
      osc.frequency.value = 880;
      gain.gain.setValueAtTime(0.0001, t0 + offset);
      gain.gain.exponentialRampToValueAtTime(0.25, t0 + offset + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, t0 + offset + 0.2);
      osc.connect(gain).connect(ctx.destination);
      osc.start(t0 + offset);
      osc.stop(t0 + offset + 0.22);
    }
    clearTimeout(suspendTimer);
    suspendTimer = setTimeout(suspendChime, 1_000);
  } catch {
    /* audio unavailable: the visual cue still shows */
  }
}
