'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { Loader2, Plus, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui';
import { settingsApi, type MediaPreset } from '@/lib/settings-api';
import { SaveBar } from './IdentityPanel';
import type { DirtyRegister } from '@/app/(private)/settings/page';
import { friendlyError } from '@/lib/errors';

// Validation lives in orchestrator/media_presets.py. A refused save comes back
// as "presets[<0-based index>]: <reason>"; the panel maps it to the row.

interface Row extends MediaPreset {
  /** Local key only, never sent: rows can be removed from the middle. */
  uid: number;
}

interface PanelProps {
  registerDirty?: DirtyRegister;
}

const DEFAULT_MAX = 24;
const ROW_ERROR_RE = /^presets\[(\d+)\]: ([\s\S]*)$/;

function toPayload(rows: Row[]): MediaPreset[] {
  return rows.map(({ name, media_content_id, media_content_type }) => ({
    name: name.trim(),
    media_content_id: media_content_id.trim(),
    media_content_type: (media_content_type ?? '').trim() || 'music',
  }));
}

export default function MediaPresetsPanel({ registerDirty }: PanelProps = {}) {
  const nextUid = useRef(1);
  const nameInputs = useRef(new Map<number, HTMLInputElement>());
  const idInputs = useRef(new Map<number, HTMLInputElement>());
  const rowItems = useRef(new Map<number, HTMLLIElement>());
  const removeButtons = useRef(new Map<number, HTMLButtonElement>());
  const addButton = useRef<HTMLButtonElement>(null);
  const focusAfterRender = useRef<(() => void) | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [original, setOriginal] = useState<MediaPreset[] | null>(null);
  const [rows, setRows] = useState<Row[]>([]);
  const [max, setMax] = useState(DEFAULT_MAX);
  const [fileNote, setFileNote] = useState<string | null>(null);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  /** The row a refused save named, and why (shown inside that row). */
  const [rowError, setRowError] = useState<{ uid: number; reason: string } | null>(null);

  const withUids = useCallback(
    (presets: MediaPreset[]): Row[] => presets.map((p) => ({ ...p, uid: nextUid.current++ })),
    [],
  );

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const view = await settingsApi.getMediaPresets();
      const presets = view?.presets ?? [];
      setOriginal(toPayload(withUids(presets)));
      setRows(withUids(presets));
      setMax(view?.max ?? DEFAULT_MAX);
      if (view?.unreadable) {
        setFileNote(
          'The saved presets file couldn’t be read, so Jess has nothing to play. Saving here replaces it.',
        );
      } else if (view?.skipped) {
        setFileNote(
          `${view.skipped} hand-edited ${view.skipped === 1 ? 'entry was' : 'entries were'} left out because ` +
            'they don’t pass the rules. Saving here replaces the whole file.',
        );
      } else {
        setFileNote(null);
      }
    } catch (e) {
      setLoadError(friendlyError(e, 'Couldn’t load media presets.'));
    } finally {
      setLoading(false);
    }
  }, [withUids]);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    focusAfterRender.current?.();
    focusAfterRender.current = null;
  });

  const dirty = original !== null && JSON.stringify(toPayload(rows)) !== JSON.stringify(original);

  useEffect(() => {
    registerDirty?.('media', dirty);
  }, [dirty, registerDirty]);

  function clearRowError(uid: number) {
    if (uid === rowError?.uid) {
      setRowError(null);
      setError(null);
    }
  }

  function patch(uid: number, field: keyof MediaPreset, value: string) {
    setRows((rs) => rs.map((r) => (r.uid === uid ? { ...r, [field]: value } : r)));
    setStatusMsg(null);
    clearRowError(uid);
  }

  function addRow() {
    const uid = nextUid.current++;
    setRows((rs) => [...rs, { uid, name: '', media_content_id: '', media_content_type: 'music' }]);
    setStatusMsg(null);
    focusAfterRender.current = () => nameInputs.current.get(uid)?.focus();
  }

  function removeRow(uid: number) {
    const at = rows.findIndex((r) => r.uid === uid);
    const next = rows[at + 1] ?? rows[at - 1];
    setRows((rs) => rs.filter((r) => r.uid !== uid));
    setStatusMsg(null);
    clearRowError(uid);
    focusAfterRender.current = () =>
      (next ? removeButtons.current.get(next.uid) : addButton.current)?.focus();
  }

  async function handleSave() {
    setSaving(true);
    setError(null);
    setRowError(null);
    setStatusMsg(null);
    try {
      const saved = await settingsApi.updateMediaPresets(toPayload(rows));
      const presets = saved?.presets ?? [];
      setOriginal(toPayload(withUids(presets)));
      // Same rows back (the usual case): keep their keys so inputs and focus stay put.
      setRows(
        presets.length === rows.length
          ? presets.map((p, i) => ({ ...p, uid: rows[i].uid }))
          : withUids(presets),
      );
      setFileNote(null);
      setStatusMsg('Saved. Jess can play these now.');
    } catch (e) {
      const message = friendlyError(e, 'Couldn’t save your presets.', { preferDetail: true });
      const match = ROW_ERROR_RE.exec(message);
      const row = match ? rows[Number(match[1])] : undefined;
      if (match && row) {
        const reason = match[2];
        const label = row.name.trim() ? `“${row.name.trim()}”` : `Preset ${Number(match[1]) + 1}`;
        setRowError({ uid: row.uid, reason });
        setError(`Not saved: fix ${label}, marked above.`);
        // Name reasons start with "name" (media_presets.validate_name) or are the duplicate check.
        const nameProblem = /^name |already has this name/.test(reason);
        focusAfterRender.current = () => {
          rowItems.current.get(row.uid)?.scrollIntoView?.({ block: 'center' });
          (nameProblem ? nameInputs : idInputs).current.get(row.uid)?.focus({ preventScroll: true });
        };
      } else {
        setError(message);
      }
    } finally {
      setSaving(false);
    }
  }

  function handleDiscard() {
    if (original) setRows(withUids(original));
    setStatusMsg(null);
    setError(null);
    setRowError(null);
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center py-10">
        <Loader2 className="animate-spin text-brand-500" size={24} />
      </div>
    );
  }

  if (loadError) {
    return (
      <div className="space-y-3">
        <p role="alert" className="text-sm text-danger">
          {loadError}
        </p>
        <Button type="button" variant="secondary" onClick={load}>
          Retry
        </Button>
      </div>
    );
  }

  const full = rows.length >= max;

  return (
    <div className="space-y-5">
      <div>
        <h2 className="text-lg font-semibold text-content-primary">Media presets</h2>
        <p className="text-sm text-content-secondary mt-1">
          The sounds and music Jess can play when you ask (&ldquo;play rain in the bedroom&rdquo;). She plays only
          these, by name; with none saved she&rsquo;ll tell you there&rsquo;s nothing to play.
        </p>
        <ul className="text-xs text-content-muted mt-2 space-y-1 list-disc pl-5">
          <li>
            A radio station:{' '}
            <code className="bg-surface-raised px-1 rounded break-all">media-source://radio_browser/</code> plus
            the station&rsquo;s <code className="bg-surface-raised px-1 rounded">stationuuid</code> from
            radio-browser.info (needs Home Assistant&rsquo;s Radio Browser integration).
          </li>
          <li>
            A file in Home Assistant&rsquo;s media folder:{' '}
            <code className="bg-surface-raised px-1 rounded break-all">
              media-source://media_source/local/rain.mp3
            </code>
          </li>
          <li>
            A stream URL: <code className="bg-surface-raised px-1 rounded">https://…</code> (no user name or
            password in it).
          </li>
        </ul>
        {fileNote && <p className="text-xs text-warning mt-2">{fileNote}</p>}
      </div>

      {rows.length === 0 ? (
        <p className="text-sm text-content-muted">No presets yet.</p>
      ) : (
        <ul className="space-y-3">
          {rows.map((r, i) => {
            const label = r.name.trim() || `Preset ${i + 1}`;
            const invalid = r.uid === rowError?.uid;
            const errorId = `media-preset-error-${r.uid}`;
            return (
              <li
                key={r.uid}
                ref={(el) => {
                  if (el) rowItems.current.set(r.uid, el);
                  else rowItems.current.delete(r.uid);
                }}
                role="group"
                aria-label={label}
                className={`rounded-lg border bg-surface-base/40 p-3 grid gap-3 xl:grid-cols-[180px_minmax(0,1fr)_110px_auto] xl:items-end ${
                  invalid ? 'border-danger' : 'border-line'
                }`}
              >
                <label className="flex flex-col gap-1.5">
                  <span className="text-xs uppercase tracking-wider text-content-muted">Name</span>
                  <input
                    ref={(el) => {
                      if (el) nameInputs.current.set(r.uid, el);
                      else nameInputs.current.delete(r.uid);
                    }}
                    type="text"
                    value={r.name}
                    onChange={(e) => patch(r.uid, 'name', e.target.value)}
                    placeholder="Rain"
                    maxLength={32}
                    readOnly={saving}
                    aria-invalid={invalid || undefined}
                    aria-describedby={invalid ? errorId : undefined}
                    className="input"
                  />
                </label>
                <label className="flex flex-col gap-1.5 min-w-0">
                  <span className="text-xs uppercase tracking-wider text-content-muted">Station, file or URL</span>
                  <input
                    ref={(el) => {
                      if (el) idInputs.current.set(r.uid, el);
                      else idInputs.current.delete(r.uid);
                    }}
                    type="text"
                    inputMode="url"
                    autoCapitalize="none"
                    autoCorrect="off"
                    value={r.media_content_id}
                    onChange={(e) => patch(r.uid, 'media_content_id', e.target.value)}
                    placeholder="media-source://radio_browser/…"
                    maxLength={2048}
                    spellCheck={false}
                    readOnly={saving}
                    aria-invalid={invalid || undefined}
                    aria-describedby={invalid ? errorId : undefined}
                    className="input font-mono"
                  />
                </label>
                <label className="flex flex-col gap-1.5">
                  <span className="text-xs uppercase tracking-wider text-content-muted">Type</span>
                  <input
                    type="text"
                    autoCapitalize="none"
                    autoCorrect="off"
                    value={r.media_content_type ?? ''}
                    onChange={(e) => patch(r.uid, 'media_content_type', e.target.value)}
                    placeholder="music"
                    maxLength={40}
                    spellCheck={false}
                    readOnly={saving}
                    className="input font-mono"
                  />
                </label>
                <button
                  ref={(el) => {
                    if (el) removeButtons.current.set(r.uid, el);
                    else removeButtons.current.delete(r.uid);
                  }}
                  type="button"
                  onClick={() => removeRow(r.uid)}
                  disabled={saving}
                  aria-label={`Remove ${label}`}
                  className="justify-self-start inline-flex items-center justify-center min-h-[44px] min-w-[44px] rounded-md border border-line text-content-primary hover:bg-danger/20 hover:text-danger hover:border-danger/40 disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-500"
                >
                  <Trash2 size={14} />
                </button>
                {invalid && (
                  <p id={errorId} className="xl:col-span-4 text-xs text-danger [overflow-wrap:anywhere]">
                    {rowError?.reason}
                  </p>
                )}
              </li>
            );
          })}
        </ul>
      )}

      <div className="flex flex-wrap items-center gap-3">
        <Button ref={addButton} type="button" variant="secondary" onClick={addRow} disabled={saving || full}>
          <Plus size={14} />
          Add preset
        </Button>
        {full && <span className="text-xs text-content-muted">{max} presets max</span>}
      </div>

      <SaveBar
        dirty={dirty}
        saving={saving}
        statusMsg={statusMsg}
        error={error}
        onSave={handleSave}
        onDiscard={handleDiscard}
      />
    </div>
  );
}
