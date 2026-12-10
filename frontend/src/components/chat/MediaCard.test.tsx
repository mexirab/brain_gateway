import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import MediaCard from './MediaCard';
import type { InboxItem } from '@/lib/types';

const mediaBlob = vi.hoisted(() => vi.fn<(id: string, signal?: AbortSignal) => Promise<Blob | null>>());
vi.mock('@/lib/api', () => ({ api: { mediaBlob } }));

const item: InboxItem = {
  id: 'a'.repeat(32),
  kind: 'media',
  ref: 'b'.repeat(32),
  text: 'Your picture is ready',
  created_at: '2026-12-04T10:00:00',
};

let coarsePointer = false;
let reducedMotion = false;
const realCreate = URL.createObjectURL;
const realRevoke = URL.revokeObjectURL;

function renderCard(overrides: Partial<InboxItem> = {}, onDismiss = vi.fn()) {
  const utils = render(
    <MediaCard item={{ ...item, ...overrides }} timeLabel="10:00 AM" disabled={false} btn="btn" onDismiss={onDismiss} />,
  );
  return { onDismiss, ...utils };
}

beforeEach(() => {
  mediaBlob.mockReset();
  coarsePointer = false;
  reducedMotion = false;
  URL.createObjectURL = vi.fn(() => 'blob:media-1');
  URL.revokeObjectURL = vi.fn();
  window.matchMedia = vi.fn((query: string) => ({
    matches: query.includes('pointer: coarse') ? coarsePointer : query.includes('reduced-motion') && reducedMotion,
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

describe('MediaCard', () => {
  it('loads the picture by the card ref, shows a thumbnail, and dismisses', async () => {
    mediaBlob.mockResolvedValue(new Blob(['png'], { type: 'image/png' }));
    const { onDismiss } = renderCard();

    expect(mediaBlob).toHaveBeenCalledWith(item.ref, expect.any(AbortSignal));
    const thumb = await screen.findByRole('button', { name: 'Open your picture full size' });
    expect(thumb.querySelector('img')?.getAttribute('src')).toBe('blob:media-1');

    fireEvent.click(screen.getByRole('button', { name: /got it/i }));
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });

  it('Save downloads on a desktop', async () => {
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      expect(this.download).toBe('jess-bbbbbbbb.png');
      expect(this.href).toBe('blob:media-1');
    });
    mediaBlob.mockResolvedValue(new Blob(['png'], { type: 'image/png' }));
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: /save/i }));
    expect(click).toHaveBeenCalledTimes(1);
  });

  it('Save opens the share sheet on a phone (Save Image → Photos)', async () => {
    coarsePointer = true;
    const share = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { canShare: () => true, share });
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click');
    mediaBlob.mockResolvedValue(new Blob(['mp4'], { type: 'video/mp4' }));
    renderCard({ text: 'Your video is ready' });

    fireEvent.click(await screen.findByRole('button', { name: /save/i }));
    await waitFor(() => expect(share).toHaveBeenCalledTimes(1));
    const file = share.mock.calls[0][0].files[0] as File;
    expect(file.name).toBe('jess-bbbbbbbb.mp4');
    expect(file.type).toBe('video/mp4');
    expect(click).not.toHaveBeenCalled();
  });

  it('plays a video full size in the dialog, with Save there too', async () => {
    mediaBlob.mockResolvedValue(new Blob(['mp4'], { type: 'video/mp4' }));
    renderCard({ text: 'Your video is ready' });

    fireEvent.click(await screen.findByRole('button', { name: 'Open your video full size' }));
    const dialog = screen.getByRole('dialog', { name: 'Your video' });
    const video = dialog.querySelector('video') as HTMLVideoElement;
    expect(video.getAttribute('src')).toBe('blob:media-1');
    expect(video.tabIndex).toBe(0);
    expect(video.autoplay).toBe(true);
    expect(dialog.querySelector('button')).toBeTruthy();
    expect(screen.getAllByRole('button', { name: /save/i })).toHaveLength(2);
  });

  it('opens a picture full size with the zoom controls', async () => {
    mediaBlob.mockResolvedValue(new Blob(['png'], { type: 'image/png' }));
    renderCard();

    fireEvent.click(await screen.findByRole('button', { name: 'Open your picture full size' }));
    const dialog = screen.getByRole('dialog', { name: 'Your picture' });
    expect(dialog.querySelector('img')?.getAttribute('src')).toBe('blob:media-1');
    fireEvent.click(screen.getByRole('button', { name: 'Zoom in' }));
    expect(screen.getByText('150%')).toBeTruthy();
    expect(screen.getAllByRole('button', { name: /save/i })).toHaveLength(2);
  });

  it('does not autoplay with reduced motion', async () => {
    reducedMotion = true;
    mediaBlob.mockResolvedValue(new Blob(['mp4'], { type: 'video/mp4' }));
    renderCard({ text: 'Your video is ready' });

    fireEvent.click(await screen.findByRole('button', { name: 'Open your video full size' }));
    await waitFor(() => expect((screen.getByRole('dialog').querySelector('video') as HTMLVideoElement).autoplay).toBe(false));
  });

  it('offers Try again after a failed load', async () => {
    mediaBlob.mockRejectedValueOnce(new Error('API 502')).mockResolvedValue(new Blob(['png'], { type: 'image/png' }));
    renderCard();

    expect(await screen.findByText(/couldn’t load it/i)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /save/i })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /try again/i }));
    expect(await screen.findByRole('button', { name: 'Open your picture full size' })).toBeTruthy();
    expect(mediaBlob).toHaveBeenCalledTimes(2);
  });

  it('says so when the file is gone, and still lets the card be dismissed', async () => {
    mediaBlob.mockResolvedValue(null);
    const { onDismiss } = renderCard();

    expect(await screen.findByText(/no longer available/i)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /try again/i })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /got it/i }));
    expect(onDismiss).toHaveBeenCalled();
  });

  it('refuses a type it does not know (no blob URL made, no retry)', async () => {
    mediaBlob.mockResolvedValue(new Blob(['<svg/>'], { type: 'image/svg+xml' }));
    renderCard();

    expect(await screen.findByText(/can’t be shown here/i)).toBeTruthy();
    expect(URL.createObjectURL).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: /try again/i })).toBeNull();
  });

  it('aborts the fetch and frees the blob URL when the card goes away', async () => {
    mediaBlob.mockResolvedValue(new Blob(['png'], { type: 'image/png' }));
    const { unmount } = renderCard();
    await screen.findByRole('button', { name: 'Open your picture full size' });
    const signal = mediaBlob.mock.calls[0][1] as AbortSignal;
    unmount();
    expect(signal.aborted).toBe(true);
    await waitFor(() => expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:media-1'));
  });
});
