'use client';

import { useEffect, useRef, useState } from 'react';
import { Check, Play, Square } from 'lucide-react';
import { chime, formatClock, primeChime } from '@/lib/workout-timer';

/**
 * Stopwatch for a timed set (plank, wall sit, jumping jacks). Counts up so a
 * longer hold still counts; chimes once at the target and swaps its stop icon
 * for a check mark (the chime can be muted: iPhone Silent mode). Stop hands
 * back the seconds held, which the page puts in the set's seconds box.
 */
export function HoldTimerButton({
  setNumber,
  startedAt,
  target,
  disabled,
  onStart,
  onStop,
}: {
  setNumber: number;
  /** Epoch ms when this set's timer started; null when it isn't running. */
  startedAt: number | null;
  target: number | null;
  disabled?: boolean;
  onStart: () => void;
  onStop: (seconds: number) => void;
}) {
  const running = startedAt !== null;
  const [now, setNow] = useState(() => Date.now());
  const chimed = useRef(false);

  useEffect(() => {
    if (!running) return;
    chimed.current = false;
    setNow(Date.now());
    const id = window.setInterval(() => setNow(Date.now()), 250);
    return () => window.clearInterval(id);
  }, [running, startedAt]);

  const elapsed = running ? Math.max(0, Math.floor((now - startedAt) / 1000)) : 0;
  const reached = running && target !== null && elapsed >= target;

  useEffect(() => {
    if (reached && !chimed.current) {
      chimed.current = true;
      chime();
    }
  }, [reached]);

  return (
    <button
      type="button"
      disabled={disabled}
      onClick={() => {
        if (running) {
          onStop(Math.max(1, Math.floor((Date.now() - startedAt) / 1000)));
        } else {
          primeChime();
          onStart();
        }
      }}
      className={`inline-flex items-center justify-center gap-1 min-w-[4.5rem] h-9 px-2 rounded-md border text-sm tabular-nums transition-colors disabled:opacity-50 ${
        running
          ? reached
            ? 'bg-success/20 text-success border-success/40'
            : 'bg-info/15 text-info border-info/40'
          : 'text-content-secondary border-line-subtle hover:text-content-primary'
      }`}
      aria-label={
        running ? `Stop set ${setNumber} timer${reached ? ', target reached' : ''}` : `Start set ${setNumber} timer`
      }
      title={running ? (reached ? 'Target reached: stop when you are done' : 'Stop and fill in the time') : 'Start the timer'}
    >
      {running ? (
        reached ? (
          <Check size={14} aria-hidden />
        ) : (
          <Square size={12} aria-hidden />
        )
      ) : (
        <Play size={12} aria-hidden />
      )}
      {running ? formatClock(elapsed) : 'Start'}
    </button>
  );
}
