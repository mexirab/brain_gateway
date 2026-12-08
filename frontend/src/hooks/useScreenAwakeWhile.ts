'use client';

import { useEffect } from 'react';

interface WakeLockSentinelLike {
  readonly released?: boolean;
  release: () => Promise<void>;
  addEventListener?: (type: 'release', cb: () => void) => void;
}

type WakeLockLike = { request: (type: 'screen') => Promise<WakeLockSentinelLike> };

/**
 * Upper bound on one hold. A full-budget reply runs ~2.3 min (slower with the
 * soothing style); a playback that hangs without ending must not keep the
 * screen on until the battery runs out.
 */
export const SCREEN_AWAKE_MAX_MS = 5 * 60_000;

/**
 * Hold a screen wake lock (Safari 16.4+) while `active` is true, so a long
 * spoken reply isn't cut off by the phone's auto-lock (iOS pauses the audio
 * element when the screen locks). The browser drops the lock whenever the page
 * is hidden; it is taken again when the page is visible and still active.
 * No-op where the API is missing; a refusal is logged (error name only) and
 * the screen may lock as before.
 */
export default function useScreenAwakeWhile(active: boolean): void {
  useEffect(() => {
    if (!active || typeof navigator === 'undefined') return;
    const wl = (navigator as unknown as { wakeLock?: WakeLockLike }).wakeLock;
    if (!wl) return;

    let lock: WakeLockSentinelLike | null = null;
    let pending = false;
    let done = false;

    const held = () => lock !== null && lock.released !== true;

    const acquire = () => {
      if (done || pending || held()) return;
      if (document.visibilityState !== 'visible') return;
      pending = true;
      let req: Promise<WakeLockSentinelLike>;
      try {
        req = wl.request('screen');
      } catch (err) {
        pending = false;
        console.warn('[wake] screen lock refused:', err instanceof Error ? err.name : 'unknown');
        return;
      }
      req.then(
        (sentinel) => {
          pending = false;
          if (done) {
            sentinel.release().catch(() => {});
            return;
          }
          lock = sentinel;
          // For browsers without `released`: forget the lock once the UA drops it.
          sentinel.addEventListener?.('release', () => { if (lock === sentinel) lock = null; });
        },
        (err: unknown) => {
          pending = false;
          console.warn('[wake] screen lock refused:', err instanceof Error ? err.name : 'unknown');
        },
      );
    };

    const release = () => {
      done = true;
      document.removeEventListener('visibilitychange', onVisibility);
      lock?.release().catch(() => {});
      lock = null;
    };

    const onVisibility = () => { if (document.visibilityState === 'visible') acquire(); };

    acquire();
    document.addEventListener('visibilitychange', onVisibility);
    const cap = setTimeout(release, SCREEN_AWAKE_MAX_MS);
    return () => {
      clearTimeout(cap);
      release();
    };
  }, [active]);
}
