import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import useScreenAwakeWhile, { SCREEN_AWAKE_MAX_MS } from './useScreenAwakeWhile';

type Sentinel = { released: boolean; release: ReturnType<typeof vi.fn> };

function makeSentinel(): Sentinel {
  const s: Sentinel = { released: false, release: vi.fn() };
  s.release.mockImplementation(() => { s.released = true; return Promise.resolve(); });
  return s;
}

let visibility: DocumentVisibilityState = 'visible';
let sentinels: Sentinel[] = [];
let request: ReturnType<typeof vi.fn>;

const flush = () => act(async () => { await Promise.resolve(); await Promise.resolve(); });

function setVisibility(v: DocumentVisibilityState) {
  visibility = v;
  document.dispatchEvent(new Event('visibilitychange'));
}

beforeEach(() => {
  visibility = 'visible';
  sentinels = [];
  request = vi.fn(() => { const s = makeSentinel(); sentinels.push(s); return Promise.resolve(s); });
  Object.defineProperty(navigator, 'wakeLock', { value: { request }, configurable: true });
  Object.defineProperty(document, 'visibilityState', { get: () => visibility, configurable: true });
});

afterEach(() => {
  delete (navigator as unknown as { wakeLock?: unknown }).wakeLock;
  delete (document as unknown as { visibilityState?: unknown }).visibilityState;
});

describe('useScreenAwakeWhile', () => {
  it('takes no lock while inactive', async () => {
    renderHook(() => useScreenAwakeWhile(false));
    await flush();
    expect(request).not.toHaveBeenCalled();
  });

  it('holds a screen lock while active and releases it when inactive', async () => {
    const hook = renderHook(({ on }) => useScreenAwakeWhile(on), { initialProps: { on: true } });
    await flush();
    expect(request).toHaveBeenCalledTimes(1);
    expect(request).toHaveBeenCalledWith('screen');
    hook.rerender({ on: false });
    expect(sentinels[0].release).toHaveBeenCalledTimes(1);
  });

  it('releases on unmount', async () => {
    const hook = renderHook(() => useScreenAwakeWhile(true));
    await flush();
    hook.unmount();
    expect(sentinels[0].release).toHaveBeenCalledTimes(1);
  });

  it('releases a lock that arrives after it went inactive', async () => {
    let resolve!: (s: Sentinel) => void;
    request.mockImplementationOnce(() => new Promise<Sentinel>((r) => { resolve = r; }));
    const hook = renderHook(({ on }) => useScreenAwakeWhile(on), { initialProps: { on: true } });
    hook.rerender({ on: false });
    const late = makeSentinel();
    resolve(late);
    await flush();
    expect(late.release).toHaveBeenCalledTimes(1);
  });

  it('takes the lock again when the page comes back, and not while hidden', async () => {
    renderHook(() => useScreenAwakeWhile(true));
    await flush();
    sentinels[0].released = true; // the browser drops it when the page is hidden
    act(() => setVisibility('hidden'));
    await flush();
    expect(request).toHaveBeenCalledTimes(1);
    act(() => setVisibility('visible'));
    await flush();
    expect(request).toHaveBeenCalledTimes(2);
  });

  it('does not stack requests while one is pending or held', async () => {
    renderHook(() => useScreenAwakeWhile(true));
    act(() => setVisibility('visible')); // request still pending
    await flush();
    act(() => setVisibility('visible')); // lock held and not released
    await flush();
    expect(request).toHaveBeenCalledTimes(1);
  });

  it('lets go after the time cap even if still active', async () => {
    vi.useFakeTimers();
    try {
      renderHook(() => useScreenAwakeWhile(true));
      await flush();
      expect(sentinels[0].release).not.toHaveBeenCalled();
      act(() => { vi.advanceTimersByTime(SCREEN_AWAKE_MAX_MS); });
      expect(sentinels[0].release).toHaveBeenCalledTimes(1);
      act(() => setVisibility('visible')); // no new lock after the cap
      await flush();
      expect(request).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('retakes the lock after a release event on browsers without `released`', async () => {
    const listeners: Array<() => void> = [];
    request.mockImplementationOnce(() => Promise.resolve({
      release: vi.fn(() => Promise.resolve()),
      addEventListener: (_t: string, cb: () => void) => { listeners.push(cb); },
    }));
    renderHook(() => useScreenAwakeWhile(true));
    await flush();
    act(() => setVisibility('hidden'));
    listeners.forEach((cb) => cb()); // the UA dropped it
    act(() => setVisibility('visible'));
    await flush();
    expect(request).toHaveBeenCalledTimes(2);
  });

  it('is a no-op when the API is missing or refused', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    delete (navigator as unknown as { wakeLock?: unknown }).wakeLock;
    const a = renderHook(() => useScreenAwakeWhile(true));
    await flush();
    a.unmount();
    Object.defineProperty(navigator, 'wakeLock', {
      value: { request: vi.fn(() => Promise.reject(new Error('NotAllowedError'))) },
      configurable: true,
    });
    const b = renderHook(() => useScreenAwakeWhile(true));
    await flush();
    expect(warn).toHaveBeenCalledWith('[wake] screen lock refused:', 'Error');
    expect(() => b.unmount()).not.toThrow();
    warn.mockRestore();
  });
});
