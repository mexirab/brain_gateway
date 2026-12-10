'use client';

import { useEffect, useRef, useState } from 'react';
import { Timer } from 'lucide-react';
import { Button, Card } from '@/components/ui';
import { adjustRest, chime, formatClock, type RestState } from '@/lib/workout-timer';

/** A rest whose end was seen on screen hides this long after "Rest's up". */
export const DONE_VISIBLE_MS = 20_000;
/** Ended over this long ago when first seen (the phone was locked): no chime. */
const LATE_MS = 5_000;
/** An unseen end keeps counting overtime until OK, but not forever. */
export const OVERTIME_MAX_MS = 10 * 60_000;

/**
 * Rest countdown between sets: a bar above the mobile nav (bottom-right on
 * desktop). When the rest is over it chimes once and counts the overtime
 * ("+0:12"). If the end happened on screen it hides itself after 20 s; if it
 * happened while the phone was locked it stays until OK, so a phone that
 * slept through the end still shows that the rest is over and by how much.
 */
export function RestTimer({
  rest,
  onChange,
}: {
  rest: RestState;
  onChange: (rest: RestState | null) => void;
}) {
  const [now, setNow] = useState(() => Date.now());
  // endsAt of the rest whose end we've handled, and whether it was seen live.
  const seen = useRef<{ endsAt: number; live: boolean } | null>(null);

  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), 250);
    return () => window.clearInterval(id);
  }, []);

  const remaining = Math.ceil((rest.endsAt - now) / 1000);
  const done = remaining <= 0;
  const overMs = Math.max(0, now - rest.endsAt);

  useEffect(() => {
    if (!done) return;
    if (seen.current?.endsAt !== rest.endsAt) {
      const live = Date.now() - rest.endsAt < LATE_MS;
      seen.current = { endsAt: rest.endsAt, live };
      if (live) chime();
    }
    const limit = seen.current.live ? DONE_VISIBLE_MS : OVERTIME_MAX_MS;
    if (now - rest.endsAt > limit) onChange(null);
  }, [done, now, rest.endsAt, onChange]);

  const progress = done ? 1 : Math.min(1, Math.max(0, 1 - (rest.endsAt - now) / (rest.total * 1000)));

  return (
    <div className="fixed z-40 left-3 right-3 bottom-[calc(4.5rem+env(safe-area-inset-bottom,0px))] md:left-auto md:right-6 md:bottom-6 md:w-96">
      <Card
        padding="none"
        className={`p-3 shadow-xl ${done ? 'border-success/50' : 'border-line-subtle'}`}
        role="timer"
        aria-label="Rest timer"
      >
        <div className="flex items-center gap-2">
          <Timer size={20} className={`hidden md:block ${done ? 'text-success' : 'text-content-muted'}`} aria-hidden />
          <div className="flex-1 min-w-0">
            <div className={`text-xs ${done ? 'text-success font-medium' : 'text-content-muted'}`}>
              {done ? 'Rest’s up — go!' : 'Rest'}
            </div>
            <div className="text-2xl font-semibold tabular-nums text-content-primary leading-tight">
              {done ? `+${formatClock(overMs / 1000)}` : formatClock(remaining)}
            </div>
          </div>
          {!done && (
            <>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="min-h-[44px] min-w-[44px]"
                onClick={() => onChange(adjustRest(rest, -15))}
                aria-label="15 seconds less rest"
              >
                −15s
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="min-h-[44px] min-w-[44px]"
                onClick={() => onChange(adjustRest(rest, 15))}
                aria-label="15 seconds more rest"
              >
                +15s
              </Button>
            </>
          )}
          <Button
            type="button"
            variant={done ? 'primary' : 'ghost'}
            size="sm"
            className="min-h-[44px] min-w-[44px] ml-2"
            onClick={() => onChange(null)}
          >
            {done ? 'OK' : 'Skip'}
          </Button>
        </div>
        {rest.next && <div className="text-xs text-content-secondary mt-1 line-clamp-2">Next: {rest.next}</div>}
        <div className="h-1 mt-2 rounded-full bg-line-subtle overflow-hidden" aria-hidden>
          <div
            className="h-full bg-success transition-[width] duration-200 ease-linear"
            style={{ width: `${progress * 100}%` }}
          />
        </div>
        {/* Screen readers hear the end only, not every tick. */}
        <span className="sr-only" aria-live="polite">
          {done ? `Rest’s up.${rest.next ? ` Next: ${rest.next}` : ''}` : ''}
        </span>
      </Card>
    </div>
  );
}
