import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import WorkoutsPanel from './WorkoutsPanel';
import type { WorkoutLocation } from '@/lib/types';

type Call = { url: string; method: string; body: unknown };

const HOME: WorkoutLocation = {
  id: 1,
  name: 'Home',
  equipment: ['dumbbells', 'kettlebell'],
  custom_equipment: [],
  limits: { kettlebell_weights_lbs: [35, 53] },
  last_used_at: null,
  created_at: '2026-12-01T10:00:00',
  updated_at: '2026-12-01T10:00:00',
};

/** Routes by URL + method; PATCH answers with `patched` (the saved location). */
function mockApi(location: WorkoutLocation = HOME, patched?: { status: number; body: unknown }) {
  const calls: Call[] = [];
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    calls.push({ url, method, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    const json = (status: number, body: unknown) =>
      new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
    if (url.endsWith('/api/workouts/program')) return json(200, { program: null });
    if (url.endsWith('/api/workouts/locations') && method === 'GET') {
      return json(200, {
        locations: [location],
        equipment_vocabulary: ['bench', 'step', 'dumbbells', 'kettlebell', 'bands'],
        equipment_labels: {
          bench: 'Bench',
          step: 'Step / box',
          dumbbells: 'Dumbbells',
          kettlebell: 'Kettlebell',
          bands: 'Resistance bands',
        },
        equipment_aliases: { step: ['plyo box'], kettlebell: ['adjustable kettlebell'], bands: ['theraband'] },
        max_custom_equipment: 20,
        templates: {},
      });
    }
    if (method === 'PATCH') return json(patched?.status ?? 200, patched?.body ?? { ok: true, location });
    return json(404, {});
  });
  vi.stubGlobal('fetch', fn);
  return calls;
}

const patches = (calls: Call[]) => calls.filter((c) => c.method === 'PATCH');

async function homeCard() {
  render(<WorkoutsPanel />);
  const name = await screen.findByText('Home');
  return within(name.closest('li') as HTMLElement);
}

describe('WorkoutsPanel — equipment', () => {
  beforeEach(() => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.spyOn(window, 'confirm').mockReturnValue(true);
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('shows the step and a set of bells', async () => {
    mockApi();
    const card = await homeCard();
    expect(card.getByRole('button', { name: 'Step / box' })).toHaveAttribute('aria-pressed', 'false');
    expect(card.getByRole('radio', { name: 'A set of kettlebells' })).toHaveAttribute('aria-checked', 'true');
    expect(card.getByDisplayValue('35, 53')).toBeInTheDocument();
  });

  it('saves an adjustable kettlebell and the step, nulling the set of bells', async () => {
    const calls = mockApi();
    const card = await homeCard();
    fireEvent.click(card.getByRole('button', { name: 'Step / box' }));
    fireEvent.click(card.getByRole('radio', { name: 'One adjustable kettlebell' }));
    expect(card.getByRole('button', { name: 'Save' })).toBeDisabled(); // three numbers missing
    fireEvent.change(card.getByPlaceholderText('e.g. 10'), { target: { value: '10' } });
    fireEvent.change(card.getByPlaceholderText('e.g. 40'), { target: { value: '40' } });
    fireEvent.change(card.getByPlaceholderText('e.g. 5'), { target: { value: '5' } });
    expect(card.getByText('Jess will use: 10, 15, 20, 25, 30, 35, 40 lb.')).toBeInTheDocument();
    fireEvent.click(card.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(patches(calls)).toHaveLength(1));
    const body = patches(calls)[0].body as { equipment: string[]; limits: Record<string, unknown> };
    expect(body.equipment).toEqual(['dumbbells', 'kettlebell', 'step']);
    expect(body.limits.kettlebell_adjustable).toEqual({ lightest_lbs: 10, heaviest_lbs: 40, step_lbs: 5 });
    expect(body.limits.kettlebell_weights_lbs).toBeNull();
  });

  it('a bad range says why and keeps Save off', async () => {
    mockApi();
    const card = await homeCard();
    fireEvent.click(card.getByRole('radio', { name: 'One adjustable kettlebell' }));
    fireEvent.change(card.getByPlaceholderText('e.g. 10'), { target: { value: '40' } });
    fireEvent.change(card.getByPlaceholderText('e.g. 40'), { target: { value: '10' } });
    fireEvent.change(card.getByPlaceholderText('e.g. 5'), { target: { value: '5' } });
    expect(card.getByText(/heaviest has to be at least the lightest/)).toBeInTheDocument();
    expect(card.getByRole('button', { name: 'Save' })).toBeDisabled();
  });

  it('adds and removes own equipment, then saves the list', async () => {
    const calls = mockApi();
    const card = await homeCard();
    const box = card.getByRole('textbox', { name: 'Add your own equipment to Home' });
    fireEvent.change(box, { target: { value: 'Foam roller' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    fireEvent.change(box, { target: { value: 'TRX' } });
    fireEvent.click(card.getByRole('button', { name: 'Add' }));
    fireEvent.click(card.getByRole('button', { name: 'Remove TRX' }));
    expect(card.queryByText('TRX')).not.toBeInTheDocument();
    fireEvent.click(card.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(patches(calls)).toHaveLength(1));
    expect((patches(calls)[0].body as { custom_equipment: string[] }).custom_equipment).toEqual(['Foam roller']);
  });

  it.each([
    ['plyo box', /Step \/ box is already in the list above/],
    ['Adjustable kettlebell', /Kettlebell is already in the list above: turn it on there, then pick/],
    ['Bands: heavy', /Use letters, numbers/],
  ])('refuses %s on the card itself, before any save', async (name, why) => {
    const calls = mockApi();
    const card = await homeCard();
    const box = card.getByRole('textbox', { name: 'Add your own equipment to Home' });
    fireEvent.change(box, { target: { value: name } });
    fireEvent.click(card.getByRole('button', { name: 'Add' }));
    expect(card.getByRole('alert')).toHaveTextContent(why);
    expect(card.queryByRole('button', { name: `Remove ${name}` })).not.toBeInTheDocument();
    expect(patches(calls)).toHaveLength(0);
  });

  it('text typed but never added is saved too', async () => {
    const calls = mockApi();
    const card = await homeCard();
    fireEvent.change(card.getByRole('textbox', { name: 'Add your own equipment to Home' }), {
      target: { value: '  Foam   roller ' },
    });
    fireEvent.click(card.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(patches(calls)).toHaveLength(1));
    expect((patches(calls)[0].body as { custom_equipment: string[] }).custom_equipment).toEqual(['Foam roller']);
  });

  it('Undo clears the typed text and the card error', async () => {
    mockApi();
    const card = await homeCard();
    const box = card.getByRole('textbox', { name: 'Add your own equipment to Home' });
    fireEvent.change(box, { target: { value: 'plyo box' } });
    fireEvent.click(card.getByRole('button', { name: 'Add' }));
    expect(card.getByRole('alert')).toBeInTheDocument();
    fireEvent.click(card.getByRole('button', { name: 'Undo' }));
    expect(box).toHaveValue('');
    expect(card.queryByRole('alert')).not.toBeInTheDocument();
    expect(card.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument();
  });

  it('a server refusal shows on the card', async () => {
    mockApi(HOME, { status: 400, body: { ok: false, error: "'Box' is already in the equipment list" } });
    const card = await homeCard();
    fireEvent.click(card.getByRole('button', { name: 'Step / box' }));
    fireEvent.click(card.getByRole('button', { name: 'Save' }));
    expect(await card.findByRole('alert')).toHaveTextContent(/already in the equipment list/);
  });

  it('bands: the colors box shows with the chip and saves a list', async () => {
    const calls = mockApi();
    const card = await homeCard();
    expect(card.queryByRole('textbox', { name: 'Your bands, lightest first' })).not.toBeInTheDocument();
    fireEvent.click(card.getByRole('button', { name: 'Resistance bands' }));
    fireEvent.change(card.getByRole('textbox', { name: 'Your bands, lightest first' }), {
      target: { value: 'Yellow, red,  green, ' },
    });
    expect(card.getByText('Lightest to heaviest: yellow → red → green.')).toBeInTheDocument();
    fireEvent.click(card.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(patches(calls)).toHaveLength(1));
    const body = patches(calls)[0].body as { equipment: string[]; limits: Record<string, unknown> };
    expect(body.equipment).toContain('bands');
    expect(body.limits.band_colors).toEqual(['yellow', 'red', 'green']);
  });

  it('bands without commas read as one band; a bad name keeps Save off', async () => {
    mockApi();
    const card = await homeCard();
    fireEvent.click(card.getByRole('button', { name: 'Resistance bands' }));
    const box = card.getByRole('textbox', { name: 'Your bands, lightest first' });
    fireEvent.change(box, { target: { value: 'yellow red green' } });
    expect(card.getByText(/one band called “yellow red green”/)).toBeInTheDocument();
    fireEvent.change(box, { target: { value: 'yellow, #2 red' } });
    expect(card.getByText(/letters only/)).toBeInTheDocument();
    expect(card.getByRole('button', { name: 'Save' })).toBeDisabled();
  });

  it('therabands typed as own gear point to the bands chip', async () => {
    mockApi();
    const card = await homeCard();
    const box = card.getByRole('textbox', { name: 'Add your own equipment to Home' });
    fireEvent.change(box, { target: { value: 'Therabands' } });
    fireEvent.click(card.getByRole('button', { name: 'Add' }));
    expect(card.getByRole('alert')).toHaveTextContent(/Resistance bands is already in the list above/);
  });

  it('an adjustable bell loads in adjustable mode', async () => {
    mockApi({
      ...HOME,
      limits: {
        kettlebell_weights_lbs: [10, 20, 30],
        kettlebell_adjustable: { lightest_lbs: 10, heaviest_lbs: 30, step_lbs: 10 },
      },
    });
    const card = await homeCard();
    expect(card.getByRole('radio', { name: 'One adjustable kettlebell' })).toHaveAttribute('aria-checked', 'true');
    expect(card.getByText('Jess will use: 10, 20, 30 lb.')).toBeInTheDocument();
  });
});
