'use client';

import { useState, useRef, useEffect, useCallback } from 'react';
import { readSpeakableSelection, type SpeakableSelection } from '@/lib/speech-selection';

/**
 * A highlight that disappears within this long after a press outside the bar
 * was dismissed by that press (tap / click elsewhere), so the bar goes too.
 */
export const OUTSIDE_PRESS_MS = 800;

export interface UseSpeakableSelectionReturn {
  /** The last speakable highlight (see the hook's doc for when it is dropped). */
  selection: SpeakableSelection | null;
  /** Forget the selection and remove the highlight. */
  clear: () => void;
  /** Ref for the bar that acts on the selection. */
  barRef: (el: HTMLElement | null) => void;
  /** Desktop: stops a mousedown on the bar from clearing the highlight. */
  onBarMouseDown: (e: { preventDefault: () => void }) => void;
}

const same = (a: SpeakableSelection | null, b: SpeakableSelection) =>
  !!a && a.uid === b.uid && a.offset === b.offset && a.text === b.text;

/**
 * Tracks what the user has highlighted in a speakable chat reply.
 *
 * The selection is KEPT when the highlight disappears for any reason other
 * than a press outside the bar: above all a tap ON the bar, which iOS treats
 * as "tap outside the text" and uses to clear the highlight, sometimes before
 * the click lands (or instead of it). It is DROPPED when:
 * - the highlight goes within OUTSIDE_PRESS_MS of a press outside the bar
 *   (newer than the last press on the bar);
 * - a tap outside the bar ends (pointerup) with no speakable highlight left:
 *   on iOS the highlight is usually gone already after playing, so this is
 *   what closes the bar there. A scroll ends in pointercancel, not pointerup,
 *   so scrolling keeps the bar;
 * - clear() is called.
 * A mouse drag publishes its selection when the button is released, not on
 * every step, so the bar never appears (and moves the layout) mid-drag.
 */
export default function useSpeakableSelection(): UseSpeakableSelectionReturn {
  const [selection, setSelection] = useState<SpeakableSelection | null>(null);
  const barElRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    let lastOutsideDown = 0;
    let lastBarDown = 0;
    let mouseDragging = false;

    const publish = (next: SpeakableSelection) => setSelection((prev) => (same(prev, next) ? prev : next));
    const onBar = (e: Event) =>
      !!barElRef.current && e.target instanceof Node && barElRef.current.contains(e.target);

    const onPointerDown = (e: PointerEvent) => {
      if (onBar(e)) {
        lastBarDown = Date.now();
        return;
      }
      lastOutsideDown = Date.now();
      if (e.pointerType === 'mouse') mouseDragging = true;
    };
    const onPointerEnd = (e: PointerEvent) => {
      if (onBar(e)) return;
      const wasDragging = mouseDragging;
      mouseDragging = false;
      const next = readSpeakableSelection(document.getSelection());
      if (next) publish(next);
      else if (e.type === 'pointerup' || wasDragging) setSelection(null);
    };
    const onSelectionChange = () => {
      const next = readSpeakableSelection(document.getSelection());
      if (next) {
        if (!mouseDragging) publish(next);
        return;
      }
      const now = Date.now();
      if (lastOutsideDown > lastBarDown && now - lastOutsideDown < OUTSIDE_PRESS_MS) setSelection(null);
    };

    document.addEventListener('pointerdown', onPointerDown, true);
    document.addEventListener('pointerup', onPointerEnd, true);
    document.addEventListener('pointercancel', onPointerEnd, true);
    document.addEventListener('selectionchange', onSelectionChange);
    return () => {
      document.removeEventListener('pointerdown', onPointerDown, true);
      document.removeEventListener('pointerup', onPointerEnd, true);
      document.removeEventListener('pointercancel', onPointerEnd, true);
      document.removeEventListener('selectionchange', onSelectionChange);
    };
  }, []);

  const clear = useCallback(() => {
    setSelection(null);
    try {
      document.getSelection()?.removeAllRanges();
    } catch { /* nothing to remove */ }
  }, []);

  const barRef = useCallback((el: HTMLElement | null) => { barElRef.current = el; }, []);
  const onBarMouseDown = useCallback((e: { preventDefault: () => void }) => e.preventDefault(), []);

  return { selection, clear, barRef, onBarMouseDown };
}
