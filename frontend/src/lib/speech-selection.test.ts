import { describe, it, expect, beforeEach } from 'vitest';
import {
  readSpeakableSelection, wordStart, wordEnd, selectedWords, textFromSelection, replayText,
  RETRY_STATUSES, SPEAK_UID_ATTR,
} from './speech-selection';
import { segmentForSpeech } from './speech-text';
import type { SpeechStatus } from './speech-queue';

const REPLY = 'First sentence here. Second sentence follows, and then a third one.';

function bubble(uid: string | null, text: string): HTMLElement {
  const el = document.createElement('div');
  if (uid) el.setAttribute(SPEAK_UID_ATTR, uid);
  el.textContent = text;
  document.body.appendChild(el);
  return el;
}

function select(startNode: Node, startOffset: number, endNode: Node, endOffset: number): Selection {
  const range = document.createRange();
  range.setStart(startNode, startOffset);
  range.setEnd(endNode, endOffset);
  const sel = document.getSelection()!;
  sel.removeAllRanges();
  sel.addRange(range);
  return sel;
}

beforeEach(() => {
  document.body.innerHTML = '';
  document.getSelection()?.removeAllRanges();
});

describe('readSpeakableSelection', () => {
  it('returns the message id, the selected text and where it starts', () => {
    const text = bubble('m7', REPLY).firstChild!;
    const start = REPLY.indexOf('Second');
    const sel = select(text, start, text, start + 'Second sentence'.length);
    expect(readSpeakableSelection(sel)).toEqual({ uid: 'm7', text: 'Second sentence', offset: start });
  });

  it('is null with no selection or only a caret', () => {
    const text = bubble('m1', REPLY).firstChild!;
    expect(readSpeakableSelection(null)).toBeNull();
    expect(readSpeakableSelection(document.getSelection())).toBeNull();
    expect(readSpeakableSelection(select(text, 3, text, 3))).toBeNull();
  });

  it('is null for text outside a speakable bubble (user turns, headings)', () => {
    const text = bubble(null, 'What is on my calendar?').firstChild!;
    expect(readSpeakableSelection(select(text, 0, text, 7))).toBeNull();
  });

  it('is null when only whitespace is selected', () => {
    const text = bubble('m1', 'One.   Two.').firstChild!;
    expect(readSpeakableSelection(select(text, 4, text, 7))).toBeNull();
  });

  it('cuts a selection that runs into the next bubble at the end of the first', () => {
    const first = bubble('m1', REPLY).firstChild!;
    const second = bubble('m2', 'Another reply entirely.');
    const start = REPLY.indexOf('then');
    // A triple-click typically ends at offset 0 of the following element.
    const sel = select(first, start, second, 0);
    expect(readSpeakableSelection(sel)).toEqual({ uid: 'm1', text: REPLY.slice(start), offset: start });
  });

  it('counts a drag from a user turn into a reply as a selection in that reply', () => {
    const user = bubble(null, 'My question').firstChild!;
    const reply = bubble('m2', REPLY).firstChild!;
    expect(readSpeakableSelection(select(user, 3, reply, 5))).toEqual({ uid: 'm2', text: REPLY.slice(0, 5), offset: 0 });
  });

  it('counts a drag from the very end of one reply into the next as a selection in the next', () => {
    const first = bubble('m1', 'Short one.').firstChild!;
    const second = bubble('m2', REPLY).firstChild!;
    expect(readSpeakableSelection(select(first, 'Short one.'.length, second, 5)))
      .toEqual({ uid: 'm2', text: REPLY.slice(0, 5), offset: 0 });
  });

  it('works when the reply element itself is the range container (triple-click)', () => {
    const host = bubble('m4', REPLY);
    expect(readSpeakableSelection(select(host, 0, host, 1))).toEqual({ uid: 'm4', text: REPLY, offset: 0 });
  });

  it('counts offsets in UTF-16 units, matching string indices, across emoji and newlines', () => {
    const text = 'Plan 🎉🎉\nfor today: rest.';
    const node = bubble('m5', text).firstChild!;
    const at = text.indexOf('today');
    expect(readSpeakableSelection(select(node, at, node, at + 5))).toEqual({ uid: 'm5', text: 'today', offset: at });
  });
});

describe('word snapping', () => {
  it('backs up to the start of the word', () => {
    const at = REPLY.indexOf('ntence follows');
    expect(wordStart(REPLY, at)).toBe(REPLY.indexOf('sentence follows'));
    expect(textFromSelection(REPLY, at)).toBe('sentence follows, and then a third one.');
  });

  it('keeps an offset that already starts a word', () => {
    const at = REPLY.indexOf('Second');
    expect(wordStart(REPLY, at)).toBe(at);
  });

  it('works on the first word and clamps out-of-range offsets', () => {
    expect(wordStart(REPLY, 3)).toBe(0);
    expect(wordStart(REPLY, -5)).toBe(0);
    expect(textFromSelection('one two', 99)).toBe('');
  });

  it('does not pull in the previous word when the selection starts on a space', () => {
    const at = REPLY.indexOf(' Second');
    expect(wordStart(REPLY, at)).toBe(at);
  });

  it('wordEnd finishes a cut word but never pulls in the next one', () => {
    const cut = REPLY.indexOf('sentence follows') + 3; // "sen|tence"
    expect(REPLY.slice(0, wordEnd(REPLY, cut)).endsWith('sentence')).toBe(true);
    const afterSpace = REPLY.indexOf('follows'); // selection ended with the space before it
    expect(wordEnd(REPLY, afterSpace)).toBe(afterSpace);
    expect(wordEnd(REPLY, 0)).toBe(0);
    expect(wordEnd(REPLY, 999)).toBe(REPLY.length);
  });

  it('treats newlines as word breaks', () => {
    const text = 'Line one.\nLine two continues.';
    expect(textFromSelection(text, text.indexOf('ne two'))).toBe('Line two continues.');
  });
});

describe('selectedWords', () => {
  it('widens a mid-word drag to whole words', () => {
    const offset = REPLY.indexOf('cond sentence fol');
    expect(selectedWords(REPLY, { offset, text: 'cond sentence fol' })).toBe('Second sentence follows,');
  });

  it('keeps a whole-word selection (iOS long-press) as it is', () => {
    const offset = REPLY.indexOf('third one.');
    expect(selectedWords(REPLY, { offset, text: 'third one.' })).toBe('third one.');
  });

  it('keeps surrounding spaces from adding words', () => {
    const offset = REPLY.indexOf(' and then ');
    expect(selectedWords(REPLY, { offset, text: ' and then ' })).toBe(' and then ');
  });
});

describe('selections inside markup', () => {
  const CODE = 'Run this:\n```\nsudo systemctl restart foo\n```\nThen check the dashboard. It should be green.';

  it('Play from here inside a code block still speaks the prose after it', () => {
    const at = CODE.indexOf('restart');
    expect(segmentForSpeech(textFromSelection(CODE, at))).toEqual(['Then check the dashboard.', 'It should be green.']);
  });

  it('a selection only inside a code block cleans to nothing (the bar disables its button)', () => {
    const offset = CODE.indexOf('systemctl');
    expect(segmentForSpeech(selectedWords(CODE, { offset, text: 'systemctl' }))).toEqual([]);
  });

  it('a start after a closed code block is left alone', () => {
    const at = CODE.indexOf('Then');
    expect(textFromSelection(CODE, at)).toBe('Then check the dashboard. It should be green.');
  });

  it('a start inside a link label backs up to the link, so only the label is read', () => {
    const text = 'See [the docs](https://example.com/x) to explain it.';
    expect(segmentForSpeech(textFromSelection(text, text.indexOf('docs')))).toEqual(['the docs to explain it.']);
    expect(selectedWords(text, { offset: text.indexOf('docs'), text: 'docs' })).toBe('[the docs](https://example.com/x)');
  });

  it('a lone "[" earlier in the line does not move the start', () => {
    const text = 'Option [a] or b, then more words.';
    expect(textFromSelection(text, text.indexOf('then'))).toBe('then more words.');
  });
});

describe('replayText', () => {
  const ALL: SpeechStatus[] = ['idle', 'loading', 'speaking', 'blocked', 'asleep', 'interrupted', 'error'];
  const last = { key: 'm3', text: 'from the middle' };

  it.each([...RETRY_STATUSES])('after %s on that bubble, repeats what was asked for', (status) => {
    expect(replayText({ status, key: 'm3' }, last, 'm3', 'whole message')).toBe('from the middle');
  });

  it.each(ALL.filter((s) => !RETRY_STATUSES.has(s)))('after %s, plays the whole message', (status) => {
    expect(replayText({ status, key: 'm3' }, last, 'm3', 'whole message')).toBe('whole message');
  });

  it('plays the whole message when the failure or the last request belongs to another bubble', () => {
    expect(replayText({ status: 'error', key: 'm9' }, last, 'm3', 'whole message')).toBe('whole message');
    expect(replayText({ status: 'error', key: 'm3' }, { key: 'm9', text: 'x' }, 'm3', 'whole message')).toBe('whole message');
    expect(replayText({ status: 'error', key: 'm3' }, null, 'm3', 'whole message')).toBe('whole message');
  });
});
