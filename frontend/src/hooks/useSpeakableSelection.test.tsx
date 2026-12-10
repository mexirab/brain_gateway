import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import useSpeakableSelection, { OUTSIDE_PRESS_MS } from './useSpeakableSelection';
import { SPEAK_UID_ATTR } from '@/lib/speech-selection';

const REPLY = 'The first part was spoken. The rest got cut off right about here.';

let replyText: Node;
let bar: HTMLElement;
let elsewhere: HTMLElement;

function highlight(word: string) {
  const start = REPLY.indexOf(word);
  const range = document.createRange();
  range.setStart(replyText, start);
  range.setEnd(replyText, start + word.length);
  const sel = document.getSelection()!;
  sel.removeAllRanges();
  sel.addRange(range);
  act(() => { document.dispatchEvent(new Event('selectionchange')); });
}

function dropHighlight() {
  document.getSelection()!.removeAllRanges();
  act(() => { document.dispatchEvent(new Event('selectionchange')); });
}

function pointer(type: string, el: HTMLElement, pointerType = 'touch') {
  const e = new Event(type, { bubbles: true });
  Object.defineProperty(e, 'pointerType', { value: pointerType });
  act(() => { el.dispatchEvent(e); });
}
const press = (el: HTMLElement, pointerType = 'touch') => pointer('pointerdown', el, pointerType);

beforeEach(() => {
  vi.useFakeTimers();
  document.body.innerHTML = '';
  const reply = document.createElement('div');
  reply.setAttribute(SPEAK_UID_ATTR, 'm3');
  reply.textContent = REPLY;
  replyText = reply.firstChild!;
  bar = document.createElement('div');
  bar.appendChild(document.createElement('button'));
  elsewhere = document.createElement('div');
  document.body.append(reply, bar, elsewhere);
});

afterEach(() => {
  document.getSelection()?.removeAllRanges();
  vi.useRealTimers();
});

function setup() {
  const hook = renderHook(() => useSpeakableSelection());
  act(() => hook.result.current.barRef(bar));
  return hook;
}

describe('useSpeakableSelection', () => {
  it('reports what is highlighted in a reply', () => {
    const { result } = setup();
    expect(result.current.selection).toBeNull();
    highlight('cut off');
    expect(result.current.selection).toEqual({ uid: 'm3', text: 'cut off', offset: REPLY.indexOf('cut off') });
  });

  it('goes away when a press elsewhere clears the highlight', () => {
    const { result } = setup();
    highlight('cut off');
    press(elsewhere);
    vi.advanceTimersByTime(100);
    dropHighlight();
    expect(result.current.selection).toBeNull();
  });

  it('survives a press on the bar clearing the highlight (iOS), so the click still plays', () => {
    const { result } = setup();
    highlight('cut off');
    press(elsewhere); // the long-press that made the selection
    vi.advanceTimersByTime(300);
    press(bar.firstChild as HTMLElement);
    dropHighlight();
    expect(result.current.selection?.text).toBe('cut off');
  });

  it('survives the highlight vanishing with no press at all (tap swallowed by iOS)', () => {
    const { result } = setup();
    highlight('cut off');
    dropHighlight();
    expect(result.current.selection?.text).toBe('cut off');
  });

  it('does not treat an old outside press as the reason the highlight went', () => {
    const { result } = setup();
    press(elsewhere);
    highlight('cut off');
    vi.advanceTimersByTime(OUTSIDE_PRESS_MS + 50);
    dropHighlight();
    expect(result.current.selection?.text).toBe('cut off');
  });

  it('follows a new highlight in the same reply', () => {
    const { result } = setup();
    highlight('cut off');
    highlight('first part');
    expect(result.current.selection?.offset).toBe(REPLY.indexOf('first part'));
  });

  it('clear() forgets the selection and removes the highlight', () => {
    const { result } = setup();
    highlight('cut off');
    act(() => result.current.clear());
    expect(result.current.selection).toBeNull();
    expect(document.getSelection()!.rangeCount).toBe(0);
  });

  it('stops a mousedown on the bar from clearing the highlight (desktop)', () => {
    const { result } = setup();
    const e = { preventDefault: vi.fn() };
    result.current.onBarMouseDown(e);
    expect(e.preventDefault).toHaveBeenCalled();
  });

  it('a later outside press after a bar press clears it again', () => {
    const { result } = setup();
    highlight('cut off');
    press(bar.firstChild as HTMLElement);
    vi.advanceTimersByTime(200);
    press(elsewhere);
    dropHighlight();
    expect(result.current.selection).toBeNull();
  });

  it('a tap elsewhere once the highlight is already gone closes it (iOS, after playing)', () => {
    const { result } = setup();
    highlight('cut off');
    press(bar.firstChild as HTMLElement);
    dropHighlight(); // iOS used the bar tap to clear the highlight
    expect(result.current.selection?.text).toBe('cut off');
    vi.advanceTimersByTime(5000);
    press(elsewhere);
    pointer('pointerup', elsewhere);
    expect(result.current.selection).toBeNull();
  });

  it('a scroll elsewhere (pointercancel) keeps it', () => {
    const { result } = setup();
    highlight('cut off');
    dropHighlight();
    vi.advanceTimersByTime(5000);
    press(elsewhere);
    pointer('pointercancel', elsewhere);
    expect(result.current.selection?.text).toBe('cut off');
  });

  it('presses on the bar itself never close it', () => {
    const { result } = setup();
    highlight('cut off');
    dropHighlight();
    press(bar.firstChild as HTMLElement);
    pointer('pointerup', bar.firstChild as HTMLElement);
    expect(result.current.selection?.text).toBe('cut off');
  });

  it('a mouse drag shows the selection only when the button is released', () => {
    const { result } = setup();
    press(elsewhere, 'mouse');
    highlight('cut');
    highlight('cut off');
    expect(result.current.selection).toBeNull();
    pointer('pointerup', elsewhere, 'mouse');
    expect(result.current.selection?.text).toBe('cut off');
  });

  it('a mouse click elsewhere closes it', () => {
    const { result } = setup();
    highlight('cut off');
    press(elsewhere, 'mouse');
    dropHighlight(); // a real mousedown clears the highlight; jsdom doesn't
    pointer('pointerup', elsewhere, 'mouse');
    expect(result.current.selection).toBeNull();
  });

  it('removes exactly the listeners it added on unmount', () => {
    const add = vi.spyOn(document, 'addEventListener');
    const remove = vi.spyOn(document, 'removeEventListener');
    const { unmount } = setup();
    const added = add.mock.calls.filter((c) => ['pointerdown', 'pointerup', 'pointercancel', 'selectionchange'].includes(c[0] as string));
    unmount();
    expect(added).toHaveLength(4);
    const capture = (o: unknown) => (typeof o === 'boolean' ? o : !!(o as { capture?: boolean } | undefined)?.capture);
    for (const [type, fn, opts] of added) {
      expect(remove.mock.calls.some((c) => c[0] === type && c[1] === fn && capture(c[2]) === capture(opts))).toBe(true);
    }
    add.mockRestore();
    remove.mockRestore();
  });
});
