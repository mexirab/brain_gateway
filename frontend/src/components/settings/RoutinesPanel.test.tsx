import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import type { Routine, RoutinesPayload, Weekday } from '@/lib/settings-api';

const getRoutines = vi.fn<() => Promise<RoutinesPayload>>();
vi.mock('@/lib/settings-api', () => ({
  settingsApi: { getRoutines: () => getRoutines(), updateRoutines: vi.fn() },
}));

import RoutinesPanel from './RoutinesPanel';

function routine(name: string, days: Weekday[]): Routine {
  return {
    display_name: name,
    trigger: { time: '07:00', days },
    speaker: '',
    nudge_delay_minutes: 10,
    nudge_max: 3,
    auto_skip: false,
    steps: [{ id: 'step_a', label: 'Step A', est_minutes: 5, skippable: true }],
  };
}

describe('RoutinesPanel active days', () => {
  beforeEach(() => getRoutines.mockReset());

  it('says a routine with no days selected is off, and marks its tab', async () => {
    getRoutines.mockResolvedValue({
      routines: { morning: routine('Morning', []), evening: routine('Evening', ['mon']) },
    });
    render(<RoutinesPanel />);
    expect(await screen.findByText(/this routine is off/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Morning (off)' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Evening$/ })).toBeInTheDocument();
  });

  it('deselecting the last day says it turns off on save, not that it is off', async () => {
    getRoutines.mockResolvedValue({ routines: { morning: routine('Morning', ['mon']) } });
    render(<RoutinesPanel />);
    const mon = await screen.findByRole('button', { name: 'Mon' });
    expect(screen.getByText(/on the selected days/i)).toBeInTheDocument();
    fireEvent.click(mon);
    expect(mon).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByText(/turns off when you save/i)).toBeInTheDocument();
    expect(screen.queryByText(/this routine is off/i)).not.toBeInTheDocument();
  });
});
