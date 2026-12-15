import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import MediaPresetsPanel from './MediaPresetsPanel';

// Made-up ids only (public repo).
const RAIN = 'media-source://radio_browser/00000000-0000-4000-8000-000000000001';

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

describe('MediaPresetsPanel', () => {
  beforeEach(() => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('says there are no presets when none are saved', async () => {
    mockFetch([{ body: { presets: [], max: 24 } }]);
    render(<MediaPresetsPanel />);
    expect(await screen.findByText('No presets yet.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Save changes/ })).toBeDisabled();
  });

  it('adding a preset PUTs the whole list with a default type', async () => {
    const calls = mockFetch([
      { body: { presets: [], max: 24 } },
      { body: { presets: [{ name: 'Rain', media_content_id: RAIN, media_content_type: 'music' }], max: 24 } },
    ]);
    const registerDirty = vi.fn();
    render(<MediaPresetsPanel registerDirty={registerDirty} />);
    fireEvent.click(await screen.findByRole('button', { name: /Add preset/ }));
    fireEvent.change(screen.getByPlaceholderText('Rain'), { target: { value: ' Rain ' } });
    fireEvent.change(screen.getByPlaceholderText('media-source://radio_browser/…'), { target: { value: RAIN } });
    fireEvent.change(screen.getByPlaceholderText('music'), { target: { value: '' } });
    await waitFor(() => expect(registerDirty).toHaveBeenLastCalledWith('media', true));
    fireEvent.click(screen.getByRole('button', { name: /Save changes/ }));
    expect(await screen.findByText(/Saved\. Jess can play these now\./)).toBeInTheDocument();
    expect(calls[1]).toEqual({
      url: '/api/proxy/api/config/media_presets',
      method: 'PUT',
      body: { presets: [{ name: 'Rain', media_content_id: RAIN, media_content_type: 'music' }] },
    });
    await waitFor(() => expect(registerDirty).toHaveBeenLastCalledWith('media', false));
  });

  it('a refused save names the row, marks it and keeps the draft', async () => {
    mockFetch([
      {
        body: {
          presets: [
            { name: 'Ocean', media_content_id: RAIN, media_content_type: 'music' },
            { name: 'Rain', media_content_id: 'https://stream.example/rain.mp3', media_content_type: 'music' },
          ],
          max: 24,
        },
      },
      {
        status: 400,
        body: { detail: 'presets[1]: a stream URL must start with http:// or https:// and name a host' },
      },
    ]);
    render(<MediaPresetsPanel />);
    const rainGroup = await screen.findByRole('group', { name: 'Rain' });
    const idInputs = screen.getAllByPlaceholderText('media-source://radio_browser/…');
    fireEvent.change(idInputs[1], { target: { value: 'stream.example/rain.mp3' } });
    fireEvent.click(screen.getByRole('button', { name: /Save changes/ }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Not saved: fix “Rain”, marked above.');
    // The reason sits in the row itself, tied to its inputs.
    expect(within(rainGroup).getByText(/a stream URL must start with/)).toBeInTheDocument();
    expect(idInputs[1]).toHaveAttribute('aria-invalid', 'true');
    expect(idInputs[1]).toHaveAccessibleDescription(/a stream URL must start with/);
    await waitFor(() => expect(idInputs[1]).toHaveFocus());
    expect(idInputs[0]).not.toHaveAttribute('aria-invalid');
    expect(idInputs[1]).toHaveValue('stream.example/rain.mp3');
    // Fixing that row clears the error.
    fireEvent.change(idInputs[1], { target: { value: 'https://stream.example/rain.mp3' } });
    expect(screen.queryByRole('alert')).toBeNull();
    expect(idInputs[1]).not.toHaveAttribute('aria-invalid');
  });

  it('Add focuses the new row and the cap disables it with a reason', async () => {
    mockFetch([{ body: { presets: [], max: 1 } }]);
    render(<MediaPresetsPanel />);
    fireEvent.click(await screen.findByRole('button', { name: /Add preset/ }));
    await waitFor(() => expect(screen.getByPlaceholderText('Rain')).toHaveFocus());
    expect(screen.getByRole('button', { name: /Add preset/ })).toBeDisabled();
    expect(screen.getByText('1 presets max')).toBeInTheDocument();
  });

  it('an unnamed refused row is named by its position, and a name problem focuses Name', async () => {
    mockFetch([
      { body: { presets: [{ name: 'Rain', media_content_id: RAIN, media_content_type: 'music' }], max: 24 } },
      { status: 400, body: { detail: "presets[1]: name can't be blank" } },
    ]);
    render(<MediaPresetsPanel />);
    fireEvent.click(await screen.findByRole('button', { name: /Add preset/ }));
    fireEvent.click(screen.getByRole('button', { name: /Save changes/ }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Not saved: fix Preset 2, marked above.');
    const group = screen.getByRole('group', { name: 'Preset 2' });
    expect(within(group).getByText("name can't be blank")).toBeInTheDocument();
    await waitFor(() => expect(within(group).getByPlaceholderText('Rain')).toHaveFocus());
  });

  it('removing a middle row moves focus to the next row', async () => {
    mockFetch([
      {
        body: {
          presets: [
            { name: 'Ocean', media_content_id: RAIN, media_content_type: 'music' },
            { name: 'Rain', media_content_id: RAIN.replace(/1$/, '2'), media_content_type: 'music' },
            { name: 'Wind', media_content_id: RAIN.replace(/1$/, '3'), media_content_type: 'music' },
          ],
          max: 24,
        },
      },
    ]);
    render(<MediaPresetsPanel />);
    fireEvent.click(await screen.findByRole('button', { name: 'Remove Rain' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Remove Wind' })).toHaveFocus());
    expect(screen.queryByRole('group', { name: 'Rain' })).toBeNull();
  });

  it('warns when a hand-edited file holds entries the list leaves out', async () => {
    mockFetch([{ body: { presets: [], max: 24, skipped: 2, unreadable: false } }]);
    render(<MediaPresetsPanel />);
    expect(await screen.findByText(/2 hand-edited entries were left out/)).toBeInTheDocument();
  });

  it('warns when the presets file is unreadable', async () => {
    mockFetch([{ body: { presets: [], max: 24, skipped: 0, unreadable: true } }]);
    render(<MediaPresetsPanel />);
    expect(await screen.findByText(/couldn.t be read, so Jess has nothing to play/)).toBeInTheDocument();
  });

  it('removing a preset marks the panel dirty and keeps keyboard focus in the panel', async () => {
    mockFetch([{ body: { presets: [{ name: 'Rain', media_content_id: RAIN, media_content_type: 'music' }], max: 24 } }]);
    render(<MediaPresetsPanel />);
    fireEvent.click(await screen.findByRole('button', { name: 'Remove Rain' }));
    expect(screen.getByText('No presets yet.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Save changes/ })).toBeEnabled();
    await waitFor(() => expect(screen.getByRole('button', { name: /Add preset/ })).toHaveFocus());
  });

  it('a failed load offers Retry', async () => {
    mockFetch([{ status: 502, body: {} }, { body: { presets: [], max: 24 } }]);
    render(<MediaPresetsPanel />);
    expect(await screen.findByRole('alert')).toHaveTextContent(/Couldn.t load media presets/);
    fireEvent.click(screen.getByRole('button', { name: /Retry/ }));
    expect(await screen.findByText('No presets yet.')).toBeInTheDocument();
  });
});
