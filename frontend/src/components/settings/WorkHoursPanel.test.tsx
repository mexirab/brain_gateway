import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import WorkHoursPanel from './WorkHoursPanel';

type Call = { url: string; method: string; body: unknown };

function mockFetch(responses: Array<{ status?: number; body: unknown }>) {
  const calls: Call[] = [];
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    calls.push({ url, method: init?.method ?? 'GET', body: init?.body ? JSON.parse(String(init.body)) : undefined });
    const r = responses.shift() ?? { status: 500, body: {} };
    return new Response(JSON.stringify(r.body), {
      status: r.status ?? 200,
      headers: { 'Content-Type': 'application/json' },
    });
  });
  vi.stubGlobal('fetch', fn);
  return calls;
}

const WEEKDAYS = { start: '09:00', end: '17:00', days: ['mon', 'tue', 'wed', 'thu', 'fri'] };

function saveButton() {
  return screen.getByRole('button', { name: /Save changes/ });
}

describe('WorkHoursPanel', () => {
  beforeEach(() => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('describes the saved window', async () => {
    mockFetch([{ body: WEEKDAYS }]);
    render(<WorkHoursPanel />);
    expect(await screen.findByText(/Work tasks come first 09:00–17:00 on Mon, Tue, Wed, Thu, Fri/)).toBeInTheDocument();
    expect(saveButton()).toBeDisabled();
  });

  it('start after end turns Save off and says why', async () => {
    mockFetch([{ body: WEEKDAYS }]);
    render(<WorkHoursPanel />);
    const start = await screen.findByLabelText('Work starts');
    fireEvent.change(start, { target: { value: '18:00' } });
    expect(screen.getByRole('alert')).toHaveTextContent(/start before they end/);
    expect(saveButton()).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Discard' })).toBeEnabled();
  });

  it('a cleared time asks for both times', async () => {
    mockFetch([{ body: WEEKDAYS }]);
    render(<WorkHoursPanel />);
    fireEvent.change(await screen.findByLabelText('Work ends'), { target: { value: '' } });
    expect(screen.getByRole('alert')).toHaveTextContent(/Pick both a start and an end time/);
    expect(saveButton()).toBeDisabled();
  });

  it('sends toggled days in calendar order', async () => {
    const calls = mockFetch([{ body: { ...WEEKDAYS, days: ['wed'] } }, { body: { ...WEEKDAYS, days: ['mon', 'wed'] } }]);
    render(<WorkHoursPanel />);
    fireEvent.click(await screen.findByRole('button', { name: 'Mon' }));
    fireEvent.click(saveButton());
    await waitFor(() => expect(calls).toHaveLength(2));
    expect(calls[1]).toEqual({
      url: '/api/proxy/api/config/work_hours',
      method: 'PUT',
      body: { start: '09:00', end: '17:00', days: ['mon', 'wed'] },
    });
    expect(await screen.findByText('Saved.')).toBeInTheDocument();
  });

  it('an empty days list saves and reads as never work time', async () => {
    const calls = mockFetch([{ body: { ...WEEKDAYS, days: ['mon'] } }, { body: { ...WEEKDAYS, days: [] } }]);
    render(<WorkHoursPanel />);
    fireEvent.click(await screen.findByRole('button', { name: 'Mon' }));
    expect(screen.getByText(/personal tasks always come first/)).toBeInTheDocument();
    fireEvent.click(saveButton());
    await waitFor(() => expect(calls).toHaveLength(2));
    expect((calls[1].body as { days: string[] }).days).toEqual([]);
  });

  it('a failed first load can be retried', async () => {
    mockFetch([{ status: 502, body: {} }, { body: WEEKDAYS }]);
    render(<WorkHoursPanel />);
    expect(await screen.findByRole('alert')).toHaveTextContent(/Couldn.t load work hours/);
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByLabelText('Work starts')).toHaveValue('09:00');
  });
});
