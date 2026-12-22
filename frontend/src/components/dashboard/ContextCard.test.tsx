import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import ContextCard from './ContextCard';
import type { ContextUsage } from '@/lib/types';

const mockUse = vi.fn();
vi.mock('@/lib/hooks', () => ({ useContextUsage: () => mockUse() }));

const READING: ContextUsage = {
  ok: true,
  used_tokens: 16384,
  window_tokens: 65536,
  percent: 25,
  level: 'ok',
  warn_percent: 75,
  critical_percent: 90,
  is_voice: false,
  measured_at: '2026-01-05T15:00:00+00:00',
};

function show(over: Partial<ContextUsage> = {}) {
  mockUse.mockReturnValue({ data: { ...READING, ...over }, error: undefined, isLoading: false, mutate: vi.fn() });
  render(<ContextCard />);
}

beforeEach(() => mockUse.mockReset());

describe('ContextCard', () => {
  it('shows the percentage and token counts without a warning when there is room', () => {
    show();
    expect(screen.getByText('25%')).toBeInTheDocument();
    expect(screen.getByText('16,384 of 65,536 tokens')).toBeInTheDocument();
    expect(screen.getByRole('meter')).toHaveAttribute('aria-valuenow', '25');
    expect(screen.queryByText(/Start a new/)).toBeNull();
  });

  it('says to start a new chat soon, then now', () => {
    show({ percent: 80, level: 'warning' });
    expect(screen.getByText(/Start a new one soon/)).toBeInTheDocument();
    show({ percent: 93, level: 'critical' });
    expect(screen.getByText(/Start a new one before you go on/)).toBeInTheDocument();
  });

  it('caps the bar and says the chat was too long when a prompt was refused', () => {
    show({ percent: 107, level: 'critical' });
    expect(screen.getByText(/too long for Jess to answer/)).toBeInTheDocument();
    expect(screen.getByText('107%')).toBeInTheDocument();
    expect(screen.getByRole('meter')).toHaveAttribute('aria-valuenow', '100');
  });

  it('shows tokens only when the window size is unknown', () => {
    show({ window_tokens: null, percent: null, level: 'unknown' });
    expect(screen.getByText(/16,384 tokens/)).toBeInTheDocument();
    expect(screen.queryByRole('meter')).toBeNull();
  });

  it('explains an empty reading after a restart', () => {
    show({ used_tokens: null, percent: null, level: 'unknown', is_voice: null, measured_at: null });
    expect(screen.getByText(/No reading yet/)).toBeInTheDocument();
  });

  it('pulses only for a recent warning', () => {
    const pulsing = () => document.querySelector('[class*="animate-pulse"]');
    show({ percent: 95, level: 'critical' }); // READING is from an old date
    expect(pulsing()).toBeNull();
    show({ percent: 95, level: 'critical', measured_at: new Date().toISOString() });
    expect(pulsing()).not.toBeNull();
  });

  it('keeps the last reading but says so when a refresh fails', () => {
    mockUse.mockReturnValue({ data: READING, error: new Error('x'), isLoading: false, mutate: vi.fn() });
    render(<ContextCard />);
    expect(screen.getByText('25%')).toBeInTheDocument();
    expect(screen.getByText(/Showing the last reading/)).toBeInTheDocument();
  });

  it('offers a retry when the request failed', () => {
    mockUse.mockReturnValue({ data: undefined, error: new Error('x'), isLoading: false, mutate: vi.fn() });
    render(<ContextCard />);
    expect(screen.getByRole('button', { name: /try again/i })).toBeInTheDocument();
  });
});
