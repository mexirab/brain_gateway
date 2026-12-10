import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { HoldTimerButton } from './HoldTimerButton';

const chime = vi.hoisted(() => vi.fn());
vi.mock('@/lib/workout-timer', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/workout-timer')>()),
  chime,
  primeChime: vi.fn(),
}));

describe('HoldTimerButton', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(1_000_000);
    chime.mockClear();
  });
  afterEach(() => vi.useRealTimers());

  it('names its set and starts on a tap', () => {
    const onStart = vi.fn();
    render(<HoldTimerButton setNumber={2} startedAt={null} target={30} onStart={onStart} onStop={vi.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: 'Start set 2 timer' }));
    expect(onStart).toHaveBeenCalledTimes(1);
  });

  it('says "target reached" (not only by colour) and chimes once', () => {
    render(<HoldTimerButton setNumber={1} startedAt={Date.now()} target={30} onStart={vi.fn()} onStop={vi.fn()} />);
    expect(screen.getByRole('button', { name: 'Stop set 1 timer' })).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(31_000));
    expect(screen.getByRole('button', { name: 'Stop set 1 timer, target reached' })).toBeInTheDocument();
    expect(screen.getByText('0:31')).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(5_000));
    expect(chime).toHaveBeenCalledTimes(1);
  });

  it('hands back the seconds held on stop', () => {
    const onStop = vi.fn();
    render(<HoldTimerButton setNumber={1} startedAt={Date.now()} target={30} onStart={vi.fn()} onStop={onStop} />);
    act(() => vi.advanceTimersByTime(42_400));
    fireEvent.click(screen.getByRole('button', { name: /Stop set 1 timer/ }));
    expect(onStop).toHaveBeenCalledWith(42);
  });
});
