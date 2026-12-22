// API response types matching orchestrator endpoints

export interface HealthResponse {
  ok: boolean;
  version: string;
  architecture: string;
  // v7 unified: "<model_url> (<model_name>)" — the primary "brain" model.
  primary?: string;
  primary_status: string;
  // v7 unified: fallback_status; v6 hybrid: nemotron_status
  fallback?: string;
  fallback_status?: string;
  nemotron_status?: string;
  // v7: model_idle; v6: helios_idle
  model_idle?: string;
  helios_idle?: string;
  // v7 unified: list of available tool names
  tools?: string[];
  rag_docs: number;
  ha_entities: number;
  calendar: {
    configured: boolean;
    poll_interval_min: number | null;
    morning_briefing: string | null;
  };
  scheduler: {
    running: boolean;
    scheduled_reminders: number;
    timezone: string;
  };
  focus_timer: FocusState;
}

export interface FocusState {
  active: boolean;
  task: string | null;
  elapsed_minutes: number | null;
  remaining_minutes: number | null;
  duration: number | null;
  break_duration: number | null;
  started: string | null;
}

// Service health — GET /api/services (service_registry.status_summary()).
// Keys are the registry service ids: model, fallback_model, tts, stt, ha,
// vision, searxng, expert. Only *configured* services appear in `services`;
// the rest are listed in `unconfigured`.
export interface ServiceInfo {
  name: string;
  configured: boolean;
  healthy: boolean;
  last_check_ago: string;
  last_error: string;
  features_disabled_when_down: string[];
}

export interface ServicesResponse {
  services: Record<string, ServiceInfo>;
  unconfigured: string[];
}

export interface Reminder {
  id: string;
  text: string;
  time: string;
  status: string;
  scheduled: boolean;
}

/** Trust layer: a reminder that reached a terminal state in the last 24h. */
export interface ReminderOutcome {
  id: string;
  text: string;
  time: string | null;
  status: 'completed' | 'missed' | 'failed' | string;
  completed_at: string | null;
  acked_via: string | null;
  snooze_count: number;
}

export interface RemindersResponse {
  count: number;
  scheduler_jobs: number;
  reminders: Reminder[];
  recent?: ReminderOutcome[];
}

export interface HAEntity {
  entity_id: string;
  friendly_name: string;
  state: string;
  /** HA area (room) name; null when unassigned or the registry is unreachable. */
  area?: string | null;
  /** HA entity category: 'config' / 'diagnostic' are device settings, not devices. */
  category?: string | null;
  // light
  supports_brightness?: boolean;
  brightness?: number | null;
  is_group?: boolean;
  // media_player
  volume?: number | null;
  media_title?: string | null;
  // climate
  current_temperature?: number | null;
  temperature?: number | null;
}

export interface HAEntitiesResponse {
  total: number;
  /** False when HA's registries couldn't be read — no rooms, group by type. */
  rooms_available?: boolean;
  /** False when HA couldn't be reached just now — states are the last known. */
  state_ok?: boolean;
  controllable: Record<string, HAEntity[]>;
}

export interface CalendarEvent {
  id: string;
  title: string;
  start: string;
  end: string;
  location: string | null;
  description: string | null;
  all_day: boolean;
  calendar?: string;
  source?: 'caldav' | 'exchange' | 'phone' | 'google';
}

export interface CalendarRangeResponse {
  ok: boolean;
  events: CalendarEvent[];
  source?: 'merged' | 'none';
  count?: number;
  unavailable?: string[];
  web_url?: string | null;
  start: string;
  days: number;
  timezone?: string;
}

export interface TemperatureReading {
  temperature: number | null;
  unit?: string;
  friendly_name?: string;
  error?: string;
}

export interface TemperaturesResponse {
  sensors: Record<string, TemperatureReading>;
  delta: number | null;
  /** Closet alert bands from the user profile (absent on older orchestrators). */
  thresholds?: { warning: number; critical: number };
  estimated_monthly_cooling_cost: number | null;
  timestamp: string;
}

/** GET /api/context: how full the brain's context was on the last chat turn. */
export interface ContextUsage {
  ok: boolean;
  /** Null until the first chat turn after an orchestrator restart. */
  used_tokens: number | null;
  /** Null when the model server doesn't say how big its window is. */
  window_tokens: number | null;
  percent: number | null;
  level: 'unknown' | 'ok' | 'warning' | 'critical';
  warn_percent: number;
  critical_percent: number;
  is_voice: boolean | null;
  measured_at: string | null;
}

/** OpenAI-style multi-part content: text plus inline (data-URI) images. */
export type ChatContentPart =
  | { type: 'text'; text: string }
  | { type: 'image_url'; image_url: { url: string } };

export interface ChatMessage {
  role: 'user' | 'assistant' | 'system';
  content: string | ChatContentPart[];
}

export interface RoutingInfo {
  intent_mode: string;
  intent_intensity: string;
  intent_tags: string[];
  mode: string;
}

export interface ChatChunk {
  id: string;
  object: string;
  created: number;
  model: string;
  choices: Array<{
    index: number;
    delta: { content?: string };
    finish_reason: string | null;
  }>;
  _routing?: RoutingInfo;
}

// Progress Tracking (F-005)
export interface ProgressToday {
  date: string;
  tasks_completed: number;
  brain_dumps: number;
  focus_sessions: number;
  focus_minutes: number;
  reminders_done: number;
  routine_steps: number;
}

export interface WeekDay {
  date: string;
  tasks_completed: number;
  focus_sessions: number;
  brain_dumps: number;
  focus_minutes: number;
}

export interface ProgressTotals {
  tasks_completed: number;
  brain_dumps: number;
  focus_sessions: number;
  focus_minutes: number;
  reminders_done: number;
  routine_steps: number;
}

export interface ProgressWeek {
  days: WeekDay[];
  totals: ProgressTotals;
  prior_week_totals: ProgressTotals;
  trend: 'up' | 'down' | 'flat';
  best_day: string | null;
}

export interface Streak {
  category: string;
  current: number;
  longest: number;
  last_active: string;
}

export interface ProgressStreaks {
  streaks: Streak[];
}

// Announcement History
export interface AnnouncementEntry {
  id: number;
  timestamp: string;
  text: string;
  announcement_type: string;
  speaker: string | null;
  success: number;
  error: string | null;
  latency_ms: number | null;
}

export interface AnnouncementStats {
  total: number;
  successes: number;
  failures: number;
  success_rate: number;
  avg_latency_ms: number | null;
  today_count: number;
  by_type: Record<string, { total: number; success: number }>;
  by_speaker: Record<string, { total: number; success: number }>;
}

// Shopping List
export interface ShoppingItem {
  id: number;
  item: string;
  list_name: string;
  checked: number;
  added_at: string;
  checked_at: string | null;
  /** How much to buy ("1.5 lb"), totalled from the meal plan; null if not set. */
  amount?: string | null;
}

// Task backlog (durable to-do list)
export type TaskPriority = 'low' | 'normal' | 'high';

/** Work tasks come first during the user's work hours, personal ones outside them. */
export type TaskArea = 'work' | 'personal';

export interface Task {
  id: string;
  text: string;
  status: 'open' | 'done' | 'dropped';
  priority: TaskPriority;
  /** Missing on rows from an orchestrator older than the work/personal split. */
  area?: TaskArea;
  source: string;
  notes: string | null;
  due_date: string | null;
  created_at: string;
  done_at: string | null;
}

// Ambient Awareness (F-010)
export interface AmbientStatus {
  timestamp: string;
  schedule_density: 'clear' | 'light' | 'busy' | 'unknown';
  events_remaining: number;
  next_event: { title: string; start: string; minutes_away: number } | null;
  focus_active: boolean;
  focus_task?: string;
  routine_active: boolean;
  routine_name?: string;
  pending_reminders: number;
  selfcare_overdue: string[];
  active_task: string | null;
  led_color: string;
}

// Document Vault
export interface VaultDocument {
  id: string;
  title: string;
  category: string;
  tags: string;
  notes: string;
  file_name: string;
  file_path: string;
  file_type: string;
  file_size: number;
  extracted_text?: string | null;
  rag_doc_id: string | null;
  uploaded_at: string;
  updated_at: string;
}

export interface DocumentCategory {
  category: string;
  count: number;
}

// Chat Conversations
export interface Conversation {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
}

export interface SavedMessage {
  id: number;
  conversation_id: string;
  role: 'user' | 'assistant';
  content: string;
  routing: string | null;
  announcement_type: string | null;
  created_at: string;
}

// ---------- Workouts ----------
export interface WorkoutSet {
  id: number;
  workout_id: number;
  exercise_name: string;
  muscle_groups: string[];
  set_number: number;
  target_reps: number | null;
  target_weight_lbs: number | null;
  weight_lbs: number | null;
  reps: number | null;
  rpe: number | null;
  completed: boolean;
  completed_at: string | null;
  notes: string | null;
  /** Timed sets (plank, jumping jacks): planned and logged seconds instead of reps. */
  target_seconds: number | null;
  seconds: number | null;
  /** Planned rest after this set, seconds. Null for unplanned sets. */
  rest_seconds: number | null;
}

export type ExerciseMeasure = 'reps' | 'seconds';

export interface WorkoutExerciseGroup {
  name: string;
  muscle_groups: string[];
  /** Why today's target is what it is ("+5 lb from last time"), from the planner. */
  note: string | null;
  /** What the load is ('bodyweight', 'dumbbell', …); null when not in the catalog. */
  equipment: string | null;
  /** A resistance-band move (bodyweight for logging: no lb). */
  band?: boolean;
  /** 'kg': show this exercise's weights in kg and log it with weight_kg (data stays in lb). */
  weight_unit?: 'lb' | 'kg';
  measure: ExerciseMeasure;
  /** Planned rest between sets, seconds; null for an unplanned exercise. */
  rest_seconds: number | null;
  is_custom: boolean;
  sets: WorkoutSet[];
}

export interface WorkoutTodayEmpty {
  has_workout: false;
  message: string;
}

export interface WorkoutToday {
  has_workout: true;
  workout_id: number;
  workout_type: string;
  location_id: number | null;
  location: string | null;
  is_deload: boolean;
  reasoning: string | null;
  started_at: string;
  ended_at: string | null;
  total_sets: number;
  completed_sets: number;
  exercises: WorkoutExerciseGroup[];
}

export type WorkoutTodayResponse = WorkoutToday | WorkoutTodayEmpty;

export interface WorkoutHistorySession {
  id: number;
  workout_type: string;
  started_at: string;
  ended_at: string | null;
  set_count: number;
  completed_set_count: number;
  total_volume_lbs: number;
  reasoning: string | null;
  exercises: string[];
}

export interface GenerateWorkoutResponse {
  ok: boolean;
  workout_id?: number;
  workout_type?: string;
  reasoning?: string;
  location?: { id: number; name: string } | null;
  program_day?: { index: number; of: number; label: string } | null;
  deload?: boolean;
  notes?: string[];
  already_exists?: boolean;
  location_mismatch?: boolean;
  exercises?: Array<{
    name: string;
    primary_muscle: string;
    muscle_groups: string[];
    equipment: string | null;
    is_compound: boolean;
    measure: ExerciseMeasure;
    rest_seconds: number;
    progression?: string;
    note?: string;
    sets: Array<{
      set_number: number;
      target_reps: number | null;
      target_weight_lbs: number | null;
      target_seconds: number | null;
    }>;
  }>;
  error?: string;
}

export interface ExerciseInfo {
  ok: boolean;
  name: string;
  library_available: boolean;
  found: boolean;
  video_url: string;
  match?: string;
  instructions?: string[];
  primary_muscles?: string[];
  equipment?: string;
  /** Orchestrator paths; prefix with /api/proxy to load through the dashboard. */
  frames?: string[];
}

export interface ExerciseCatalogEntry {
  name: string;
  primary_muscle: string;
  secondary_muscles: string[];
  equipment: string;
  is_compound: boolean;
  movement_pattern: string;
  requires: string[];
  measure: ExerciseMeasure;
  /** The user's own exercise (added by hand, never picked by the planner). */
  is_custom: boolean;
}

export interface CreateExerciseResult {
  ok: boolean;
  exercise?: ExerciseCatalogEntry;
  error?: string;
}

// ---------- Workout program builder ----------
/** One adjustable bell, in lb or (sold in kg) in kg. */
export type AdjustableKettlebell =
  | { lightest_lbs: number; heaviest_lbs: number; step_lbs: number }
  | { lightest_kg: number; heaviest_kg: number; step_kg: number };

export interface WorkoutLocationLimits {
  dumbbell_max_lbs?: number;
  dumbbell_step_lbs?: number;
  /** A set of bells, or the weights an adjustable bell sets to (what the planner reads). */
  kettlebell_weights_lbs?: number[];
  /** Present when the kettlebell is one adjustable bell. */
  kettlebell_adjustable?: AdjustableKettlebell;
  /** 'kg': kettlebell weights are shown and logged in kg here (stored in lb). */
  kettlebell_unit?: 'lb' | 'kg';
  /** Resistance bands, lightest first (e.g. yellow, red, green): named in "go up a band" notes. */
  band_colors?: string[];
}

export interface WorkoutLocation {
  id: number;
  name: string;
  equipment: string[];
  /** The user's own gear, by name: gates their own exercises, never the planner. */
  custom_equipment?: string[];
  limits: WorkoutLocationLimits;
  last_used_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface WorkoutLocationsResponse {
  locations: WorkoutLocation[];
  equipment_vocabulary: string[];
  equipment_labels?: Record<string, string>;
  /** Other names for built-in gear ("plyo box" → step), refused as own equipment. */
  equipment_aliases?: Record<string, string[]>;
  max_custom_equipment?: number;
  templates: Record<string, string[]>;
}

export type WorkoutGoal = 'strength' | 'muscle' | 'general';

export interface WorkoutProgram {
  id: number;
  goal: WorkoutGoal;
  days_per_week: number;
  session_minutes: number;
  split: string[];
  next_day_index: number;
  next_day_label: string;
  exercises_per_session: number;
  /** 0 = no scheduled deload weeks. */
  deload_every_weeks: number;
  deload?: { enabled: boolean; is_deload: boolean; sessions_until_deload: number | null };
}

// ---------- Meals ----------
export interface Meal {
  id: number;
  meal_type: string;
  description: string;
  calories: number | null;
  logged_at: string;
  photo_path: string | null;
  source: string;
}

export interface MealsToday {
  meals: Meal[];
  total_calories: number;
  meal_count: number;
}

export interface MealDayRollup {
  date: string;
  total_calories: number;
  meal_count: number;
  meals: Meal[];
}

export interface MealHistoryResponse {
  days: number;
  history: MealDayRollup[];
  stats: {
    days: number;
    avg_calories: number;
    total_meals: number;
    day_count: number;
  };
}

export interface MealPhotoEstimate {
  ok: boolean;
  photo_path: string;
  estimate: {
    description: string;
    calories: number | null;
    confidence: string;
  };
  meal?: Meal;
  error?: string;
}

// ---------- Selfcare state ----------
export type SelfcareAction = 'medication' | 'meal' | 'water' | 'movement';

export interface SelfcareEntry {
  logged_at: string;
  detail: string | null;
}

export interface SelfcareActionState {
  logged_today: boolean;
  count_today: number;
  last_today: string | null;
  last_ever: string | null;
  entries: SelfcareEntry[];
}

export interface SelfcareTodayResponse {
  ok?: boolean;
  as_of: string;
  today_date: string;
  actions: Record<SelfcareAction, SelfcareActionState>;
}

// ---- Dashboard inbox (Done / Snooze cards in /chat) ---------------------
/** `message` = informational (briefing digest, missed-reminder recap): Dismiss only.
 *  `media` = a picture / video Jess made (make_media): Dismiss only.
 *  `music` = a song Jess made (make_music): Dismiss only. */
export type InboxKind = 'reminder' | 'selfcare' | 'message' | 'media' | 'music';

export interface InboxItem {
  id: string;
  kind: InboxKind;
  /** reminder id, the selfcare kind (medication | meal | water | movement),
   *  the message kind (morning_briefing | evening_briefing | missed_recap | self_audit | media_failed
   *  | music_failed | light_pairing | event_scout), the media id (GET /api/media/{id}) or the music id (GET /api/music/{id}). */
  ref: string;
  text: string;
  created_at: string;
}

export interface InboxResponse {
  items: InboxItem[];
}

export interface InboxActionResult {
  ok: boolean;
  error?: string;
  logged?: string | null;
  already_resolved?: boolean;
  rescheduled_for?: string;
  snooze_count?: number;
}

// ---- Web Push --------------------------------------------------------------
export interface WebPushInfo {
  enabled: boolean;
  public_key: string | null;
  devices: number;
}

// ---- After 5 scout (GET /api/event-scout, orchestrator/routes_event_scout.py) ----
// Event text comes from public web pages: render it as text only, links only
// after a http(s) check.

/** One pick on the scout's calendar. `id` is the 24-hex part of its UID. */
export interface EventScoutPick {
  id: string;
  title: string;
  start: string;
  end: string;
  /** "Wed Dec 16, 7 pm", local time, as the digest says it. */
  when: string;
  venue: string;
  price: string;
  url: string;
}

/** A show playing all week (dates only; never on the calendar). Dates are YYYY-MM-DD. */
export interface EventScoutShow {
  title: string;
  venue: string;
  first: string;
  last: string;
  url: string;
}

export interface EventScoutResponse {
  ok: boolean;
  enabled: boolean;
  calendar_ready: boolean;
  /** EVENT_SCOUT_CALENDAR: the calendar the picks live on. */
  calendar_name: string;
  /** When the weekly digest runs, e.g. "Sunday at 5 pm" ('' when off). */
  schedule: string;
  /** '' | no_calendar (CalDAV off or the calendar not created) | calendar_error. */
  problem: '' | 'no_calendar' | 'calendar_error';
  picks: EventScoutPick[];
  playing: EventScoutShow[];
}

export interface EventScoutActionResult {
  ok: boolean;
  message?: string;
  /** When not ok: bad_request | gone | no_calendar | calendar_error | failed | feature_off,
   *  or the dashboard proxy's own refusal text (e.g. a read-only kiosk). */
  error?: string;
}
