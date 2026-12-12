import { describe, expect, it } from 'vitest';
import { CATEGORIES, LOCATION_LABEL, LOCATIONS, placeAfterBarcode, shelfStablePlace } from './pantry-api';

describe('pantry places', () => {
  it('has the four places in order, each with a label', () => {
    expect(LOCATIONS).toEqual(['fridge', 'freezer', 'pantry', 'spice_rack']);
    expect(LOCATIONS.map((l) => LOCATION_LABEL[l])).toEqual(['Fridge', 'Freezer', 'Pantry', 'Spice Rack']);
  });

  it('puts spices and condiments on the spice rack, other shelf-stable things in the pantry', () => {
    expect(shelfStablePlace('spice')).toBe('spice_rack');
    expect(shelfStablePlace('condiment')).toBe('spice_rack');
    for (const cat of CATEGORIES.filter((c) => c !== 'spice' && c !== 'condiment')) {
      expect(shelfStablePlace(cat)).toBe('pantry');
    }
  });

  it('moves a barcode find off the default fridge, but keeps a place the user picked', () => {
    expect(placeAfterBarcode('fridge', 'spice')).toBe('spice_rack');
    expect(placeAfterBarcode('fridge', 'canned')).toBe('pantry');
    expect(placeAfterBarcode('fridge', 'dairy')).toBe('fridge');
    expect(placeAfterBarcode('fridge', 'frozen')).toBe('freezer');
    expect(placeAfterBarcode('spice_rack', 'other')).toBe('spice_rack');
    expect(placeAfterBarcode('pantry', 'condiment')).toBe('pantry');
    expect(placeAfterBarcode('freezer', 'canned')).toBe('freezer');
    expect(placeAfterBarcode('pantry', 'frozen')).toBe('freezer');
  });
});
