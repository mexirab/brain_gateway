import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import SongCard from './SongCard';
import { emitSpeechClip } from '@/lib/speech-clip-bus';
import type { InboxItem } from '@/lib/types';

const musicBlob = vi.hoisted(() => vi.fn<(id: string, signal?: AbortSignal) => Promise<Blob | null>>());
vi.mock('@/lib/api', () => ({ api: { musicBlob } }));

let refSeq = 0;
const realCreate = URL.createObjectURL;
const realRevoke = URL.revokeObjectURL;
let coarsePointer = false;

/** A fresh music id per test: SongCard keeps fetched songs for the page session. */
function newItem(): InboxItem {
  refSeq += 1;
  return {
    id: `inbox-${refSeq}`,
    kind: 'music',
    ref: refSeq.toString(16).padStart(32, '0'),
    text: 'Your song is ready',
    created_at: new Date().toISOString(),
  };
}

function renderCard(item = newItem(), onDismiss = vi.fn()) {
  const utils = render(<SongCard item={item} timeLabel="9:00 AM" disabled={false} btn="btn" onDismiss={onDismiss} />);
  return { item, onDismiss, ...utils };
}

const mp3 = () => new Blob(['ID3'], { type: 'audio/mpeg' });

beforeEach(() => {
  musicBlob.mockReset();
  coarsePointer = false;
  URL.createObjectURL = vi.fn(() => 'blob:song');
  URL.revokeObjectURL = vi.fn();
  window.matchMedia = vi.fn((query: string) => ({
    matches: query.includes('pointer: coarse') && coarsePointer,
    media: query,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  })) as unknown as typeof window.matchMedia;
});

afterEach(() => {
  cleanup(); // unmount (revokes blob URLs) before the stubs go away
  URL.createObjectURL = realCreate;
  URL.revokeObjectURL = realRevoke;
  vi.restoreAllMocks();
});

describe('SongCard', () => {
  it('plays an mp3 inline and offers Save', async () => {
    musicBlob.mockResolvedValue(mp3());
    const { item } = renderCard();
    const player = await screen.findByLabelText('Your song from 9:00 AM');
    expect(player.tagName).toBe('AUDIO');
    expect(player).toHaveAttribute('src', 'blob:song');
    expect(screen.getByRole('button', { name: /save/i })).toBeInTheDocument();
    expect(musicBlob).toHaveBeenCalledWith(item.ref, expect.any(AbortSignal));
  });

  it('refuses a file that is not an mp3', async () => {
    musicBlob.mockResolvedValue(new Blob(['<html>'], { type: 'text/html' }));
    renderCard();
    expect(await screen.findByText(/file can’t be played here/)).toBeInTheDocument();
    expect(screen.queryByLabelText(/your song/i)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /save/i })).not.toBeInTheDocument();
    expect(URL.createObjectURL).not.toHaveBeenCalled();
  });

  it('says it is gone on a 404', async () => {
    musicBlob.mockResolvedValue(null);
    renderCard();
    expect(await screen.findByText(/no longer available/)).toBeInTheDocument();
  });

  it('retries after a load error', async () => {
    musicBlob.mockRejectedValueOnce(new Error('API 502'));
    musicBlob.mockResolvedValueOnce(mp3());
    renderCard();
    fireEvent.click(await screen.findByRole('button', { name: /try again/i }));
    await waitFor(() => expect(screen.getByLabelText(/your song/i)).toBeInTheDocument());
    expect(musicBlob).toHaveBeenCalledTimes(2);
  });

  it('a song the browser cannot decode keeps Save and says so', async () => {
    musicBlob.mockResolvedValue(mp3());
    renderCard();
    fireEvent.error(await screen.findByLabelText(/your song/i));
    expect(screen.getByText(/can’t be played here\. Save it/)).toBeInTheDocument();
    expect(screen.queryByLabelText(/your song/i)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /save/i })).toBeInTheDocument();
  });

  it('aborts the fetch and frees the blob URL when the card goes away', async () => {
    musicBlob.mockResolvedValue(mp3());
    const { unmount } = renderCard();
    await screen.findByLabelText(/your song/i);
    const signal = musicBlob.mock.calls[0][1] as AbortSignal;
    unmount();
    expect(signal.aborted).toBe(true);
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:song');
  });

  it('a remount reuses the fetched song; Got it forgets it', async () => {
    musicBlob.mockResolvedValue(mp3());
    const first = renderCard();
    await screen.findByLabelText(/your song/i);
    first.unmount();
    const again = renderCard(first.item);
    await screen.findByLabelText(/your song/i);
    expect(musicBlob).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: /got it/i }));
    expect(again.onDismiss).toHaveBeenCalledOnce();
    again.unmount();
    renderCard(first.item);
    await screen.findByLabelText(/your song/i);
    expect(musicBlob).toHaveBeenCalledTimes(2);
  });

  it('pauses when Jess starts speaking or another song starts', async () => {
    musicBlob.mockResolvedValue(mp3());
    renderCard();
    renderCard();
    const [a, b] = (await screen.findAllByLabelText(/your song/i)) as HTMLAudioElement[];
    const pauseA = vi.spyOn(a, 'pause').mockImplementation(() => {});
    const pauseB = vi.spyOn(b, 'pause').mockImplementation(() => {});
    fireEvent.play(b);
    expect(pauseA).toHaveBeenCalledOnce();
    expect(pauseB).not.toHaveBeenCalled();
    emitSpeechClip(new Blob(), document.createElement('audio'));
    expect(pauseA).toHaveBeenCalledTimes(2);
    expect(pauseB).toHaveBeenCalledOnce();
  });

  it('Save uses the share sheet on a phone and a download elsewhere', async () => {
    musicBlob.mockResolvedValue(mp3());
    const share = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { canShare: () => true, share });
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    renderCard();
    const saveButton = await screen.findByRole('button', { name: /save/i });

    fireEvent.click(saveButton);
    await waitFor(() => expect(click).toHaveBeenCalledOnce());
    expect(share).not.toHaveBeenCalled();

    coarsePointer = true;
    fireEvent.click(saveButton);
    await waitFor(() => expect(share).toHaveBeenCalledOnce());
    const file = share.mock.calls[0][0].files[0] as File;
    expect(file.name).toMatch(/^jess-song-[0-9a-f]{8}\.mp3$/);
    expect(file.type).toBe('audio/mpeg');
  });
});
