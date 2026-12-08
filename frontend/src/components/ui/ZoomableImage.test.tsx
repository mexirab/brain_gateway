import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { ZoomableImage, clampView, zoomAt } from './ZoomableImage';

// The picture is 400 × 300 at scale 1, and its frame starts at (0, 0) and has
// the same size, so its centre is (200, 150).
const W = 400;
const H = 300;

function renderImage() {
  render(<ZoomableImage src="blob:pic" alt="Your picture" />);
  const frame = screen.getByRole('group', { name: /your picture/i });
  const img = screen.getByRole('img', { name: 'Your picture' }) as HTMLImageElement;
  frame.getBoundingClientRect = () => ({ left: 0, top: 0, width: W, height: H, right: W, bottom: H, x: 0, y: 0, toJSON: () => ({}) });
  Object.defineProperty(img, 'offsetWidth', { configurable: true, value: W });
  Object.defineProperty(img, 'offsetHeight', { configurable: true, value: H });
  return { frame, img };
}

const pct = () => screen.getByText(/^\d+%$/).textContent;

function tap(frame: HTMLElement, x: number, y: number, pointerId = 1) {
  fireEvent.pointerDown(frame, { pointerId, clientX: x, clientY: y, button: 0, pointerType: 'mouse' });
  fireEvent.pointerUp(frame, { pointerId, clientX: x, clientY: y, button: 0, pointerType: 'mouse' });
}

beforeEach(() => {
  window.matchMedia = vi.fn((query: string) => ({
    matches: false,
    media: query,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  })) as unknown as typeof window.matchMedia;
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('zoom maths', () => {
  it('keeps the point under the finger still', () => {
    // A point 100 px right of centre stays 100 px right of centre at 2×.
    const v = zoomAt({ s: 1, x: 0, y: 0 }, 2, 100, 0, W, H);
    expect(v).toEqual({ s: 2, x: -100, y: 0 });
    expect(v.x + v.s * ((100 - 0) / 1)).toBe(100);
  });

  it('never pans past the picture edge and snaps back to fit at 1×', () => {
    expect(clampView({ s: 2, x: 999, y: -999 }, W, H)).toEqual({ s: 2, x: 200, y: -150 });
    expect(clampView({ s: 0.5, x: 50, y: 50 }, W, H)).toEqual({ s: 1, x: 0, y: 0 });
    expect(clampView({ s: 9, x: 0, y: 0 }, W, H).s).toBe(5);
  });
});

describe('ZoomableImage', () => {
  it('starts fitted, with only zoom in on offer', () => {
    renderImage();
    expect(pct()).toBe('100%');
    expect(screen.getByRole('button', { name: 'Zoom in' }).getAttribute('aria-disabled')).toBe('false');
    expect(screen.getByRole('button', { name: 'Zoom out' }).getAttribute('aria-disabled')).toBe('true');
    expect(screen.getByRole('button', { name: 'Fit' }).getAttribute('aria-disabled')).toBe('true');
  });

  it('zooms with the magnifier buttons up to 5× and back with Fit', () => {
    const { img } = renderImage();
    const zoomIn = screen.getByRole('button', { name: 'Zoom in' });
    fireEvent.click(zoomIn);
    expect(pct()).toBe('150%');
    expect(img.style.transform).toContain('scale(1.5)');
    for (let i = 0; i < 6; i++) fireEvent.click(zoomIn);
    expect(pct()).toBe('500%');
    expect(zoomIn.getAttribute('aria-disabled')).toBe('true');
    fireEvent.click(zoomIn); // at the limit: nothing changes, focus stays
    expect(pct()).toBe('500%');
    fireEvent.click(screen.getByRole('button', { name: 'Zoom out' }));
    expect(pct()).toBe('333%');
    expect(screen.getByText('Zoom 333%')).toBeTruthy(); // what a screen reader hears
    fireEvent.click(screen.getByRole('button', { name: 'Fit' }));
    expect(pct()).toBe('100%');
    expect(img.style.transform).toBe('translate3d(0px, 0px, 0) scale(1)');
  });

  it('zooms in where a tap lands, and a second tap fits it again', () => {
    const { frame, img } = renderImage();
    tap(frame, 300, 150); // 100 px right of centre
    expect(pct()).toBe('250%');
    expect(img.style.transform).toBe('translate3d(-150px, 0px, 0) scale(2.5)');
    tap(frame, 300, 150);
    expect(pct()).toBe('100%');
  });

  it('drags to look around when zoomed, within the edges, without counting as a tap', () => {
    const { frame, img } = renderImage();
    fireEvent.click(screen.getByRole('button', { name: 'Zoom in' })); // 1.5×: pan ±100 x, ±75 y
    fireEvent.pointerDown(frame, { pointerId: 1, clientX: 200, clientY: 150, button: 0, pointerType: 'touch' });
    fireEvent.pointerMove(frame, { pointerId: 1, clientX: 240, clientY: 170, pointerType: 'touch' });
    expect(img.style.transform).toBe('translate3d(40px, 20px, 0) scale(1.5)');
    fireEvent.pointerMove(frame, { pointerId: 1, clientX: 600, clientY: 170, pointerType: 'touch' });
    expect(img.style.transform).toBe('translate3d(100px, 20px, 0) scale(1.5)');
    fireEvent.pointerUp(frame, { pointerId: 1, clientX: 600, clientY: 170, pointerType: 'touch' });
    expect(pct()).toBe('150%'); // a drag is not a tap
  });

  it('does nothing on a drag at 1×', () => {
    const { frame, img } = renderImage();
    fireEvent.pointerDown(frame, { pointerId: 1, clientX: 200, clientY: 150, button: 0, pointerType: 'touch' });
    fireEvent.pointerMove(frame, { pointerId: 1, clientX: 260, clientY: 150, pointerType: 'touch' });
    fireEvent.pointerUp(frame, { pointerId: 1, clientX: 260, clientY: 150, pointerType: 'touch' });
    expect(pct()).toBe('100%');
    expect(img.style.transform).toBe('translate3d(0px, 0px, 0) scale(1)');
  });

  it('pinches to zoom about the fingers, and a pinch is not a tap', () => {
    const { frame } = renderImage();
    fireEvent.pointerDown(frame, { pointerId: 1, clientX: 150, clientY: 150, pointerType: 'touch' });
    fireEvent.pointerDown(frame, { pointerId: 2, clientX: 250, clientY: 150, pointerType: 'touch' });
    fireEvent.pointerMove(frame, { pointerId: 2, clientX: 350, clientY: 150, pointerType: 'touch' });
    // Fingers 100 → 200 px apart: 2×.
    expect(pct()).toBe('200%');
    fireEvent.pointerUp(frame, { pointerId: 2, clientX: 350, clientY: 150, pointerType: 'touch' });
    fireEvent.pointerUp(frame, { pointerId: 1, clientX: 150, clientY: 150, pointerType: 'touch' });
    expect(pct()).toBe('200%');
  });

  it('zooms with a pinch on the trackpad or ctrl + wheel; a plain wheel pans only once zoomed', () => {
    const { frame, img } = renderImage();
    const plain = new WheelEvent('wheel', { deltaY: 40, bubbles: true, cancelable: true });
    frame.dispatchEvent(plain);
    expect(plain.defaultPrevented).toBe(false); // at 1× the dialog scrolls
    expect(pct()).toBe('100%');
    fireEvent.wheel(frame, { deltaY: -200, ctrlKey: true, clientX: 200, clientY: 150 });
    expect(pct()).toBe('165%'); // one notch, capped
    fireEvent.wheel(frame, { deltaX: 10, deltaY: 20 });
    expect(img.style.transform).toBe('translate3d(-10px, -20px, 0) scale(1.6487212707001282)');
  });

  it('zooms and pans with the keyboard, leaving Cmd/Ctrl + plus to the browser', () => {
    const { frame } = renderImage();
    fireEvent.keyDown(frame, { key: '+', ctrlKey: true });
    fireEvent.keyDown(frame, { key: '+', metaKey: true });
    expect(pct()).toBe('100%');
    fireEvent.keyDown(frame, { key: '0' });
    expect(pct()).toBe('100%');
    fireEvent.keyDown(frame, { key: '+' });
    expect(pct()).toBe('150%');
    fireEvent.keyDown(frame, { key: 'ArrowRight' });
    expect((screen.getByRole('img', { name: 'Your picture' }) as HTMLImageElement).style.transform).toBe(
      'translate3d(-40px, 0px, 0) scale(1.5)',
    );
    fireEvent.keyDown(frame, { key: '-' });
    expect(pct()).toBe('100%');
  });

  it('follows both fingers when they move in the same frame (as on a real phone)', () => {
    const { frame } = renderImage();
    const touch = (type: string, id: number, x: number) => {
      const e = new MouseEvent(type, { bubbles: true, clientX: x, clientY: 150, button: 0 });
      Object.defineProperty(e, 'pointerId', { value: id });
      Object.defineProperty(e, 'pointerType', { value: 'touch' });
      return e;
    };
    act(() => frame.dispatchEvent(touch('pointerdown', 1, 150)));
    act(() => frame.dispatchEvent(touch('pointerdown', 2, 250)));
    for (let i = 1; i <= 5; i++) {
      act(() => {
        frame.dispatchEvent(touch('pointermove', 1, 150 - 10 * i));
        frame.dispatchEvent(touch('pointermove', 2, 250 + 10 * i));
      });
    }
    expect(pct()).toBe('200%'); // fingers 100 → 200 px apart
  });

  it('lets a fingertip drift a little and still count as a tap', () => {
    const { frame } = renderImage();
    fireEvent.pointerDown(frame, { pointerId: 1, clientX: 300, clientY: 150, button: 0, pointerType: 'touch' });
    fireEvent.pointerMove(frame, { pointerId: 1, clientX: 308, clientY: 150, pointerType: 'touch' });
    fireEvent.pointerUp(frame, { pointerId: 1, clientX: 308, clientY: 150, pointerType: 'touch' });
    expect(pct()).toBe('250%');
  });

  it('forgets a pointer whose capture is lost, so the next touch is not a pinch', () => {
    const { frame } = renderImage();
    fireEvent.pointerDown(frame, { pointerId: 1, clientX: 100, clientY: 150, button: 0, pointerType: 'touch' });
    fireEvent.lostPointerCapture(frame, { pointerId: 1 });
    tap(frame, 300, 150, 2);
    expect(pct()).toBe('250%');
  });

  it('follows a Safari trackpad pinch step by step, but never while a finger is down', () => {
    const { frame } = renderImage();
    const gesture = (type: string, scale: number) => {
      const e = new Event(type, { bubbles: true, cancelable: true });
      Object.assign(e, { scale, clientX: 200, clientY: 150 });
      act(() => {
        frame.dispatchEvent(e);
      });
      return e;
    };
    gesture('gesturestart', 1);
    expect(gesture('gesturechange', 2).defaultPrevented).toBe(true);
    expect(pct()).toBe('200%');
    gesture('gesturechange', 3); // 3 / 2 = 1.5× more
    expect(pct()).toBe('300%');
    // iOS sends gesture events for a two-finger touch too: the pointers drive that pinch.
    fireEvent.pointerDown(frame, { pointerId: 1, clientX: 150, clientY: 150, pointerType: 'touch' });
    gesture('gesturestart', 1);
    expect(gesture('gesturechange', 2).defaultPrevented).toBe(false);
    expect(pct()).toBe('300%');
  });

  it('ends a mouse drag whose button came up unheard', () => {
    const { frame, img } = renderImage();
    fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }));
    fireEvent.pointerDown(frame, { pointerId: 1, clientX: 200, clientY: 150, button: 0, buttons: 1, pointerType: 'mouse' });
    fireEvent.pointerMove(frame, { pointerId: 1, clientX: 240, clientY: 150, buttons: 1, pointerType: 'mouse' });
    expect(img.style.transform).toBe('translate3d(40px, 0px, 0) scale(1.5)');
    fireEvent.pointerMove(frame, { pointerId: 1, clientX: 200, clientY: 150, buttons: 0, pointerType: 'mouse' });
    fireEvent.pointerMove(frame, { pointerId: 1, clientX: 160, clientY: 150, buttons: 0, pointerType: 'mouse' });
    expect(img.style.transform).toBe('translate3d(40px, 0px, 0) scale(1.5)');
  });

  it('ignores a right click and a ctrl + click', () => {
    const { frame } = renderImage();
    fireEvent.pointerDown(frame, { pointerId: 3, clientX: 300, clientY: 150, button: 0, ctrlKey: true, pointerType: 'mouse' });
    fireEvent.pointerUp(frame, { pointerId: 3, clientX: 300, clientY: 150, button: 0, ctrlKey: true, pointerType: 'mouse' });
    expect(pct()).toBe('100%');
  });

  it('ignores a right click', () => {
    const { frame } = renderImage();
    fireEvent.pointerDown(frame, { pointerId: 1, clientX: 300, clientY: 150, button: 2, pointerType: 'mouse' });
    fireEvent.pointerUp(frame, { pointerId: 1, clientX: 300, clientY: 150, button: 2, pointerType: 'mouse' });
    expect(pct()).toBe('100%');
  });
});
