import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import AfterFiveCard, { failureText, safeLink, showSpan } from './AfterFiveCard';
import type { EventScoutResponse } from '@/lib/types';

const mockUseEventScout = vi.fn();
const mockAction = vi.fn();

vi.mock('@/lib/hooks', () => ({
  useEventScout: () => mockUseEventScout(),
}));

vi.mock('@/lib/api', () => ({
  api: { eventScoutAction: (...args: unknown[]) => mockAction(...args) },
}));

function pick(n: number, extra: Record<string, string> = {}) {
  return {
    id: String(n).repeat(24).slice(0, 24),
    title: `Pick ${n}`,
    start: '2026-12-16T19:00:00-06:00',
    end: '2026-12-16T21:00:00-06:00',
    when: `Wed Dec 1${n}, 7 pm`,
    venue: `Venue ${n}`,
    price: '$20',
    url: `https://events.example.com/${n}`,
    ...extra,
  };
}

const ON: EventScoutResponse = {
  ok: true,
  enabled: true,
  calendar_ready: true,
  calendar_name: 'After 5',
  schedule: 'Sunday at 5 pm',
  problem: '',
  picks: [],
  playing: [],
};

function state(data: Partial<EventScoutResponse> | undefined, extra: Record<string, unknown> = {}) {
  return {
    data: data && { ...ON, ...data },
    error: undefined,
    isLoading: false,
    mutate: vi.fn(),
    ...extra,
  };
}

describe('AfterFiveCard', () => {
  beforeEach(() => {
    mockUseEventScout.mockReset();
    mockAction.mockReset();
  });

  it('renders nothing until the server says the scout is on: off, loading, or an error first', () => {
    for (const s of [
      state({ enabled: false, calendar_ready: false }),
      state(undefined, { isLoading: true }),
      state(undefined, { error: new Error('down') }),
      state({ enabled: false }, { error: new Error('a later poll failed') }),
    ]) {
      mockUseEventScout.mockReturnValue(s);
      const { container, unmount } = render(<AfterFiveCard />);
      expect(container).toBeEmptyDOMElement();
      unmount();
    }
  });

  it('lists picks with day, place, price and a safe hostname link', () => {
    mockUseEventScout.mockReturnValue(state({ picks: [pick(1)] }));
    render(<AfterFiveCard />);
    expect(screen.getByText('Wed Dec 11, 7 pm')).toBeInTheDocument();
    expect(screen.getByText('Pick 1')).toBeInTheDocument();
    expect(screen.getByText('Venue 1')).toBeInTheDocument();
    expect(screen.getByText('$20')).toBeInTheDocument();
    const link = screen.getByRole('link', { name: /events\.example\.com/ });
    expect(link).toHaveAttribute('href', 'https://events.example.com/1');
    expect(link).toHaveAttribute('target', '_blank');
    expect(link.getAttribute('rel')).toContain('noreferrer');
  });

  it('never renders a non-http link', () => {
    mockUseEventScout.mockReturnValue(state({ picks: [pick(1, { url: 'javascript:alert(1)' })] }));
    render(<AfterFiveCard />);
    expect(screen.queryByRole('link')).toBeNull();
  });

  it('shows three picks, the rest behind "Show more"', () => {
    mockUseEventScout.mockReturnValue(state({ picks: [1, 2, 3, 4, 5].map((n) => pick(n)) }));
    render(<AfterFiveCard />);
    expect(screen.getAllByRole('button', { name: /^Keep / })).toHaveLength(3);
    const more = screen.getByRole('button', { name: 'Show 2 more' });
    expect(more).toHaveAttribute('aria-expanded', 'false');
    fireEvent.click(more);
    expect(screen.getAllByRole('button', { name: /^Keep / })).toHaveLength(5);
    expect(screen.getByRole('button', { name: 'Show fewer' })).toHaveAttribute('aria-expanded', 'true');
  });

  it('keeps a pick: removes it only after the server confirms, says so, focuses the heading', async () => {
    const mutate = vi.fn();
    mockUseEventScout.mockReturnValue(state({ picks: [pick(1)] }, { mutate }));
    mockAction.mockResolvedValue({ ok: true, message: 'Kept: Pick 1. It’s on your Home calendar now.' });
    render(<AfterFiveCard />);
    fireEvent.click(screen.getByRole('button', { name: /Keep Pick 1/ }));
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('Kept: Pick 1'));
    expect(mockAction).toHaveBeenCalledWith(pick(1).id, 'keep');
    const updater = mutate.mock.calls[0][0] as (cur: EventScoutResponse) => EventScoutResponse;
    expect(updater({ ...ON, picks: [pick(1), pick(2)] }).picks.map((p) => p.id)).toEqual([pick(2).id]);
    expect(mutate.mock.calls[0][1]).toEqual({ revalidate: false });
    expect(screen.getByRole('heading', { name: /After 5/ })).toHaveFocus();
  });

  it('a failed action keeps the pick and shows why', async () => {
    const mutate = vi.fn();
    mockUseEventScout.mockReturnValue(state({ picks: [pick(1)] }, { mutate }));
    mockAction.mockResolvedValue({ ok: false, error: 'gone', message: 'That pick isn’t on the After 5 calendar any more.' });
    render(<AfterFiveCard />);
    fireEvent.click(screen.getByRole('button', { name: /Keep Pick 1/ }));
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('isn’t on the After 5 calendar'));
    expect(mutate).toHaveBeenCalledTimes(1); // only the revalidation, no local removal
    expect(mutate.mock.calls[0]).toEqual([]);
  });

  it('skip needs a second tap, and the first one times out', async () => {
    vi.useFakeTimers();
    try {
      mockUseEventScout.mockReturnValue(state({ picks: [pick(1)] }));
      mockAction.mockResolvedValue({ ok: true, message: 'Skipped: Pick 1.' });
      render(<AfterFiveCard />);
      fireEvent.click(screen.getByRole('button', { name: 'Skip Pick 1' }));
      expect(mockAction).not.toHaveBeenCalled();
      expect(screen.getByRole('button', { name: /Tap again to skip Pick 1/ })).toHaveTextContent('Skip?');
      act(() => {
        vi.advanceTimersByTime(4100);
      });
      expect(screen.getByRole('button', { name: 'Skip Pick 1' })).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Skip Pick 1' }));
      fireEvent.click(screen.getByRole('button', { name: /Tap again to skip Pick 1/ }));
      expect(mockAction).toHaveBeenCalledWith(pick(1).id, 'skip');
    } finally {
      vi.useRealTimers();
    }
  });

  it('explains a missing calendar by its configured name, and an empty week by the schedule', () => {
    mockUseEventScout.mockReturnValue(
      state({ calendar_ready: false, problem: 'no_calendar', calendar_name: 'Evenings' }),
    );
    const { unmount } = render(<AfterFiveCard />);
    expect(screen.getByText(/Create a calendar named “Evenings”/)).toBeInTheDocument();
    unmount();
    mockUseEventScout.mockReturnValue(state({ picks: [], schedule: 'Friday at 9 am' }));
    render(<AfterFiveCard />);
    expect(screen.getByText(/New ideas arrive Friday at 9 am/)).toBeInTheDocument();
  });

  it('shows an error with retry when the calendar can’t be read', () => {
    const mutate = vi.fn();
    mockUseEventScout.mockReturnValue(state({ calendar_ready: false, problem: 'calendar_error' }, { mutate }));
    render(<AfterFiveCard />);
    expect(screen.getByText('Couldn’t load your After 5 picks.')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(mutate).toHaveBeenCalled();
  });

  it('lists at most three shows playing this week', () => {
    const show = (n: number) => ({
      title: `Show ${n}`,
      venue: 'Main Hall',
      first: '2026-12-18',
      last: '2026-12-20',
      url: 'https://o.example.org/m',
    });
    mockUseEventScout.mockReturnValue(state({ playing: [1, 2, 3, 4].map(show) }));
    render(<AfterFiveCard />);
    expect(screen.getByText('Playing this week')).toBeInTheDocument();
    expect(screen.getByText('Show 3')).toBeInTheDocument();
    expect(screen.queryByText('Show 4')).toBeNull();
  });
});

describe('helpers', () => {
  it('safeLink accepts only http(s)', () => {
    expect(safeLink('https://e.example.com/x')).toEqual({ href: 'https://e.example.com/x', host: 'e.example.com' });
    expect(safeLink('javascript:alert(1)')).toBeNull();
    expect(safeLink('data:text/html,hi')).toBeNull();
    expect(safeLink('not a url')).toBeNull();
  });

  it('showSpan reads dates as local days', () => {
    expect(showSpan('2026-12-18', '2026-12-20')).toMatch(/^through Sun,? Dec 20$/);
    expect(showSpan('2026-12-21', '2026-12-21')).toBe('Mon');
    expect(showSpan('bad', '2026-12-21')).toBe('');
  });

  it('failureText prefers the server’s message and explains a read-only screen', () => {
    expect(failureText({ ok: false, message: 'That pick isn’t there.' })).toBe('That pick isn’t there.');
    expect(failureText({ ok: false, error: 'Not allowed for this screen' })).toBe('This screen is read-only.');
    expect(failureText({ ok: false, error: 'http_403' })).toBe('This screen is read-only.');
    expect(failureText({ ok: false, error: 'feature_off' })).toBe('The After 5 scout is turned off.');
    expect(failureText({ ok: false, error: 'http_504' })).toMatch(/try again/);
  });
});
