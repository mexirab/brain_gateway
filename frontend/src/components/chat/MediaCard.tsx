'use client';

import { useEffect, useState } from 'react';
import { Check, Download, Film, ImageIcon, Play, RotateCw } from 'lucide-react';
import { api } from '@/lib/api';
import { Modal } from '@/components/ui/Modal';
import { Skeleton } from '@/components/ui/Skeleton';
import { ZoomableImage } from '@/components/ui/ZoomableImage';
import { useReducedMotion } from '@/hooks/useReducedMotion';
import type { InboxItem } from '@/lib/types';

type Loaded = { url: string; blob: Blob; video: boolean; ext: string };
// error = network / HTTP failure (retryable); bad_type = a file we won't show.
type State = 'loading' | 'error' | 'bad_type' | 'gone' | Loaded;

const EXT: Record<string, string> = {
  'image/png': 'png',
  'image/jpeg': 'jpg',
  'image/webp': 'webp',
  'video/mp4': 'mp4',
  'video/webm': 'webm',
};

interface Props {
  item: InboxItem;
  timeLabel: string;
  disabled: boolean;
  btn: string;
  onDismiss: () => void;
}

/** Save: on a phone the share sheet ("Save Image" / "Save Video" puts it in
 *  Photos; a blob download in the home-screen app can strand the user on a
 *  full-screen view with no back button). Elsewhere a plain download. */
async function save(loaded: Loaded, name: string): Promise<void> {
  const file = new File([loaded.blob], name, { type: loaded.blob.type });
  const touch = typeof window !== 'undefined' && window.matchMedia?.('(pointer: coarse)').matches;
  if (touch && navigator.canShare?.({ files: [file] })) {
    try {
      await navigator.share({ files: [file] });
    } catch {
      // Cancelled share sheet (AbortError) or a refusal: nothing to do.
    }
    return;
  }
  const a = document.createElement('a');
  a.href = loaded.url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
}

/**
 * A picture or short video Jess made (make_media → inbox kind `media`, ref =
 * media id). Loads the file once as a Blob (api.mediaBlob: one whole-file
 * fetch, so iOS plays the mp4 from a blob: URL without range requests through
 * the proxy) and shows a thumbnail; tapping it opens it full size, where a
 * picture can be zoomed (ZoomableImage). Save keeps it (the card itself clears
 * after a day or on "Got it"); the original also stays on the ComfyUI box.
 */
export default function MediaCard({ item, timeLabel, disabled, btn, onDismiss }: Props) {
  const [state, setState] = useState<State>('loading');
  const [attempt, setAttempt] = useState(0);
  const [open, setOpen] = useState(false);
  const reducedMotion = useReducedMotion();

  useEffect(() => {
    let url: string | null = null;
    let cancelled = false;
    const controller = new AbortController();
    setState('loading');
    api
      .mediaBlob(item.ref, controller.signal)
      .then((blob) => {
        if (cancelled) return;
        if (blob === null) {
          setState('gone');
          return;
        }
        const ext = EXT[blob.type];
        if (!ext) {
          setState('bad_type');
          return;
        }
        url = URL.createObjectURL(blob);
        setState({ url, blob, video: blob.type.startsWith('video/'), ext });
      })
      .catch(() => {
        if (!cancelled) setState('error');
      });
    return () => {
      cancelled = true;
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [item.ref, attempt]);

  const loaded = typeof state === 'object' ? state : null;
  const video = loaded?.video ?? /\bvideo\b/i.test(item.text);
  const Icon = video ? Film : ImageIcon;
  const label = video ? 'Your video' : 'Your picture';
  const fileName = loaded ? `jess-${item.ref.slice(0, 8)}.${loaded.ext}` : '';
  const saveButton = loaded && (
    <button
      type="button"
      onClick={() => void save(loaded, fileName)}
      className={`${btn} text-content-secondary hover:text-content-primary`}
    >
      <Download size={16} aria-hidden />
      Save
    </button>
  );

  return (
    <div className="rounded-xl border border-brand/30 bg-brand/10 px-3 py-2">
      <div className="flex items-start gap-3">
        {loaded ? (
          <button
            type="button"
            onClick={() => setOpen(true)}
            aria-label={`Open ${label.toLowerCase()} full size`}
            className="relative h-16 w-16 shrink-0 rounded-lg overflow-hidden bg-black/20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand/50"
          >
            {loaded.video ? (
              <>
                <video
                  src={loaded.url}
                  muted
                  playsInline
                  preload="metadata"
                  // Seek a little so iOS paints a first frame instead of a blank box.
                  onLoadedMetadata={(e) => {
                    e.currentTarget.currentTime = 0.1;
                  }}
                  className="h-full w-full object-cover"
                />
                <Play size={20} className="absolute inset-0 m-auto text-white drop-shadow" aria-hidden />
              </>
            ) : (
              // eslint-disable-next-line @next/next/no-img-element -- blob: URL, next/image can't optimize it
              <img src={loaded.url} alt="" className="h-full w-full object-cover" />
            )}
          </button>
        ) : state === 'loading' ? (
          <>
            <Skeleton className="h-16 w-16 shrink-0" />
            <span className="sr-only">Loading…</span>
          </>
        ) : (
          <Icon size={18} className="text-brand shrink-0 mt-0.5" aria-hidden />
        )}
        <div className="flex-1 min-w-0">
          <p className="text-sm text-content-primary break-words">{item.text}</p>
          <span className="block mt-1 text-xs text-content-muted">{timeLabel}</span>
          {loaded && <span className="block text-xs text-content-muted">Save it to keep it; this card clears after a day.</span>}
          {state === 'gone' && <p className="mt-1 text-xs text-content-muted">It’s no longer available.</p>}
          {state === 'bad_type' && <p className="mt-1 text-xs text-content-muted">This file can’t be shown here.</p>}
          {state === 'error' && <p className="mt-1 text-xs text-content-muted">Couldn’t load it right now.</p>}
        </div>
      </div>
      <div className="flex items-center justify-end gap-1.5 mt-1">
        {state === 'error' && (
          <button
            type="button"
            onClick={() => setAttempt((n) => n + 1)}
            className={`${btn} text-content-secondary hover:text-content-primary`}
          >
            <RotateCw size={16} aria-hidden />
            Try again
          </button>
        )}
        {saveButton}
        <button
          type="button"
          onClick={onDismiss}
          disabled={disabled}
          className={`${btn} bg-surface-overlay/40 text-content-secondary hover:text-content-primary`}
        >
          <Check size={16} aria-hidden />
          Got it
        </button>
      </div>
      {loaded && (
        <Modal open={open} onClose={() => setOpen(false)} title={label} size="wide" footer={saveButton}>
          {loaded.video ? (
            <video
              src={loaded.url}
              controls
              autoPlay={!reducedMotion}
              muted
              loop
              playsInline
              // Focusable, so the modal's focus trap reaches the controls.
              tabIndex={0}
              aria-label={label}
              className="mx-auto block w-auto max-w-full max-h-[calc(100dvh-12rem)] rounded-lg bg-black"
            />
          ) : (
            // Room for the zoom buttons under it, so the dialog doesn't scroll.
            <ZoomableImage
              src={loaded.url}
              alt={label}
              className="block w-auto max-w-full max-h-[calc(100dvh-16.5rem)] object-contain"
            />
          )}
        </Modal>
      )}
    </div>
  );
}
