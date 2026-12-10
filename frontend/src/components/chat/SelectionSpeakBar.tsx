'use client';

import { useEffect } from 'react';
import { Volume2, Play, X } from 'lucide-react';

interface SelectionSpeakBarProps {
  /** What "Play selection" reads, shown so it's clear even if iOS drops the highlight. */
  text: string;
  /** Speak only the highlighted words. Wired to a tap (iOS audio unlock). */
  onPlaySelection: () => void;
  /** Speak the reply from the highlighted word to its end. Wired to a tap. */
  onPlayFromHere: () => void;
  selectionDisabled?: boolean;
  fromHereDisabled?: boolean;
  /** `viaKeyboard`: closed with Escape or a keyboard press of the close button. */
  onDismiss: (viaKeyboard: boolean) => void;
  barRef: (el: HTMLElement | null) => void;
  onMouseDown: (e: { preventDefault: () => void }) => void;
}

const FOCUS_RING = 'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand/50';
const BUTTON = `flex items-center gap-1.5 min-h-11 px-3 rounded-lg text-xs bg-surface-overlay/40 text-content-secondary hover:text-content-primary disabled:opacity-50 disabled:hover:text-content-secondary transition-colors shrink-0 ${FOCUS_RING}`;
const PREVIEW_CHARS = 60;
const TITLE_CHARS = 200;

/** First `n` characters, never splitting an emoji's surrogate pair. */
function head(s: string, n: number): string {
  const chars = Array.from(s);
  return chars.length > n ? `${chars.slice(0, n).join('').trimEnd()}…` : s;
}

/**
 * Docked above the chat input (not floated next to the text) so it never sits
 * under the iPhone's own Copy / Look Up menu. `select-none` so a mouse drag
 * that runs onto it can't pull the bar's own text into the selection.
 */
export default function SelectionSpeakBar({
  text, onPlaySelection, onPlayFromHere, selectionDisabled, fromHereDisabled, onDismiss, barRef, onMouseDown,
}: SelectionSpeakBarProps) {
  const flat = text.replace(/\s+/g, ' ').trim();

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !e.defaultPrevented) onDismiss(true);
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [onDismiss]);

  return (
    <div
      ref={barRef}
      onMouseDown={onMouseDown}
      role="group"
      aria-label="Read the highlighted text aloud"
      className="relative flex flex-wrap items-center gap-x-2 gap-y-1 mb-2 px-2 py-1.5 rounded-lg bg-surface-overlay/40 select-none"
    >
      {/* Phone: preview (close button pinned beside it) on the first line, both
          play buttons on the second. DOM order = desktop visual order, for Tab. */}
      <span
        className="basis-full sm:basis-0 sm:flex-1 min-w-0 truncate pl-1 pr-12 sm:pr-1 min-h-11 sm:min-h-0 leading-[2.75rem] sm:leading-normal text-xs text-content-muted"
        title={head(flat, TITLE_CHARS)}
      >
        “{head(flat, PREVIEW_CHARS)}”
      </span>
      <button onClick={onPlaySelection} disabled={selectionDisabled} className={BUTTON}>
        <Volume2 size={14} aria-hidden />
        Play selection
      </button>
      <button onClick={onPlayFromHere} disabled={fromHereDisabled} className={BUTTON}>
        <Play size={14} aria-hidden />
        Play from here
      </button>
      <button
        // detail 0 = activated from the keyboard, not a pointer.
        onClick={(e) => onDismiss(e.detail === 0)}
        aria-label="Dismiss read-aloud bar"
        title="Dismiss"
        className={`absolute top-0.5 right-0.5 sm:static inline-flex items-center justify-center min-h-11 min-w-11 rounded-lg text-content-muted hover:text-content-primary transition-colors shrink-0 ${FOCUS_RING}`}
      >
        <X size={16} aria-hidden />
      </button>
    </div>
  );
}
