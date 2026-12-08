/**
 * "Play selection" / "Play from here" on chat replies: which reply the user
 * has highlighted, what they highlighted, and where in the reply it starts.
 *
 * A bubble opts in by carrying `data-speak-uid` on the element that holds its
 * text as one plain text node (MessageBubble renders `{content}` with
 * whitespace-pre-wrap), so a character count inside that element is an index
 * into the message content.
 */

import type { SpeechState, SpeechStatus } from './speech-queue';

export const SPEAK_UID_ATTR = 'data-speak-uid';

export interface SpeakableSelection {
  /** The message (DisplayMessage.uid) the selection starts in. */
  uid: string;
  /** Selected text, cut at the end of that message. */
  text: string;
  /** Index into the message content where the selection starts. */
  offset: number;
}

function speakableHost(node: Node | null): HTMLElement | null {
  const el = node && (node.nodeType === Node.ELEMENT_NODE ? (node as Element) : node.parentElement);
  return el?.closest<HTMLElement>(`[${SPEAK_UID_ATTR}]`) ?? null;
}

/** The part of `range` inside `host`, as {text, offset}, or null if that part is blank. */
function partIn(host: HTMLElement, range: Range): { text: string; offset: number } | null {
  const part = range.cloneRange();
  if (!host.contains(range.startContainer)) part.setStart(host, 0);
  if (!host.contains(range.endContainer)) part.setEnd(host, host.childNodes.length);
  const text = part.toString();
  if (!text.trim()) return null;
  const before = host.ownerDocument.createRange();
  before.setStart(host, 0);
  before.setEnd(part.startContainer, part.startOffset);
  return { text, offset: before.toString().length };
}

/**
 * The highlighted part of one speakable reply, or null. A selection that runs
 * past the end of its first reply (a triple-click often ends at the start of
 * the next element) is cut at that reply's end. One that starts just outside
 * a reply (at the very end of the previous one, or between bubbles) and runs
 * into it counts as a selection in the reply it ends in.
 */
export function readSpeakableSelection(sel: Selection | null): SpeakableSelection | null {
  if (!sel || sel.rangeCount === 0 || sel.isCollapsed) return null;
  const range = sel.getRangeAt(0);
  for (const host of [speakableHost(range.startContainer), speakableHost(range.endContainer)]) {
    const uid = host?.getAttribute(SPEAK_UID_ATTR);
    const part = host && uid ? partIn(host, range) : null;
    if (part) return { uid: uid!, ...part };
  }
  return null;
}

const clamp = (text: string, i: number) => Math.max(0, Math.min(i, text.length));
const isSpace = (ch: string | undefined) => ch !== undefined && /\s/.test(ch);

/**
 * Back up to the start of the word `offset` is inside (a mouse drag rarely
 * starts exactly on one). An offset on whitespace or already at a word's
 * start stays put.
 */
export function wordStart(text: string, offset: number): number {
  let i = clamp(text, offset);
  if (i >= text.length || isSpace(text[i])) return i;
  while (i > 0 && !isSpace(text[i - 1])) i -= 1;
  return i;
}

/** Move on to the end of the word `end` cuts through; an end after whitespace or at a word's end stays put. */
export function wordEnd(text: string, end: number): number {
  let i = clamp(text, end);
  if (i === 0 || isSpace(text[i - 1])) return i;
  while (i < text.length && !isSpace(text[i])) i += 1;
  return i;
}

/**
 * Text starting inside a ``` block would hand speech a closing fence with no
 * opening one, which the speech cleaner reads as an unclosed block and drops
 * everything after it. Put the opening fence back.
 */
function withOpenFence(content: string, start: number, text: string): string {
  const fences = content.slice(0, start).match(/```/g)?.length ?? 0;
  return fences % 2 === 1 ? `\`\`\`\n${text}` : text;
}

/**
 * Where speech starts for a selection at `offset`: the start of its word, or
 * of the markdown link label it is inside ("[the docs](url)"), so the speech
 * cleaner still sees a whole link and reads only its label.
 */
function speechStart(content: string, offset: number): number {
  const start = wordStart(content, offset);
  const open = content.lastIndexOf('[', start - 1);
  const insideLabel = open >= 0 && open < start
    && !/[\]\n]/.test(content.slice(open, start))
    && /^[^\]\n]*\]\(/.test(content.slice(start));
  return insideLabel ? open : start;
}

/** The highlighted text widened to whole words: what "Play selection" reads. */
export function selectedWords(content: string, sel: Pick<SpeakableSelection, 'offset' | 'text'>): string {
  const start = speechStart(content, sel.offset);
  return withOpenFence(content, start, content.slice(start, wordEnd(content, sel.offset + sel.text.length)));
}

/** Message text from the start of the word the selection begins in, to the end: what "Play from here" reads. */
export function textFromSelection(content: string, offset: number): string {
  const start = speechStart(content, offset);
  return withOpenFence(content, start, content.slice(start));
}

/** Speech outcomes a bubble offers to retry ("tap to retry / replay"). */
export const RETRY_STATUSES: ReadonlySet<SpeechStatus> = new Set<SpeechStatus>(['blocked', 'asleep', 'interrupted', 'error']);

/**
 * What a tap on a bubble's speak button plays. After a failed or paused
 * attempt on THAT bubble it repeats what was asked for (a played selection
 * stays a selection); otherwise the whole message.
 */
export function replayText(
  speech: SpeechState,
  last: { key: string; text: string } | null,
  uid: string,
  content: string,
): string {
  const retry = speech.key === uid && RETRY_STATUSES.has(speech.status) && last?.key === uid;
  return retry && last ? last.text : content;
}
