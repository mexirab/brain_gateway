/**
 * Announcement types that are another type everywhere but the orchestrator's
 * write-tool gate (keep in sync with `ANNOUNCEMENT_TYPE_ALIASES` in
 * orchestrator/voice_style.py). "routine_event" is a routine step or wrap-up
 * that reads out a calendar event's title: the gate treats a reply to it as a
 * reply to outside text, but it speaks, routes and counts as "routine".
 *
 * Display only: colours, badges and filters use the base type. Anything sent
 * back to the orchestrator (`api.saveMessage`, the "[Jess announced - …]"
 * label in chat-history.ts) must keep the raw type, which the gate reads.
 */
const ANNOUNCEMENT_TYPE_ALIASES: ReadonlyMap<string, string> = new Map([['routine_event', 'routine']]);

export function baseAnnouncementType(type: string | null | undefined): string {
  const raw = type ?? '';
  return ANNOUNCEMENT_TYPE_ALIASES.get(raw) ?? raw;
}
