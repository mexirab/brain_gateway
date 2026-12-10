import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { startRest } from '@/lib/workout-timer';
import { DONE_VISIBLE_MS, OVERTIME_MAX_MS, RestTimer } from './RestTimer';

const chime = vi.hoisted(() => vi.fn());
vi.mock('@/lib/workout-timer', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/workout-timer')>()),
  chime,
}));

describe('RestTimer', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(1_000_000);
    chime.mockClear();
  });
  afterEach(() => vi.useRealTimers());

  it('counts down, chimes once at the end seen on screen, then hides itself', () => {
    const onChange = vi.fn();
    render(<RestTimer rest={startRest(30, 'Plank · set 2 · 30 s', Date.now())} onChange={onChange} />);
    expect(screen.getByText('0:30')).toBeInTheDocument();
    expect(screen.getByText('Next: Plank · set 2 · 30 s')).toBeInTheDocument();

    act(() => vi.advanceTimersByTime(30_250));
    expect(screen.getByText('Rest’s up — go!')).toBeInTheDocument();
    expect(chime).toHaveBeenCalledTimes(1);
    expect(onChange).not.toHaveBeenCalled();

    act(() => vi.advanceTimersByTime(DONE_VISIBLE_MS + 500));
    expect(chime).toHaveBeenCalledTimes(1);
    expect(onChange).toHaveBeenCalledWith(null);
  });

  it('a rest that ended while the phone was locked shows its overtime until OK, without a late chime', () => {
    const onChange = vi.fn();
    // Ended 2 minutes ago: the page is only now running again.
    render(<RestTimer rest={startRest(90, null, Date.now() - 210_000)} onChange={onChange} />);
    expect(screen.getByText('Rest’s up — go!')).toBeInTheDocument();
    expect(screen.getByText('+2:00')).toBeInTheDocument();
    expect(chime).not.toHaveBeenCalled();

    act(() => vi.advanceTimersByTime(DONE_VISIBLE_MS + 5_000));
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.getByText('+2:25')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'OK' }));
    expect(onChange).toHaveBeenCalledWith(null);
  });

  it('gives up on overtime after a while', () => {
    const onChange = vi.fn();
    render(<RestTimer rest={startRest(60, null, Date.now() - 120_000)} onChange={onChange} />);
    act(() => vi.advanceTimersByTime(OVERTIME_MAX_MS));
    expect(onChange).toHaveBeenCalledWith(null);
  });

  it('+15s and Skip change the rest', () => {
    const onChange = vi.fn();
    const rest = startRest(60, null, Date.now());
    render(<RestTimer rest={rest} onChange={onChange} />);
    fireEvent.click(screen.getByRole('button', { name: '15 seconds more rest' }));
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ endsAt: rest.endsAt + 15_000 }));
    fireEvent.click(screen.getByRole('button', { name: 'Skip' }));
    expect(onChange).toHaveBeenLastCalledWith(null);
  });
});
