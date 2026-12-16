'use client';

import { useState, useEffect, useCallback } from 'react';
import { Loader2 } from 'lucide-react';
import { settingsApi, type WorkHours, type Weekday } from '@/lib/settings-api';
import { SaveBar } from './IdentityPanel';
import { ErrorState } from '@/components/ui';
import type { DirtyRegister } from '@/app/(private)/settings/page';
import { friendlyError } from '@/lib/errors';

const DAY_LABELS: Array<{ key: Weekday; label: string }> = [
  { key: 'mon', label: 'Mon' },
  { key: 'tue', label: 'Tue' },
  { key: 'wed', label: 'Wed' },
  { key: 'thu', label: 'Thu' },
  { key: 'fri', label: 'Fri' },
  { key: 'sat', label: 'Sat' },
  { key: 'sun', label: 'Sun' },
];
const DAY_ORDER = DAY_LABELS.map((d) => d.key);
const HHMM = /^\d{2}:\d{2}$/;

function normalize(data: Partial<WorkHours>): WorkHours {
  return {
    start: data.start ?? '09:00',
    end: data.end ?? '17:00',
    // `??` not `||`: an empty list is a real choice (never work time).
    days: (data.days as Weekday[]) ?? ['mon', 'tue', 'wed', 'thu', 'fri'],
  };
}

function describe(start: string, end: string, days: Weekday[]): string {
  if (!days.length) return 'No workdays selected: personal tasks always come first.';
  const dayPart =
    days.length === 7
      ? 'every day'
      : DAY_ORDER.filter((d) => days.includes(d))
          .map((d) => DAY_LABELS.find((x) => x.key === d)?.label ?? d)
          .join(', ');
  return `Work tasks come first ${start}–${end} on ${dayPart}. Personal tasks come first the rest of the time.`;
}

interface PanelProps {
  registerDirty?: DirtyRegister;
}

export default function WorkHoursPanel({ registerDirty }: PanelProps = {}) {
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [original, setOriginal] = useState<WorkHours | null>(null);
  const [draft, setDraft] = useState<WorkHours | null>(null);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const norm = normalize(await settingsApi.getWorkHours());
      setOriginal(norm);
      setDraft(norm);
    } catch (e) {
      setError(friendlyError(e, 'Couldn’t load work hours.'));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const dirty = draft !== null && original !== null && JSON.stringify(draft) !== JSON.stringify(original);
  // The same checks the server makes, so the panel explains itself before
  // Save. A cleared or half-typed time input gives "".
  const missing = draft !== null && (!HHMM.test(draft.start) || !HHMM.test(draft.end));
  const backwards = draft !== null && !missing && draft.start >= draft.end;

  useEffect(() => {
    registerDirty?.('work', dirty);
  }, [dirty, registerDirty]);

  function toggleDay(day: Weekday) {
    setDraft((d) =>
      d
        ? {
            ...d,
            days: d.days.includes(day)
              ? d.days.filter((x) => x !== day)
              : DAY_ORDER.filter((x) => x === day || d.days.includes(x)),
          }
        : d,
    );
    setStatusMsg(null);
  }

  async function handleSave() {
    if (!draft || missing || backwards) return;
    setSaving(true);
    setError(null);
    setStatusMsg(null);
    try {
      const norm = normalize(await settingsApi.updateWorkHours(draft));
      setOriginal(norm);
      setDraft(norm);
      setStatusMsg('Saved.');
    } catch (e) {
      setError(friendlyError(e, 'Couldn’t save your changes.', { preferDetail: true }));
    } finally {
      setSaving(false);
    }
  }

  function handleDiscard() {
    if (original) setDraft(original);
    setStatusMsg(null);
    setError(null);
  }

  if (loading || !draft) {
    if (!loading && error) {
      return <ErrorState compact message={error} onRetry={load} className="py-6" />;
    }
    return (
      <div className="flex items-center justify-center py-10">
        <Loader2 className="animate-spin text-brand-500" size={24} />
      </div>
    );
  }

  return (
    <div className="space-y-5">
      <div>
        <h2 className="text-lg font-semibold text-content-primary">Work Hours</h2>
        <p className="text-sm text-content-secondary mt-1">
          During these hours Jess suggests work tasks and projects first. Outside them, personal ones
          come first. Untaken meds always come before both.
        </p>
      </div>

      <div className="grid sm:grid-cols-2 gap-4">
        <label className="flex flex-col gap-1.5">
          <span className="text-xs uppercase tracking-wider text-content-muted">Work starts</span>
          <input
            type="time"
            value={draft.start}
            onChange={(e) => {
              setDraft((d) => (d ? { ...d, start: e.target.value } : d));
              setStatusMsg(null);
            }}
            className="input"
          />
        </label>
        <label className="flex flex-col gap-1.5">
          <span className="text-xs uppercase tracking-wider text-content-muted">Work ends</span>
          <input
            type="time"
            value={draft.end}
            onChange={(e) => {
              setDraft((d) => (d ? { ...d, end: e.target.value } : d));
              setStatusMsg(null);
            }}
            className="input"
          />
        </label>
      </div>

      <fieldset>
        <legend className="text-xs uppercase tracking-wider text-content-muted mb-2">Workdays</legend>
        <div className="flex flex-wrap gap-2">
          {DAY_LABELS.map(({ key, label }) => {
            const active = draft.days.includes(key);
            return (
              <button
                key={key}
                type="button"
                onClick={() => toggleDay(key)}
                aria-pressed={active}
                className={`px-3 py-1.5 rounded-full text-sm border transition-colors ${
                  active
                    ? 'border-brand-500/60 bg-brand-500/15 text-brand-500'
                    : 'border-line text-content-secondary hover:border-line-strong hover:text-content-primary'
                }`}
              >
                {label}
              </button>
            );
          })}
        </div>
      </fieldset>

      {missing ? (
        <p className="text-sm text-danger/70" role="alert">
          Pick both a start and an end time.
        </p>
      ) : backwards ? (
        <p className="text-sm text-danger/70" role="alert">
          Work hours must start before they end on the same day.
        </p>
      ) : (
        <p className="text-sm text-content-secondary italic">{describe(draft.start, draft.end, draft.days)}</p>
      )}

      <SaveBar
        dirty={dirty}
        saving={saving}
        saveDisabled={missing || backwards}
        statusMsg={statusMsg}
        error={error}
        onSave={handleSave}
        onDiscard={handleDiscard}
      />
    </div>
  );
}
