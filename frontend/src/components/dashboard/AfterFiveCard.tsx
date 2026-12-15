'use client';

import { useEffect, useRef, useState } from 'react';
import { ExternalLink, Ticket } from 'lucide-react';
import { Button, Card, ErrorState } from '@/components/ui';
import { api } from '@/lib/api';
import { useEventScout } from '@/lib/hooks';
import type { EventScoutActionResult, EventScoutPick, EventScoutShow } from '@/lib/types';

// The After 5 scout's picks (orchestrator/event_scout.py, docs/EVENT_SCOUT.md):
// things to do after work that it put on its own calendar, with Keep (onto the
// real calendar) and Skip (gone for good) — the same actions as telling Jess
// "keep Tuesday". Renders nothing until the server says the scout is on, so an
// install that never turned it on never sees it (not even a loading flash).
// Every event field comes from a public web page: rendered as text, links only
// after the http(s) check below.

const FOCUS_RING = 'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand/50';
// The card sits among today's cards: a short list, the rest behind "Show more".
const FIRST_PICKS = 3;
const MAX_SHOWS = 3;
// Skip deletes for good: a second tap within this window confirms it.
const SKIP_CONFIRM_MS = 4000;

/** The link if it is plain http(s), else null. The server already checks;
 *  this keeps a javascript: or data: URL out of an href regardless. */
export function safeLink(url: string): { href: string; host: string } | null {
  try {
    const u = new URL(url);
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return null;
    return { href: u.href, host: u.hostname };
  } catch {
    return null;
  }
}

/** "through Sun Dec 20" for a multi-day show, else its weekday. Dates are
 *  YYYY-MM-DD, read as local calendar days (not UTC midnight). */
export function showSpan(first: string, last: string): string {
  const day = (iso: string): Date | null => {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso);
    return m ? new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3])) : null;
  };
  const a = day(first);
  const b = day(last);
  if (!a || !b) return '';
  if (b.getTime() > a.getTime()) {
    return `through ${b.toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric' })}`;
  }
  return a.toLocaleDateString('en-US', { weekday: 'short' });
}

/** What to say after a Keep / Skip that didn't work. Orchestrator answers carry
 *  `message`; the dashboard proxy's own refusals only carry `error`. */
export function failureText(res: EventScoutActionResult): string {
  if (res.message) return res.message;
  const err = res.error ?? '';
  if (err === 'feature_off') return 'The After 5 scout is turned off.';
  if (err === 'http_403' || /not allowed/i.test(err)) return 'This screen is read-only.';
  return 'That didn’t work; try again in a bit.';
}

function EventLink({ url, label }: { url: string; label: string }) {
  const link = safeLink(url);
  if (!link) return null;
  return (
    <a
      href={link.href}
      target="_blank"
      rel="noopener noreferrer nofollow"
      aria-label={`${label} on ${link.host} (opens in a new tab)`}
      className={`inline-flex items-center gap-1 text-xs text-info hover:underline rounded py-1 ${FOCUS_RING}`}
    >
      <ExternalLink size={12} aria-hidden />
      {link.host}
    </a>
  );
}

function PickRow({
  pick,
  busy,
  onAct,
}: {
  pick: EventScoutPick;
  busy: boolean;
  onAct: (pick: EventScoutPick, action: 'keep' | 'skip') => void;
}) {
  const [confirmSkip, setConfirmSkip] = useState(false);
  useEffect(() => {
    if (!confirmSkip) return;
    const t = setTimeout(() => setConfirmSkip(false), SKIP_CONFIRM_MS);
    return () => clearTimeout(t);
  }, [confirmSkip]);

  const onSkip = () => {
    if (!confirmSkip) {
      setConfirmSkip(true);
      return;
    }
    setConfirmSkip(false);
    onAct(pick, 'skip');
  };

  return (
    <li className="p-2.5 rounded-lg bg-surface-raised/40 border border-ink/30">
      <p className="text-[11px] uppercase tracking-wider text-content-muted">{pick.when}</p>
      <p className="text-sm font-medium text-content-primary break-words line-clamp-2">{pick.title}</p>
      {(pick.venue || pick.price) && (
        <p className="flex gap-1.5 text-xs text-content-secondary min-w-0">
          {pick.venue && <span className="truncate min-w-0">{pick.venue}</span>}
          {pick.venue && pick.price && <span aria-hidden>·</span>}
          {pick.price && <span className="shrink-0">{pick.price}</span>}
        </p>
      )}
      <div className="flex items-center justify-between gap-3 mt-1">
        <EventLink url={pick.url} label={pick.title} />
        <div className="flex gap-3 shrink-0 ml-auto">
          <Button
            variant="secondary"
            size="sm"
            disabled={busy}
            onClick={() => onAct(pick, 'keep')}
            aria-label={`Keep ${pick.title}: put it on your calendar`}
            className="min-h-11 min-w-16"
          >
            Keep
          </Button>
          <Button
            variant={confirmSkip ? 'danger' : 'ghost'}
            size="sm"
            disabled={busy}
            onClick={onSkip}
            aria-label={confirmSkip ? `Tap again to skip ${pick.title} for good` : `Skip ${pick.title}`}
            className="min-h-11 min-w-16"
          >
            {confirmSkip ? 'Skip?' : 'Skip'}
          </Button>
        </div>
      </div>
    </li>
  );
}

function ShowRow({ show }: { show: EventScoutShow }) {
  const span = showSpan(show.first, show.last);
  return (
    <li className="text-sm text-content-primary">
      <span className="break-words">{show.title}</span>
      {show.venue && <span className="text-content-secondary"> ({show.venue})</span>}
      {span && <span className="text-content-muted">, {span}</span>}
      <div>
        <EventLink url={show.url} label={show.title} />
      </div>
    </li>
  );
}

export default function AfterFiveCard() {
  const { data, error, mutate } = useEventScout();
  const [busy, setBusy] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [status, setStatus] = useState<{ ok: boolean; text: string } | null>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);

  // Nothing until the server has said the scout is on (SWR keeps that answer
  // through a later failed poll, so an open card then shows its error state).
  if (!data?.enabled) return null;

  const picks = data.picks;
  const shown = expanded ? picks : picks.slice(0, FIRST_PICKS);
  const hidden = picks.length - shown.length;
  const playing = data.playing.slice(0, MAX_SHOWS);
  const calendar = data.calendar_name || 'After 5';

  const handleAct = async (pick: EventScoutPick, action: 'keep' | 'skip') => {
    setBusy(true);
    setStatus(null);
    try {
      const res = await api.eventScoutAction(pick.id, action);
      if (res.ok) {
        // Removed only once the server confirms (a Keep writes the real calendar).
        mutate((cur) => cur && { ...cur, picks: cur.picks.filter((p) => p.id !== pick.id) }, { revalidate: false });
        setStatus({ ok: true, text: res.message || 'Done.' });
        // The row (and the button that had focus) is gone: keep keyboard users in the card.
        headingRef.current?.focus();
      } else {
        setStatus({ ok: false, text: failureText(res) });
      }
    } catch {
      setStatus({ ok: false, text: 'That didn’t work; try again in a bit.' });
    } finally {
      setBusy(false);
      mutate();
    }
  };

  return (
    <Card>
      <h2
        ref={headingRef}
        tabIndex={-1}
        className={`text-lg font-semibold text-content-primary mb-3 flex items-center gap-2 rounded ${FOCUS_RING}`}
      >
        <Ticket size={18} className="text-brand-400" aria-hidden />
        After 5
        {picks.length > 0 && (
          <span className="text-xs bg-brand-500/20 text-brand-400 px-2 py-0.5 rounded-full">{picks.length}</span>
        )}
      </h2>

      {(error || data.problem === 'calendar_error') && (
        <ErrorState compact message="Couldn’t load your After 5 picks." onRetry={() => mutate()} />
      )}

      {!error && data.problem === 'no_calendar' && (
        <p className="text-sm text-content-muted">
          Create a calendar named “{calendar}” and your picks will show up here.
        </p>
      )}

      {!error && data.calendar_ready && picks.length === 0 && (
        <p className="text-sm text-content-muted">
          No picks right now.
          {data.schedule ? ` New ideas arrive ${data.schedule},` : ' New ideas arrive each week,'} or ask Jess to
          find something this week.
        </p>
      )}

      {!error && picks.length > 0 && (
        <>
          <ul id="after5-picks" className="space-y-2" aria-label="After 5 picks">
            {shown.map((pick) => (
              <PickRow key={pick.id} pick={pick} busy={busy} onAct={handleAct} />
            ))}
          </ul>
          {(hidden > 0 || expanded) && picks.length > FIRST_PICKS && (
            <button
              type="button"
              onClick={() => setExpanded((v) => !v)}
              aria-expanded={expanded}
              aria-controls="after5-picks"
              className={`text-xs text-content-muted hover:text-brand-400 transition-colors pt-2 rounded ${FOCUS_RING}`}
            >
              {expanded ? 'Show fewer' : `Show ${hidden} more`}
            </button>
          )}
        </>
      )}

      <p
        role="status"
        aria-live="polite"
        className={`text-xs mt-2 empty:mt-0 ${status?.ok ? 'text-success' : 'text-danger'}`}
      >
        {status?.text ?? ''}
      </p>

      {!error && playing.length > 0 && (
        <div className="mt-3">
          <h3 className="text-xs uppercase tracking-wider text-content-muted mb-1.5">Playing this week</h3>
          <ul className="space-y-1.5">
            {playing.map((show, i) => (
              <ShowRow key={`${show.title}-${i}`} show={show} />
            ))}
          </ul>
        </div>
      )}
    </Card>
  );
}
