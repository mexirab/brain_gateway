'use client';

import { AlertTriangle, Brain } from 'lucide-react';
import { Card, ErrorState, Skeleton } from '@/components/ui';
import { useContextUsage } from '@/lib/hooks';
import type { ContextUsage } from '@/lib/types';

type Level = ContextUsage['level'];

const TEXT_COLOR: Record<Level, string> = {
  unknown: 'text-content-secondary',
  ok: 'text-success',
  warning: 'text-warning',
  critical: 'text-danger',
};
const BAR_COLOR: Record<Level, string> = {
  unknown: 'bg-surface-overlay',
  ok: 'bg-success',
  warning: 'bg-warning',
  critical: 'bg-danger',
};
const LABEL: Partial<Record<Level, string>> = { warning: 'Getting long', critical: 'Almost full' };

// "The last chat": the reading is the last turn on any channel, and it stays up
// after the user has already moved on to a new chat.
function adviceFor(level: Level, percent: number | null): string | null {
  if (percent != null && percent >= 100) return 'The last chat was too long for Jess to answer. Start a new one.';
  if (level === 'critical') return 'The last chat is almost full. Start a new one before you go on.';
  if (level === 'warning') return 'The last chat is getting long. Start a new one soon.';
  return null;
}

// An older warning stays readable but stops pulsing (the kiosk is on all night).
const PULSE_MS = 30 * 60_000;

const tokens = (n: number) => n.toLocaleString('en-US');

function measuredAt(iso: string): string {
  const then = new Date(iso);
  const time = then.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit' });
  if (then.toDateString() === new Date().toDateString()) return time;
  return `${then.toLocaleDateString('en-US', { month: 'short', day: 'numeric' })}, ${time}`;
}

/** How full Jess's context window was on the last chat turn, on any channel. */
export default function ContextCard() {
  const { data, error, isLoading, mutate } = useContextUsage();
  const level = data?.level ?? 'unknown';
  const percent = data?.percent ?? null;
  const advice = adviceFor(level, percent);
  const label = percent != null && percent >= 100 ? 'Too long' : LABEL[level];
  const recent = !!data?.measured_at && Date.now() - new Date(data.measured_at).getTime() < PULSE_MS;
  const fill = Math.min(100, percent ?? 0);

  return (
    <Card>
      <h2 className="text-lg font-semibold text-content-primary mb-3 flex items-center gap-2">
        <Brain size={18} className="text-accent-violet" aria-hidden />
        Chat Length
        {advice && (
          <AlertTriangle
            size={16}
            aria-hidden
            className={`${TEXT_COLOR[level]} ${recent && !error ? 'motion-safe:animate-pulse' : ''}`}
          />
        )}
      </h2>

      {isLoading && !error && <Skeleton className="h-20" />}
      {error && !data && (
        <ErrorState compact message="Couldn’t load the chat length" onRetry={() => mutate()} />
      )}

      {data && data.used_tokens == null && (
        <p className="text-sm text-content-muted">No reading yet. It appears after the next chat.</p>
      )}

      {data && data.used_tokens != null && (
        <div className="space-y-3">
          <div className="flex items-baseline justify-between gap-2">
            {percent != null && (
              <span className="flex items-baseline gap-2">
                <span className={`text-3xl font-bold tabular-nums ${TEXT_COLOR[level]}`}>{Math.round(percent)}%</span>
                <span className={`text-xs font-semibold uppercase ${TEXT_COLOR[level]}`}>{label ?? 'full'}</span>
              </span>
            )}
            <span className="text-xs text-content-muted tabular-nums">
              {data.window_tokens != null
                ? `${tokens(data.used_tokens)} of ${tokens(data.window_tokens)} tokens`
                : `${tokens(data.used_tokens)} tokens. How many fit is unknown.`}
            </span>
          </div>

          {percent != null && (
            <div
              className="relative w-full bg-surface-raised rounded-full h-2"
              role="meter"
              aria-label="Chat length used"
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={Math.round(fill)}
              aria-valuetext={`${Math.round(percent)} percent full`}
            >
              <div
                className={`h-2 rounded-full transition-all duration-1000 ${BAR_COLOR[level]}`}
                style={{ width: `${fill}%` }}
              />
              <span
                aria-hidden
                className="absolute -top-0.5 h-3 w-0.5 bg-warning"
                style={{ left: `${data.warn_percent}%` }}
              />
              <span
                aria-hidden
                className="absolute -top-0.5 h-3 w-0.5 bg-danger"
                style={{ left: `${data.critical_percent}%` }}
              />
            </div>
          )}

          {advice && <p className={`text-sm font-medium ${TEXT_COLOR[level]}`}>{advice}</p>}

          {error && <p className="text-xs text-warning">Couldn’t refresh. Showing the last reading.</p>}

          {data.measured_at && (
            <p className="text-xs text-content-muted">
              Last {data.is_voice ? 'voice' : 'typed'} turn, {measuredAt(data.measured_at)}
            </p>
          )}
        </div>
      )}
    </Card>
  );
}
