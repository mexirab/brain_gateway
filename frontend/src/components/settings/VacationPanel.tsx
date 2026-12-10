'use client';

import { useCallback, useEffect, useState } from 'react';
import { Loader2, Plane, RotateCw } from 'lucide-react';
import { settingsApi, type VacationMode } from '@/lib/settings-api';
import { friendlyError } from '@/lib/errors';

interface PanelProps {
  /** Tells the settings shell the new state, so the tab rail can show it. */
  onChange?: (enabled: boolean) => void;
}

function formatSince(since: string | null): string | null {
  if (!since) return null;
  const d = new Date(since);
  if (Number.isNaN(d.getTime())) return null;
  return d.toLocaleString(undefined, {
    weekday: 'short',
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  });
}

/** One switch that applies at once (no Save bar): there is nothing to draft,
 *  and someone turning it on from their phone mid-trip needs it to take
 *  effect immediately. Backend rules: orchestrator/vacation_mode.py. */
export default function VacationPanel({ onChange }: PanelProps = {}) {
  const [state, setState] = useState<VacationMode | null>(null);
  const [busy, setBusy] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoadError(null);
    try {
      const s = await settingsApi.getVacation();
      setState(s);
      onChange?.(s.enabled);
    } catch (e) {
      setLoadError(friendlyError(e, 'Couldn’t load vacation mode.'));
    }
  }, [onChange]);

  useEffect(() => {
    load();
  }, [load]);

  async function toggle() {
    // aria-disabled (not disabled) keeps keyboard focus on the switch while saving.
    if (!state || busy) return;
    const next = !state.enabled;
    setBusy(true);
    setError(null);
    setMsg(null);
    try {
      const saved = await settingsApi.setVacation(next);
      setState(saved);
      onChange?.(saved.enabled);
      setMsg(saved.enabled ? 'Vacation mode is on. Jess won’t speak in the house.' : 'Vacation mode is off. Jess can talk again.');
    } catch (e) {
      // The UI always sends a boolean, so a failure is a 401 (login expired)
      // or a 5xx: the plain fallback reads better than either raw detail.
      setError(friendlyError(e, 'Couldn’t change vacation mode. Nothing changed. Try again.'));
    } finally {
      setBusy(false);
    }
  }

  const btn =
    'inline-flex items-center gap-2 min-h-11 px-4 rounded-lg text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-500 focus-visible:ring-offset-2 focus-visible:ring-offset-surface-raised aria-disabled:opacity-50';
  const since = formatSince(state?.since ?? null);

  return (
    <div className="space-y-5">
      <div>
        <h2 className="text-lg font-semibold text-content-primary">Vacation Mode</h2>
        <p className="text-sm text-content-secondary mt-1">
          For when you’re away and someone else is in the house. Jess keeps working, but she never talks on the house
          speakers. Sleep mode ends each morning. This stays on until you turn it off.
        </p>
      </div>

      {/* Fixed height while loading so the lists below don't jump. */}
      <div className="min-h-11 space-y-2">
        {state === null && !loadError && (
          <Loader2 className="animate-spin text-content-muted" size={20} aria-label="Loading" />
        )}

        {state === null && loadError && (
          <div className="flex flex-wrap items-center gap-3">
            <p className="text-sm text-danger" role="alert">
              {loadError}
            </p>
            <button
              type="button"
              onClick={load}
              className={`${btn} bg-surface-overlay/40 text-content-secondary hover:text-content-primary`}
            >
              <RotateCw size={16} aria-hidden />
              Retry
            </button>
          </div>
        )}

        {state !== null && (
          <div className="flex flex-wrap items-center gap-4">
            <button
              type="button"
              role="switch"
              aria-checked={state.enabled}
              aria-label="Vacation mode"
              aria-disabled={busy}
              onClick={toggle}
              className={`${btn} ${
                state.enabled
                  ? 'bg-brand-600 text-on-brand hover:bg-brand-700'
                  : 'border border-line-strong bg-surface-overlay/40 text-content-primary hover:bg-surface-overlay/60'
              }`}
            >
              {busy ? <Loader2 size={16} className="animate-spin" aria-hidden /> : <Plane size={16} aria-hidden />}
              <span aria-hidden>Vacation mode: {state.enabled ? 'On' : 'Off'}</span>
            </button>
            <p className="text-sm text-content-secondary">
              {state.enabled
                ? since
                  ? `On since ${since}. Tap to turn it off.`
                  : 'On. Tap to turn it off.'
                : 'Off. Tap to turn it on.'}
            </p>
          </div>
        )}

        {/* Right under the switch, so a failed tap is seen on a phone. */}
        <div role="status" aria-live="polite" className="text-sm">
          {msg && <p className="text-success">{msg}</p>}
          {error && <p className="text-danger">{error}</p>}
        </div>
      </div>

      <div className="grid sm:grid-cols-2 gap-4 text-sm">
        <div>
          <h3 className="text-xs uppercase tracking-wider text-content-muted mb-1.5">Silenced while on</h3>
          <ul className="list-disc pl-5 space-y-1 text-content-secondary">
            <li>Morning and evening briefings, the daily recap</li>
            <li>Reminders on the speakers (they still reach your phone)</li>
            <li>Self-care nudges, calendar and temperature alerts</li>
            <li>Routines, bedtime light dimming and nudge, focus music</li>
            <li>“Hey Jess” on the voice satellites (no answer)</li>
          </ul>
        </div>
        <div>
          <h3 className="text-xs uppercase tracking-wider text-content-muted mb-1.5">Still works</h3>
          <ul className="list-disc pl-5 space-y-1 text-content-secondary">
            <li>Phone pushes and the dashboard inbox</li>
            <li>Chatting with Jess here (replies play on your device, not the house)</li>
            <li>Music you ask Jess to play, and Home Assistant’s own automations</li>
          </ul>
        </div>
      </div>
    </div>
  );
}
