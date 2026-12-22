import type {
  HealthResponse,
  FocusState,
  RemindersResponse,
  HAEntitiesResponse,
  CalendarEvent,
  TemperaturesResponse,
  ContextUsage,
  ProgressToday,
  ProgressWeek,
  ProgressStreaks,
  AnnouncementEntry,
  AnnouncementStats,
  AmbientStatus,
  ShoppingItem,
  Task,
  TaskArea,
  TaskPriority,
  Conversation,
  SavedMessage,
  VaultDocument,
  DocumentCategory,
  WorkoutTodayResponse,
  WorkoutHistorySession,
  GenerateWorkoutResponse,
  ExerciseCatalogEntry,
  ExerciseInfo,
  ExerciseMeasure,
  CreateExerciseResult,
  WorkoutLocationsResponse,
  WorkoutProgram,
  WorkoutSet,
  Meal,
  MealsToday,
  MealHistoryResponse,
  MealPhotoEstimate,
  SelfcareTodayResponse,
  ServicesResponse,
  CalendarRangeResponse,
  InboxResponse,
  InboxActionResult,
  WebPushInfo,
  EventScoutResponse,
  EventScoutActionResult,
} from './types';

const PROXY = '/api/proxy';

async function fetcher<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${PROXY}${path}`, init);
  if (!res.ok) throw new Error(`API ${res.status}: ${res.statusText}`);
  return res.json();
}

/** POST that returns the JSON body even on 4xx, so callers can show
 *  "snooze limit reached" instead of a generic failure. */
async function inboxPost(path: string, body: object): Promise<InboxActionResult> {
  const res = await fetch(`${PROXY}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  try {
    return (await res.json()) as InboxActionResult;
  } catch {
    return { ok: false, error: `http_${res.status}` };
  }
}

/** Keep / skip an After 5 pick. Returns the JSON body on 4xx / 5xx too (the
 *  orchestrator's message says what went wrong, e.g. the pick is gone). */
async function eventScoutPost(id: string, action: 'keep' | 'skip'): Promise<EventScoutActionResult> {
  const res = await fetch(`${PROXY}/api/event-scout/picks/${encodeURIComponent(id)}/${action}`, {
    method: 'POST',
  });
  try {
    return (await res.json()) as EventScoutActionResult;
  } catch {
    return { ok: false, error: `http_${res.status}` };
  }
}

/** A make_media picture / video (inbox card kind `media`) as a Blob; null once
 *  it is gone (not finished, failed, or pruned). One whole-file fetch, so a
 *  <video> plays from a blob: URL without HTTP range support in the proxy. */
async function mediaBlob(id: string, signal?: AbortSignal): Promise<Blob | null> {
  const res = await fetch(`${PROXY}/api/media/${encodeURIComponent(id)}`, { signal });
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`API ${res.status}`);
  return res.blob();
}

/** A make_music song (inbox card kind `music`) as an mp3 Blob; null once it is
 *  gone (not finished, failed, or pruned). One whole-file fetch, so <audio>
 *  seeks in a blob: URL without HTTP range support in the proxy. */
async function musicBlob(id: string, signal?: AbortSignal): Promise<Blob | null> {
  const res = await fetch(`${PROXY}/api/music/${encodeURIComponent(id)}`, { signal });
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`API ${res.status}`);
  return res.blob();
}

// Server-side fetcher (uses internal Docker URL)
export async function serverFetch<T>(path: string): Promise<T> {
  const serverBase = process.env.ORCHESTRATOR_URL || 'http://localhost:8888';
  const res = await fetch(`${serverBase}${path}`, { next: { revalidate: 30 } });
  if (!res.ok) throw new Error(`API ${res.status}`);
  return res.json();
}

export const api = {
  health: () => fetcher<HealthResponse>('/health'),
  services: () => fetcher<ServicesResponse>('/api/services'),
  focus: () => fetcher<FocusState>('/api/focus'),
  startFocus: (task: string, duration: number) =>
    fetcher<{ success: boolean }>('/api/focus/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ task, duration }),
    }),
  stopFocus: () =>
    fetcher<{ success: boolean }>('/api/focus/stop', { method: 'POST' }),
  reminders: () => fetcher<RemindersResponse>('/api/reminders'),
  completeReminder: (id: string) =>
    fetcher<{ success: boolean }>(`/api/reminder/complete/${id}`, {
      method: 'POST',
    }),
  entities: () => fetcher<HAEntitiesResponse>('/api/ha/entities'),
  haCommand: (entityId: string, service: string, data?: Record<string, unknown>) =>
    fetcher<{ ok: boolean }>('/api/ha/command', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ entity_id: entityId, service, data }),
    }),
  calendarToday: () =>
    fetcher<{
      events: CalendarEvent[];
      source?: 'merged' | 'none';
      count?: number;
      unavailable?: string[];
      web_url?: string | null;
    }>(
      '/api/calendar/today',
    ),
  calendarRange: (start: string, days: number) =>
    fetcher<CalendarRangeResponse>(
      `/api/calendar/range?start=${encodeURIComponent(start)}&days=${days}`,
    ),
  temperatures: () => fetcher<TemperaturesResponse>('/api/temperatures'),
  contextUsage: () => fetcher<ContextUsage>('/api/context'),
  progressToday: () => fetcher<ProgressToday>('/api/progress/today'),
  progressWeek: () => fetcher<ProgressWeek>('/api/progress/week'),
  progressStreaks: () => fetcher<ProgressStreaks>('/api/progress/streaks'),
  announcementHistory: (limit = 20) =>
    fetcher<AnnouncementEntry[]>(`/api/announcements/history?limit=${limit}`),
  announcementStats: () => fetcher<AnnouncementStats>('/api/announcements/stats'),
  clearAnnouncements: () =>
    fetcher<{ ok: boolean; deleted: number }>('/api/announcements/history', {
      method: 'DELETE',
    }),
  ambientStatus: () => fetcher<AmbientStatus>('/api/ambient/status'),
  shoppingList: (listName?: string, includeChecked = false) =>
    fetcher<ShoppingItem[]>(
      `/api/shopping?include_checked=${includeChecked}${listName ? `&list_name=${listName}` : ''}`,
    ),
  addShoppingItem: (item: string, listName = 'grocery') =>
    fetcher<ShoppingItem>('/api/shopping', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ item, list_name: listName }),
    }),
  checkShoppingItem: (id: number) =>
    fetcher<{ ok: boolean }>(`/api/shopping/${id}/check`, { method: 'POST' }),
  uncheckShoppingItem: (id: number) =>
    fetcher<{ ok: boolean }>(`/api/shopping/${id}/uncheck`, { method: 'POST' }),
  deleteShoppingItem: (id: number) =>
    fetcher<{ ok: boolean }>(`/api/shopping/${id}`, { method: 'DELETE' }),
  clearCheckedItems: (listName?: string) =>
    fetcher<{ ok: boolean; cleared: number }>(
      `/api/shopping/checked${listName ? `?list_name=${listName}` : ''}`,
      { method: 'DELETE' },
    ),
  // Task backlog
  tasks: (status: 'open' | 'done' | 'dropped' = 'open') =>
    fetcher<Task[]>(`/api/tasks?status=${status}`),
  addTask: (text: string, priority: TaskPriority = 'normal', area: TaskArea = 'personal') =>
    fetcher<Task>('/api/tasks', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, priority, area }),
    }),
  // After 5 scout (dashboard card)
  eventScout: () => fetcher<EventScoutResponse>('/api/event-scout'),
  eventScoutAction: (id: string, action: 'keep' | 'skip') => eventScoutPost(id, action),
  completeTask: (id: string) =>
    fetcher<{ ok: boolean }>(`/api/tasks/${id}/complete`, { method: 'POST' }),
  dropTask: (id: string) =>
    fetcher<{ ok: boolean }>(`/api/tasks/${id}/drop`, { method: 'POST' }),
  setTaskPriority: (id: string, priority: TaskPriority) =>
    fetcher<{ ok: boolean }>(`/api/tasks/${id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ priority }),
    }),
  setTaskArea: (id: string, area: TaskArea) =>
    fetcher<{ ok: boolean }>(`/api/tasks/${id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ area }),
    }),
  // Chat conversations
  listConversations: (limit = 50) =>
    fetcher<Conversation[]>(`/api/chat/conversations?limit=${limit}`),
  createConversation: (title: string) =>
    fetcher<Conversation>('/api/chat/conversations', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title }),
    }),
  getConversationMessages: (convId: string) =>
    fetcher<{ conversation: Conversation; messages: SavedMessage[] }>(
      `/api/chat/conversations/${convId}/messages`,
    ),
  saveMessage: (convId: string, role: string, content: string, routing?: unknown, announcementType?: string) =>
    fetcher<SavedMessage>(`/api/chat/conversations/${convId}/messages`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ role, content, routing, announcement_type: announcementType }),
    }),
  updateConversation: (convId: string, title: string) =>
    fetcher<{ ok: boolean }>(`/api/chat/conversations/${convId}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title }),
    }),
  deleteConversation: (convId: string) =>
    fetcher<{ ok: boolean }>(`/api/chat/conversations/${convId}`, { method: 'DELETE' }),
  // Document Vault
  documents: (category?: string, search?: string, limit = 50) =>
    fetcher<VaultDocument[]>(
      `/api/documents?limit=${limit}${category ? `&category=${category}` : ''}${search ? `&search=${encodeURIComponent(search)}` : ''}`,
    ),
  document: (id: string) => fetcher<VaultDocument>(`/api/documents/${id}`),
  uploadDocument: async (file: File, title: string, category: string, tags: string, notes: string) => {
    const form = new FormData();
    form.append('file', file);
    form.append('title', title);
    form.append('category', category);
    form.append('tags', tags);
    form.append('notes', notes);
    const res = await fetch(`${PROXY}/api/documents`, { method: 'POST', body: form });
    if (!res.ok) throw new Error(`Upload failed: ${res.status}`);
    return res.json() as Promise<VaultDocument>;
  },
  /** Vision-read title + category for a document photo; ok:false = let the user type. */
  suggestDocumentName: async (photo: Blob, signal?: AbortSignal) => {
    const form = new FormData();
    form.append('file', photo, 'photo.jpg');
    const res = await fetch(`${PROXY}/api/documents/suggest-name`, { method: 'POST', body: form, signal });
    if (!res.ok) throw new Error(`Suggestion failed: ${res.status}`);
    return res.json() as Promise<{ ok: boolean; title?: string; category?: string; reason?: string }>;
  },
  updateDocument: (id: string, updates: Partial<VaultDocument>) =>
    fetcher<{ ok: boolean }>(`/api/documents/${id}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(updates),
    }),
  deleteDocument: (id: string) =>
    fetcher<{ ok: boolean }>(`/api/documents/${id}`, { method: 'DELETE' }),
  documentCategories: () => fetcher<DocumentCategory[]>('/api/documents/categories'),

  // Workouts
  workoutToday: () => fetcher<WorkoutTodayResponse>('/api/workouts/today'),
  workoutHistory: (days = 14) =>
    fetcher<{ days: number; sessions: WorkoutHistorySession[] }>(
      `/api/workouts/history?days=${days}`,
    ),
  generateWorkout: (locationId?: number | null) =>
    fetcher<GenerateWorkoutResponse>('/api/workouts/generate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      // Explicit null = no location (whole catalog); omitted = backend's last-used default.
      body: JSON.stringify(locationId === undefined ? {} : { location_id: locationId }),
    }),
  exerciseInfo: (name: string) =>
    fetcher<ExerciseInfo>(`/api/workouts/exercise-info?name=${encodeURIComponent(name)}`),
  workoutExercises: (locationId?: number | null) =>
    fetcher<ExerciseCatalogEntry[]>(
      locationId ? `/api/workouts/exercises?location_id=${locationId}` : '/api/workouts/exercises',
    ),
  workoutLocations: () => fetcher<WorkoutLocationsResponse>('/api/workouts/locations'),
  workoutProgram: () => fetcher<{ program: WorkoutProgram | null }>('/api/workouts/program'),
  // Own exercises. Returns the JSON body on 4xx too, so the form can show
  // "already in the exercise list" instead of a generic failure.
  createExercise: async (body: {
    name: string;
    primary_muscle: string;
    equipment: string;
    measure: ExerciseMeasure;
    /** Other gear it takes: a built-in token ("step") or one of the user's own equipment names. */
    needs?: string;
  }): Promise<CreateExerciseResult> => {
    const res = await fetch(`${PROXY}/api/workouts/exercises`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (res.status >= 500) throw new Error(`API ${res.status}: ${res.statusText}`);
    try {
      return (await res.json()) as CreateExerciseResult;
    } catch {
      return { ok: false, error: `http_${res.status}` };
    }
  },
  deleteExercise: (name: string) =>
    fetcher<{ ok: boolean; removed?: string }>(
      `/api/workouts/exercises?name=${encodeURIComponent(name)}`,
      { method: 'DELETE' },
    ),
  logSet: (body: {
    exercise: string;
    /** null = bodyweight (no added load). */
    weight_lbs?: number | null;
    /** Instead of weight_lbs for an exercise shown in kg; stored as lb. */
    weight_kg?: number | null;
    reps: number | null;
    /** Timed sets only. */
    seconds?: number | null;
    rpe?: number | null;
    set_id?: number;
    workout_id?: number;
  }) =>
    fetcher<{ ok: boolean; workout_id: number; set: WorkoutSet }>(
      '/api/workouts/sets',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      },
    ),
  modifyWorkout: (
    workoutId: number,
    body: { remove_exercises?: string[]; add_exercises?: string[] },
  ) =>
    fetcher<{
      ok: boolean;
      added_exercises?: string[];
      skipped_exercises?: Array<{ name: string; reason: string; alternatives?: string[] }>;
    }>(`/api/workouts/${workoutId}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),
  endWorkout: (workoutId: number, notes?: string) =>
    fetcher<{ ok: boolean }>(`/api/workouts/${workoutId}/end`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ notes }),
    }),
  deleteWorkoutSet: (setId: number) =>
    fetcher<{ ok: boolean }>(`/api/workouts/sets/${setId}`, { method: 'DELETE' }),
  deleteWorkout: (workoutId: number) =>
    fetcher<{ ok: boolean }>(`/api/workouts/${workoutId}`, { method: 'DELETE' }),

  // Meals
  mealsToday: () => fetcher<MealsToday>('/api/meals/today'),
  mealsHistory: (days = 7) =>
    fetcher<MealHistoryResponse>(`/api/meals/history?days=${days}`),
  createMeal: (body: {
    description: string;
    calories?: number | null;
    meal_type?: string;
    photo_path?: string;
    source?: string;
  }) =>
    fetcher<{ ok: boolean; meal: Meal }>('/api/meals', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),
  updateMeal: (mealId: number, updates: Partial<Meal>) =>
    fetcher<{ ok: boolean; meal: Meal }>(`/api/meals/${mealId}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(updates),
    }),
  deleteMeal: (mealId: number) =>
    fetcher<{ ok: boolean }>(`/api/meals/${mealId}`, { method: 'DELETE' }),
  // Selfcare state
  selfcareToday: () => fetcher<SelfcareTodayResponse>('/api/selfcare/today'),

  uploadMealPhoto: async (file: File, autoLog = false, mealType?: string) => {
    const form = new FormData();
    form.append('file', file);
    form.append('auto_log', autoLog ? 'true' : 'false');
    if (mealType) form.append('meal_type', mealType);
    const res = await fetch(`${PROXY}/api/meals/photo`, {
      method: 'POST',
      body: form,
    });
    if (!res.ok) {
      const body = await res.json().catch(() => ({} as { error?: string }));
      throw new Error(body.error || `Upload failed: ${res.status}`);
    }
    return res.json() as Promise<MealPhotoEstimate>;
  },
  // Dashboard inbox (reminder + selfcare cards with Done / Snooze)
  inbox: () => fetcher<InboxResponse>('/api/inbox'),
  mediaBlob,
  musicBlob,
  inboxAction: (id: string, action: 'done' | 'snooze' | 'dismiss', minutes?: number) =>
    inboxPost(`/api/inbox/${encodeURIComponent(id)}/${action}`, minutes ? { minutes } : {}),
  // Web Push
  webPushInfo: () => fetcher<WebPushInfo>('/api/webpush/public-key'),
  webPushSubscribe: (sub: PushSubscriptionJSON) =>
    fetcher<{ ok: boolean; devices: number }>('/api/webpush/subscribe', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(sub),
    }),
  webPushUnsubscribe: (endpoint: string) =>
    fetcher<{ ok: boolean; devices: number }>('/api/webpush/unsubscribe', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ endpoint }),
    }),
  webPushTest: () =>
    fetcher<{ ok: boolean; sent: number; failed: number }>('/api/webpush/test', { method: 'POST' }),
};
