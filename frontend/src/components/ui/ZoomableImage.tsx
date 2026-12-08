'use client';

import { KeyboardEvent, PointerEvent, useEffect, useRef, useState } from 'react';
import { ZoomIn, ZoomOut } from 'lucide-react';
import { Button } from './Button';
import { useReducedMotion } from '@/hooks/useReducedMotion';

export const MIN_SCALE = 1;
export const MAX_SCALE = 5;
/** One press of a magnifier button (or of + / -). */
const STEP = 1.5;
/** A tap on the fitted picture zooms this far, centred where it landed. */
const TAP_SCALE = 2.5;
/** How far (px) a press may wander and still count as a tap, not a drag:
 *  a fingertip drifts more than a mouse. */
const TAP_SLOP = { mouse: 6, touch: 10 };
/** Arrow keys pan by this share of the picture. */
const KEY_PAN = 0.1;

export type View = { s: number; x: number; y: number };
const FIT: View = { s: 1, x: 0, y: 0 };

/** Scale within limits, and pan only as far as the zoomed picture still covers
 *  its frame (w × h = the picture's size at scale 1). */
export function clampView(v: View, w: number, h: number): View {
  const s = Math.min(MAX_SCALE, Math.max(MIN_SCALE, v.s));
  if (s <= MIN_SCALE + 0.01) return FIT;
  const mx = ((s - 1) * w) / 2;
  const my = ((s - 1) * h) / 2;
  return { s, x: Math.min(mx, Math.max(-mx, v.x)), y: Math.min(my, Math.max(-my, v.y)) };
}

/** Zoom to `s` while the point (px, py), measured from the frame's centre,
 *  stays under the finger / cursor. */
export function zoomAt(v: View, s: number, px: number, py: number, w: number, h: number): View {
  const target = Math.min(MAX_SCALE, Math.max(MIN_SCALE, s));
  const k = target / v.s;
  return clampView({ s: target, x: px - (px - v.x) * k, y: py - (py - v.y) * k }, w, h);
}

interface Props {
  src: string;
  alt: string;
  /** Classes for the <img> at scale 1 (size limits). */
  className?: string;
}

type Point = { x: number; y: number };
type Gesture = { start: Point; slop: number; moved: boolean; pinched: boolean; dist: number; mid: Point };
/** Safari's trackpad pinch (GestureEvent isn't in the DOM typings). */
type SafariGesture = Event & { scale: number; clientX: number; clientY: number };

const pct = (s: number) => `${Math.round(s * 100)}%`;

/**
 * A picture you can look into: the magnifier buttons (or + / - / 0 and the
 * arrow keys), a tap on a spot (zooms in there; a second tap fits it again),
 * a drag to look around, a pinch (phone, trackpad), ctrl + wheel on a
 * computer; a plain wheel or two-finger scroll pans once zoomed. Up to 5×.
 * `touch-action: none` keeps the phone from zooming the whole page instead.
 * Used by the chat's full-size picture view (MediaCard).
 */
export function ZoomableImage({ src, alt, className = '' }: Props) {
  const frameRef = useRef<HTMLDivElement>(null);
  const imgRef = useRef<HTMLImageElement>(null);
  const [view, setViewState] = useState<View>(FIT);
  // The ref is written with the state, never during render: two pointer moves
  // in one frame (both fingers of a pinch) must each build on the other.
  const viewRef = useRef(view);
  const setView = (v: View) => {
    viewRef.current = v;
    setViewState(v);
  };
  // What a screen reader hears: only changes made with a button or a key,
  // never every step of a pinch.
  const [announced, setAnnounced] = useState('');
  // While a finger or the mouse moves the picture, it follows without easing.
  const [moving, setMoving] = useState(false);
  const reducedMotion = useReducedMotion();
  const pointers = useRef(new Map<number, Point>());
  const gesture = useRef<Gesture | null>(null);

  /** The picture's size at scale 1, and a client point relative to its centre
   *  (the frame fits the picture, so the frame's centre is the picture's). */
  const measure = (clientX = 0, clientY = 0) => {
    const r = frameRef.current?.getBoundingClientRect();
    const w = imgRef.current?.offsetWidth ?? 0;
    const h = imgRef.current?.offsetHeight ?? 0;
    if (!r) return { px: 0, py: 0, w, h };
    return { px: clientX - r.left - r.width / 2, py: clientY - r.top - r.height / 2, w, h };
  };

  /** Zoom by `factor` about the centre of what's on screen (buttons, keys). */
  const zoomBy = (factor: number) => {
    const v = viewRef.current;
    const { w, h } = measure();
    const next = zoomAt(v, v.s * factor, 0, 0, w, h);
    setView(next);
    setAnnounced(`Zoom ${pct(next.s)}`);
  };

  const fit = () => {
    if (viewRef.current.s <= MIN_SCALE) return;
    setView(FIT);
    setAnnounced('Zoom 100%, whole picture');
  };

  const panBy = (dx: number, dy: number) => {
    const v = viewRef.current;
    if (v.s <= MIN_SCALE) return;
    const { w, h } = measure();
    setView(clampView({ s: v.s, x: v.x + dx, y: v.y + dy }, w, h));
  };

  // Wheel, Safari's trackpad pinch and resizes need listeners React doesn't
  // give: non-passive (so the dialog doesn't scroll or the page zoom instead).
  useEffect(() => {
    const frame = frameRef.current;
    if (!frame) return;
    const size = () => ({ w: imgRef.current?.offsetWidth ?? 0, h: imgRef.current?.offsetHeight ?? 0 });
    const around = (clientX: number, clientY: number) => {
      const r = frame.getBoundingClientRect();
      return { px: clientX - r.left - r.width / 2, py: clientY - r.top - r.height / 2 };
    };
    // A trackpad sends a stream of events: follow it without easing, like a
    // finger, until it goes quiet.
    let idle: ReturnType<typeof setTimeout> | undefined;
    const streaming = () => {
      setMoving(true);
      clearTimeout(idle);
      idle = setTimeout(() => setMoving(false), 120);
    };
    const onWheel = (e: WheelEvent) => {
      const v = viewRef.current;
      const { w, h } = size();
      if (e.ctrlKey) {
        // A trackpad pinch (Chrome, Firefox) or ctrl + wheel: zoom here.
        e.preventDefault();
        streaming();
        const { px, py } = around(e.clientX, e.clientY);
        // One mouse-wheel notch (~100) is capped to about 1.6×; a pinch's small deltas pass as they are.
        const delta = Math.max(-50, Math.min(50, e.deltaY));
        setView(zoomAt(v, v.s * Math.exp(-delta * 0.01), px, py, w, h));
      } else if (v.s > MIN_SCALE) {
        // Zoomed: scrolling looks around. At 1× the dialog scrolls as usual.
        e.preventDefault();
        streaming();
        setView(clampView({ s: v.s, x: v.x - e.deltaX, y: v.y - e.deltaY }, w, h));
      }
    };
    // Safari on a Mac sends a trackpad pinch as gesture events, not ctrl +
    // wheel. iOS sends them for a two-finger touch too, but that pinch is
    // already handled with pointers, so only a pinch with no pointer down.
    // Step by step (each change against the last), so a pinch whose pointers
    // went away halfway never multiplies a stale start.
    let lastScale = 1;
    const onGestureStart = (e: Event) => {
      lastScale = 1;
      if (pointers.current.size === 0) e.preventDefault();
    };
    const onGestureChange = (e: Event) => {
      const g = e as SafariGesture;
      const step = lastScale > 0 && g.scale > 0 ? g.scale / lastScale : 1;
      lastScale = g.scale;
      if (pointers.current.size > 0) return;
      e.preventDefault();
      streaming();
      const v = viewRef.current;
      const { w, h } = size();
      const { px, py } = around(g.clientX, g.clientY);
      setView(zoomAt(v, v.s * step, px, py, w, h));
    };
    frame.addEventListener('wheel', onWheel, { passive: false });
    frame.addEventListener('gesturestart', onGestureStart);
    frame.addEventListener('gesturechange', onGestureChange);
    // A turned phone or a resized window: keep the pan inside the new edges.
    const resize = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(() => {
      const { w, h } = size();
      const v = viewRef.current;
      const next = clampView(v, w, h);
      if (next.s !== v.s || next.x !== v.x || next.y !== v.y) setView(next);
    });
    resize?.observe(frame);
    return () => {
      frame.removeEventListener('wheel', onWheel);
      frame.removeEventListener('gesturestart', onGestureStart);
      frame.removeEventListener('gesturechange', onGestureChange);
      resize?.disconnect();
      clearTimeout(idle);
    };
    // setView only writes a ref and a state setter: the listeners never need re-binding.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const twoFingers = () => {
    const [a, b] = Array.from(pointers.current.values());
    return { dist: Math.hypot(a.x - b.x, a.y - b.y), mid: { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 } };
  };

  const onPointerDown = (e: PointerEvent<HTMLDivElement>) => {
    // Only a plain left press: a Mac's ctrl + click opens the context menu and
    // often never sends its pointerup.
    if (e.pointerType === 'mouse' && (e.button !== 0 || e.ctrlKey)) return;
    e.currentTarget.setPointerCapture?.(e.pointerId);
    const p = { x: e.clientX, y: e.clientY };
    pointers.current.set(e.pointerId, p);
    if (pointers.current.size === 1) {
      const slop = e.pointerType === 'mouse' ? TAP_SLOP.mouse : TAP_SLOP.touch;
      gesture.current = { start: p, slop, moved: false, pinched: false, dist: 0, mid: p };
    } else if (gesture.current) {
      const { dist, mid } = twoFingers();
      gesture.current = { ...gesture.current, pinched: true, dist, mid };
      setMoving(true);
    }
  };

  const onPointerMove = (e: PointerEvent<HTMLDivElement>) => {
    const prev = pointers.current.get(e.pointerId);
    const g = gesture.current;
    if (!prev || !g) return;
    if (e.pointerType === 'mouse' && e.buttons === 0) {
      // The button came up where we didn't hear it: the drag is over.
      pointers.current.delete(e.pointerId);
      gesture.current = null;
      setMoving(false);
      return;
    }
    const p = { x: e.clientX, y: e.clientY };
    pointers.current.set(e.pointerId, p);
    if (pointers.current.size >= 2) {
      // Pinch: scale by the change in finger distance about their midpoint,
      // and follow the midpoint as it moves.
      const { dist, mid } = twoFingers();
      const v = viewRef.current;
      const m = measure(mid.x, mid.y);
      const scaled = g.dist > 0 ? zoomAt(v, v.s * (dist / g.dist), m.px, m.py, m.w, m.h) : v;
      setView(clampView({ ...scaled, x: scaled.x + mid.x - g.mid.x, y: scaled.y + mid.y - g.mid.y }, m.w, m.h));
      gesture.current = { ...g, dist, mid };
      return;
    }
    if (!g.moved && Math.hypot(p.x - g.start.x, p.y - g.start.y) > g.slop) {
      g.moved = true;
      setMoving(true);
    }
    if (g.moved) panBy(p.x - prev.x, p.y - prev.y);
  };

  const onPointerEnd = (e: PointerEvent<HTMLDivElement>) => {
    if (!pointers.current.delete(e.pointerId)) return;
    const g = gesture.current;
    if (pointers.current.size > 0) {
      // Three fingers down to two: measure the pinch afresh, or it jumps.
      if (g && pointers.current.size >= 2) gesture.current = { ...g, ...twoFingers() };
      return;
    }
    gesture.current = null;
    setMoving(false);
    if (e.type !== 'pointerup' || !g || g.moved || g.pinched) return;
    // A tap: zoom in where it landed, or back to the whole picture.
    if (viewRef.current.s > MIN_SCALE) {
      setView(FIT);
    } else {
      const m = measure(e.clientX, e.clientY);
      setView(zoomAt(FIT, TAP_SCALE, m.px, m.py, m.w, m.h));
    }
  };

  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    // Cmd / Ctrl + plus, minus, 0 stay the browser's page zoom.
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const { w, h } = measure();
    const keys: Record<string, () => void> = {
      '+': () => zoomBy(STEP),
      '=': () => zoomBy(STEP),
      '-': () => zoomBy(1 / STEP),
      _: () => zoomBy(1 / STEP),
      '0': fit,
      ArrowLeft: () => panBy(w * KEY_PAN, 0),
      ArrowRight: () => panBy(-w * KEY_PAN, 0),
      ArrowUp: () => panBy(0, h * KEY_PAN),
      ArrowDown: () => panBy(0, -h * KEY_PAN),
    };
    const act = keys[e.key];
    if (!act) return;
    e.preventDefault();
    act();
  };

  const zoomed = view.s > MIN_SCALE;
  const ease = moving || reducedMotion ? '' : 'transition-transform duration-150 ease-out';
  // A will-change layer isn't redrawn at its new scale (blurry at rest): only while moving.
  const layer = moving ? 'will-change-transform' : '';
  const cursor = !zoomed ? 'cursor-zoom-in' : moving ? 'cursor-grabbing' : 'cursor-grab';
  // aria-disabled, not disabled: a button that greys out while focused keeps
  // its focus (a disabled one drops it). Pressed at a limit, it does nothing.
  const btn =
    'min-h-[44px] min-w-[44px] aria-disabled:opacity-50 aria-disabled:cursor-default ' +
    'aria-disabled:hover:bg-transparent aria-disabled:hover:text-content-secondary';

  return (
    <div>
      <div
        ref={frameRef}
        tabIndex={0}
        role="group"
        aria-label={`${alt}: tap to zoom in, drag to look around; keys plus, minus, 0 and the arrows`}
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={onPointerEnd}
        onPointerCancel={onPointerEnd}
        // The frame's own capture only: the picture inside never holds one.
        onLostPointerCapture={(e) => e.target === e.currentTarget && onPointerEnd(e)}
        onKeyDown={onKeyDown}
        className={`isolate mx-auto w-fit max-w-full overflow-hidden rounded-lg touch-none select-none ${cursor} focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand/50`}
      >
        {/* eslint-disable-next-line @next/next/no-img-element -- blob: URL, next/image can't optimise it */}
        <img
          ref={imgRef}
          src={src}
          alt={alt}
          draggable={false}
          style={{ transform: `translate3d(${view.x}px, ${view.y}px, 0) scale(${view.s})` }}
          // No iOS long-press menu: it would cancel a drag that starts still (Save covers saving).
          className={`${className} mx-auto origin-center [-webkit-touch-callout:none] ${layer} ${ease}`}
        />
      </div>
      <div className="mt-3 flex items-center justify-center gap-2">
        <Button
          type="button"
          icon
          variant="ghost"
          size="md"
          onClick={() => zoomBy(1 / STEP)}
          aria-disabled={!zoomed}
          aria-label="Zoom out"
          className={btn}
        >
          <ZoomOut size={20} aria-hidden />
        </Button>
        <span className="min-w-[3.5rem] text-center text-sm tabular-nums text-content-secondary" aria-hidden>
          {pct(view.s)}
        </span>
        <Button
          type="button"
          icon
          variant="ghost"
          size="md"
          onClick={() => zoomBy(STEP)}
          aria-disabled={view.s >= MAX_SCALE}
          aria-label="Zoom in"
          className={btn}
        >
          <ZoomIn size={20} aria-hidden />
        </Button>
        <Button type="button" variant="ghost" size="md" onClick={fit} aria-disabled={!zoomed} className={btn}>
          Fit
        </Button>
        <span className="sr-only" aria-live="polite">
          {announced}
        </span>
      </div>
    </div>
  );
}
