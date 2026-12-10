import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import VacationPanel from './VacationPanel';

type Call = { url: string; method: string; body: unknown };

function mockFetch(responses: Array<{ status?: number; body: unknown }>) {
  const calls: Call[] = [];
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    calls.push({ url, method: init?.method ?? 'GET', body: init?.body ? JSON.parse(String(init.body)) : undefined });
    const r = responses.shift() ?? { status: 500, body: {} };
    const status = r.status ?? 200;
    return new Response(JSON.stringify(r.body), { status, headers: { 'Content-Type': 'application/json' } });
  });
  vi.stubGlobal('fetch', fn);
  return calls;
}

describe('VacationPanel', () => {
  beforeEach(() => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('shows the switch off when vacation mode is off', async () => {
    mockFetch([{ body: { enabled: false, since: null } }]);
    render(<VacationPanel />);
    const sw = await screen.findByRole('switch', { name: 'Vacation mode' });
    expect(sw).toHaveAttribute('aria-checked', 'false');
    expect(sw).toHaveTextContent('Off');
  });

  it('a failed first load shows the error and Retry brings the switch back', async () => {
    mockFetch([{ status: 502, body: {} }, { body: { enabled: true, since: null } }]);
    render(<VacationPanel />);
    expect(await screen.findByRole('alert')).toHaveTextContent(/Couldn.t load vacation mode/);
    expect(screen.queryByRole('switch')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /Retry/ }));
    expect(await screen.findByRole('switch')).toHaveAttribute('aria-checked', 'true');
  });

  it('turning it on PUTs enabled=true and reports the new state', async () => {
    const calls = mockFetch([
      { body: { enabled: false, since: null } },
      { body: { enabled: true, since: '2026-12-02T21:30:00-06:00' } },
    ]);
    const onChange = vi.fn();
    render(<VacationPanel onChange={onChange} />);
    fireEvent.click(await screen.findByRole('switch'));
    await waitFor(() => expect(screen.getByRole('switch')).toHaveAttribute('aria-checked', 'true'));
    expect(calls[1]).toEqual({ url: '/api/proxy/api/config/vacation', method: 'PUT', body: { enabled: true } });
    expect(onChange).toHaveBeenLastCalledWith(true);
    expect(screen.getByText(/won.t speak in the house/)).toBeInTheDocument();
    expect(screen.getByText(/On since/)).toBeInTheDocument();
  });

  it('a failed save leaves the switch where it was and says so', async () => {
    mockFetch([
      { body: { enabled: true, since: '2026-12-02T21:30:00-06:00' } },
      { status: 500, body: { detail: "Couldn't save vacation mode" } },
    ]);
    render(<VacationPanel />);
    fireEvent.click(await screen.findByRole('switch'));
    await waitFor(() => expect(screen.getByText(/Couldn.t change vacation mode/)).toBeInTheDocument());
    expect(screen.getByRole('switch')).toHaveAttribute('aria-checked', 'true');
  });
});
