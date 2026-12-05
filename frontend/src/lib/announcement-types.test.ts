import { describe, expect, it } from 'vitest';
import { baseAnnouncementType } from './announcement-types';

describe('baseAnnouncementType', () => {
  it('maps an alias to its base type', () => {
    expect(baseAnnouncementType('routine_event')).toBe('routine');
  });
  it('leaves every other type alone', () => {
    expect(baseAnnouncementType('routine')).toBe('routine');
    expect(baseAnnouncementType('calendar')).toBe('calendar');
    expect(baseAnnouncementType('constructor')).toBe('constructor');
    expect(baseAnnouncementType(null)).toBe('');
    expect(baseAnnouncementType(undefined)).toBe('');
  });
});
