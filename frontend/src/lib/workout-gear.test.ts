import { describe, expect, it } from 'vitest';
import {
  EQUIPMENT_LABELS,
  bandColorsProblem,
  builtInGearFor,
  parseBandColors,
  checkAdjustableKettlebell,
  gearNameProblem,
  ownGearNames,
} from './workout-gear';
import type { WorkoutLocation } from './types';

describe('checkAdjustableKettlebell', () => {
  it('steps from lightest to heaviest', () => {
    expect(checkAdjustableKettlebell(10, 40, 5).weights).toEqual([10, 15, 20, 25, 30, 35, 40]);
  });

  it('ends at the heaviest when the range is not a whole number of steps', () => {
    expect(checkAdjustableKettlebell(8, 40, 5).weights).toEqual([8, 13, 18, 23, 28, 33, 38, 40]);
  });

  it('one setting when lightest equals heaviest', () => {
    expect(checkAdjustableKettlebell(25, 25, 5).weights).toEqual([25]);
  });

  it('half-pound steps without float drift', () => {
    expect(checkAdjustableKettlebell(5, 7.5, 2.5).weights).toEqual([5, 7.5]);
  });

  it.each([
    [40, 10, 5, /at least the lightest/],
    [0, 40, 5, /1 to 300/],
    [10, 400, 5, /1 to 300/],
    [10, 40, 0, /0\.5 to 50/],
    [5, 100, 2.5, /more than 20 settings/],
    [5, 53, 2.5, /more than 20 settings/], // 20 on the grid + the off-grid heaviest
    [Number.NaN, 40, 5, /Fill in all three/],
  ])('refuses %s–%s by %s', (lo, hi, step, why) => {
    const out = checkAdjustableKettlebell(lo, hi, step);
    expect(out.weights).toBeUndefined();
    expect(out.error).toMatch(why);
  });
});

describe('gearNameProblem', () => {
  it.each(['Foam roller', 'TRX', 'Foam roller (long)', 'Bänder', 'Step 4-8 in'])('accepts %s', (name) => {
    expect(gearNameProblem(name)).toBeNull();
  });

  it.each(['', 'Bands: heavy', '<b>', '"quoted"', 'x'.repeat(61), ' leading space'])('refuses %j', (name) => {
    expect(gearNameProblem(name)).not.toBeNull();
  });
});

describe('band colors', () => {
  it('splits on commas or semicolons, keeps two-word names, lowercases', () => {
    expect(parseBandColors(' Yellow, red;  Light   Blue ,, ')).toEqual(['yellow', 'red', 'light blue']);
  });

  it.each([
    [['yellow', 'red'], null],
    [['extra-heavy', 'grün'], null],
    [['#2 red'], /letters only/],
    [['x'.repeat(21)], /letters only/],
    [Array.from({ length: 9 }, (_, i) => 'a'.repeat(i + 1)), /At most 8/],
  ])('%j → %s', (colors, why) => {
    const problem = bandColorsProblem(colors as string[]);
    if (why === null) expect(problem).toBeNull();
    else expect(problem).toMatch(why as RegExp);
  });
});

describe('builtInGearFor', () => {
  it.each([
    ['Step / box', 'step'],
    ['step', 'step'],
    ['pull-up bar', 'pull_up_bar'],
    ['Kettlebells', 'kettlebell'],
    ['DUMBBELL', 'dumbbells'],
  ])('%s is built in (%s)', (name, token) => {
    expect(builtInGearFor(name, EQUIPMENT_LABELS)).toBe(token);
  });

  it('knows the server aliases', () => {
    const aliases = { step: ['plyo box', 'step up platform'], kettlebell: ['adjustable kettlebell'] };
    expect(builtInGearFor('Plyo boxes', EQUIPMENT_LABELS, aliases)).toBe('step');
    expect(builtInGearFor('Step-up platform', EQUIPMENT_LABELS, aliases)).toBe('step');
    expect(builtInGearFor('Adjustable Kettlebell', EQUIPMENT_LABELS, aliases)).toBe('kettlebell');
    expect(builtInGearFor('plyo box', EQUIPMENT_LABELS)).toBeNull(); // without the aliases
  });

  it('a double s is not a plural', () => {
    expect(builtInGearFor('Glass', { glas: 'Glas' })).toBeNull();
  });

  it('own gear is not built in', () => {
    expect(builtInGearFor('Foam roller', EQUIPMENT_LABELS)).toBeNull();
    expect(builtInGearFor('   ', EQUIPMENT_LABELS)).toBeNull();
  });

  it('resistance bands are built in (label and alias)', () => {
    expect(builtInGearFor('Resistance band', EQUIPMENT_LABELS)).toBe('bands');
    expect(builtInGearFor('Therabands', EQUIPMENT_LABELS, { bands: ['theraband'] })).toBe('bands');
  });
});

describe('ownGearNames', () => {
  const loc = (id: number, own: string[]): WorkoutLocation => ({
    id,
    name: `L${id}`,
    equipment: [],
    custom_equipment: own,
    limits: {},
    last_used_at: null,
    created_at: '',
    updated_at: '',
  });

  it('merges locations, first spelling wins, sorted', () => {
    expect(ownGearNames([loc(1, ['TRX', 'Yoga mat']), loc(2, ['yoga mat', 'Foam roller'])])).toEqual([
      'Foam roller',
      'TRX',
      'Yoga mat',
    ]);
  });

  it('copes with a location from an older API (no custom_equipment)', () => {
    const old = { ...loc(1, []), custom_equipment: undefined };
    expect(ownGearNames([old])).toEqual([]);
  });
});
