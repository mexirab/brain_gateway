'use client';

import { useEffect, useRef, useState } from 'react';
import { Check, Download, Music, RotateCw } from 'lucide-react';
import { api } from '@/lib/api';
import { onSpeechClip } from '@/lib/speech-clip-bus';
import { Skeleton } from '@/components/ui/Skeleton';
import type { InboxItem } from '@/lib/types';

type Loaded = { url: string; blob: Blob };
// error = network / HTTP failure (retryable); bad_type = a file we won't play.
type State = 'loading' | 'error' | 'bad_type' | 'gone' | Loaded;

// Songs already fetched this page session, by music id: coming back to /chat
// doesn't download the mp3 again (a few MB over cellular). Dropped on "Got it".
const fetched = new Map<string, Blob>();

interface Props {
  item: InboxItem;
  timeLabel: string;
  disabled: boolean;
  btn: string;
  onDismiss: () => void;
}

/** Save: on a phone the share sheet ("Save to Files" keeps the mp3; a blob
 *  download in the home-screen app can strand the user on a full-screen
 *  player with no back button). Elsewhere a plain download. */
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
 * A song Jess made (make_music → inbox kind `music`, ref = music id). Loads
 * the mp3 once as a Blob (api.musicBlob: one whole-file fetch, so the player
 * seeks without range requests through the proxy) and plays it inline. One
 * page sound at a time: a song pauses when Jess starts speaking a reply or
 * another song starts. Save keeps it (the card itself clears after a day or
 * on "Got it"); Jess's copy goes after MUSIC_KEEP_DAYS.
 */
export default function SongCard({ item, timeLabel, disabled, btn, onDismiss }: Props) {
  const [state, setState] = useState<State>('loading');
  const [attempt, setAttempt] = useState(0);
  const [unplayable, setUnplayable] = useState(false);
  const audioRef = useRef<HTMLAudioElement>(null);

  useEffect(() => {
    let url: string | null = null;
    let cancelled = false;
    const controller = new AbortController();
    const show = (blob: Blob) => {
      url = URL.createObjectURL(blob);
      setState({ url, blob });
    };
    setUnplayable(false);
    const cached = fetched.get(item.ref);
    if (cached) {
      show(cached);
    } else {
      setState('loading');
      api
        .musicBlob(item.ref, controller.signal)
        .then((blob) => {
          if (cancelled) return;
          if (blob === null) {
            setState('gone');
            return;
          }
          if (blob.type !== 'audio/mpeg') {
            setState('bad_type');
            return;
          }
          fetched.set(item.ref, blob);
          show(blob);
        })
        .catch(() => {
          if (!cancelled) setState('error');
        });
    }
    return () => {
      cancelled = true;
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [item.ref, attempt]);

  // Jess's spoken reply goes over the song otherwise.
  useEffect(() => onSpeechClip(() => audioRef.current?.pause()), []);

  const loaded = typeof state === 'object' ? state : null;
  const fileName = `jess-song-${item.ref.slice(0, 8)}.mp3`;

  return (
    <div className="rounded-xl border border-brand/30 bg-brand/10 px-3 py-2">
      <div className="flex items-start gap-3">
        <Music size={18} className="text-brand shrink-0 mt-0.5" aria-hidden />
        <div className="flex-1 min-w-0">
          <p className="text-sm text-content-primary break-words">{item.text}</p>
          <span className="block mt-1 text-xs text-content-muted">
            {timeLabel}
            {loaded && !unplayable && ' · Save it to keep it; this card clears after a day.'}
          </span>
          {unplayable && (
            <p className="mt-1 text-xs text-content-muted">This song can’t be played here. Save it to listen elsewhere.</p>
          )}
          {state === 'gone' && <p className="mt-1 text-xs text-content-muted">It’s no longer available.</p>}
          {state === 'bad_type' && <p className="mt-1 text-xs text-content-muted">This file can’t be played here.</p>}
          {state === 'error' && <p className="mt-1 text-xs text-content-muted">Couldn’t load it right now.</p>}
        </div>
      </div>
      {loaded && !unplayable && (
        <audio
          ref={audioRef}
          src={loaded.url}
          controls
          preload="metadata"
          data-jess-song=""
          aria-label={timeLabel ? `Your song from ${timeLabel}` : 'Your song'}
          onPlay={(e) => {
            document.querySelectorAll<HTMLAudioElement>('audio[data-jess-song]').forEach((a) => {
              if (a !== e.currentTarget) a.pause();
            });
          }}
          onError={() => setUnplayable(true)}
          className="mt-2 block w-full"
        />
      )}
      {state === 'loading' && (
        <>
          <Skeleton className="mt-2 h-[54px] w-full" />
          <span className="sr-only">Loading…</span>
        </>
      )}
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
        {loaded && (
          <button
            type="button"
            onClick={() => void save(loaded, fileName)}
            className={`${btn} text-content-secondary hover:text-content-primary`}
          >
            <Download size={16} aria-hidden />
            Save
          </button>
        )}
        <button
          type="button"
          onClick={() => {
            fetched.delete(item.ref);
            onDismiss();
          }}
          disabled={disabled}
          className={`${btn} bg-surface-overlay/40 text-content-secondary hover:text-content-primary`}
        >
          <Check size={16} aria-hidden />
          Got it
        </button>
      </div>
    </div>
  );
}
