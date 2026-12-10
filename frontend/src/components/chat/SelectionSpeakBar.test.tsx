import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import SelectionSpeakBar from './SelectionSpeakBar';
import MessageBubble from './MessageBubble';
import { SPEAK_UID_ATTR, RETRY_STATUSES } from '@/lib/speech-selection';
import type { SpeechStatus } from '@/lib/speech-queue';

function renderBar(text = 'right about here', extra: { selectionDisabled?: boolean; fromHereDisabled?: boolean } = {}) {
  const props = {
    text,
    ...extra,
    onPlaySelection: vi.fn(),
    onPlayFromHere: vi.fn(),
    onDismiss: vi.fn(),
    barRef: vi.fn(),
    onMouseDown: vi.fn(),
  };
  render(<SelectionSpeakBar {...props} />);
  return props;
}

describe('SelectionSpeakBar', () => {
  it('shows what will be read and wires each button', async () => {
    const props = renderBar();
    expect(screen.getByRole('group', { name: /highlighted text/i })).toBeInTheDocument();
    expect(screen.getByText('“right about here”')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: 'Play selection' }));
    expect(props.onPlaySelection).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole('button', { name: 'Play from here' }));
    expect(props.onPlayFromHere).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole('button', { name: /dismiss/i }));
    expect(props.onDismiss).toHaveBeenCalledWith(false); // a pointer click: no focus move
  });

  it('reports a keyboard dismiss (Enter on the button, or Escape) so focus can move', async () => {
    const props = renderBar();
    screen.getByRole('button', { name: /dismiss/i }).focus();
    await userEvent.keyboard('{Enter}');
    expect(props.onDismiss).toHaveBeenLastCalledWith(true);
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(props.onDismiss).toHaveBeenCalledTimes(2);
    expect(props.onDismiss).toHaveBeenLastCalledWith(true);
  });

  it('disables the buttons it is told to', () => {
    renderBar('x', { selectionDisabled: true, fromHereDisabled: false });
    expect(screen.getByRole('button', { name: 'Play selection' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Play from here' })).toBeEnabled();
  });

  it('never cuts an emoji in half in the preview', () => {
    renderBar(`${'a'.repeat(59)}🎉 and more text after it`);
    const preview = screen.getByText(/^“a+/);
    expect(preview.textContent).toContain('🎉');
    expect(preview.textContent).not.toMatch(/[\uD800-\uDBFF](?![\uDC00-\uDFFF])/);
  });

  it('shortens a long highlight in the preview but keeps it whole in the title', () => {
    const long = `${'word '.repeat(30)}end`;
    renderBar(long);
    const preview = screen.getByText(/^“word/);
    expect(preview.textContent!.length).toBeLessThan(70);
    expect(preview.textContent).toMatch(/…”$/);
    expect(preview.getAttribute('title')).toBe(long.replace(/\s+/g, ' ').trim());
  });

  it('hands its element to barRef and its mousedown to the selection hook', async () => {
    const props = renderBar();
    expect(props.barRef).toHaveBeenCalledWith(screen.getByRole('group'));
    await userEvent.click(screen.getByRole('button', { name: 'Play selection' }));
    expect(props.onMouseDown).toHaveBeenCalled();
  });
});

describe('MessageBubble speakId', () => {
  const textDiv = (content: string) => screen.getByText(content);

  it('marks a finished reply as speakable, with its text as one node', () => {
    render(<MessageBubble role="assistant" content="A finished reply." speakId="m9" />);
    const el = textDiv('A finished reply.');
    expect(el.getAttribute(SPEAK_UID_ATTR)).toBe('m9');
    expect(el.childNodes).toHaveLength(1);
  });

  it('does not mark a reply that is still streaming', () => {
    render(<MessageBubble role="assistant" content="Still arriving" isStreaming speakId="m9" />);
    expect(textDiv('Still arriving').hasAttribute(SPEAK_UID_ATTR)).toBe(false);
  });

  it('does not mark user turns or bubbles without a speakId', () => {
    render(<MessageBubble role="user" content="My question" speakId="m1" />);
    render(<MessageBubble role="assistant" content="An error placeholder" />);
    expect(textDiv('My question').hasAttribute(SPEAK_UID_ATTR)).toBe(false);
    expect(textDiv('An error placeholder').hasAttribute(SPEAK_UID_ATTR)).toBe(false);
  });
});

describe('MessageBubble retry notice', () => {
  const ALL: SpeechStatus[] = ['idle', 'loading', 'speaking', 'blocked', 'asleep', 'interrupted', 'error'];

  // replayText() repeats a played selection only for RETRY_STATUSES; the
  // bubble must offer its "tap to …" notice for exactly those statuses.
  it.each(ALL)('status %s: notice shown iff it is a retry status', (status) => {
    render(<MessageBubble role="assistant" content="A reply." speechStatus={status} onSpeak={() => {}} />);
    const notice = screen.queryByRole('button', { name: /tap to/i });
    expect(!!notice).toBe(RETRY_STATUSES.has(status));
  });
});
