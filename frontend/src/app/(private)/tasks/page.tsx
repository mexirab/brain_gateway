'use client';

import { useEffect, useState, useRef } from 'react';
import { ListTodo, Plus, Check, X, Flag, ArrowRight } from 'lucide-react';
import { api } from '@/lib/api';
import { Card, Button, ErrorState, Skeleton } from '@/components/ui';
import { friendlyError } from '@/lib/errors';
import { useTasks } from '@/lib/hooks';
import type { Task, TaskArea, TaskPriority } from '@/lib/types';

const PRIORITY_CYCLE: Record<TaskPriority, TaskPriority> = {
  low: 'normal',
  normal: 'high',
  high: 'low',
};

type AreaFilter = 'all' | TaskArea;

const FILTERS: Array<{ key: AreaFilter; label: string }> = [
  { key: 'all', label: 'All' },
  { key: 'work', label: 'Work' },
  { key: 'personal', label: 'Personal' },
];

// How long the "Moved to Work · Undo" bar stays (the Shopping page's undo bar).
const UNDO_MS = 6000;

function areaOf(t: Task): TaskArea {
  return t.area === 'work' ? 'work' : 'personal';
}

function priorityStyle(p: TaskPriority): string {
  if (p === 'high') return 'text-danger';
  if (p === 'low') return 'text-content-muted/50';
  return 'text-content-muted';
}

export default function TasksPage() {
  const [newTask, setNewTask] = useState('');
  const [priority, setPriority] = useState<TaskPriority>('normal');
  // Kept after each add: several work tasks in a row is the common case.
  const [area, setArea] = useState<TaskArea>('personal');
  const [filter, setFilter] = useState<AreaFilter>('all');
  const [adding, setAdding] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  // The last retag: the row jumps to its new group (or out of the filtered
  // view) after the refetch, so say where it went and offer one-tap undo.
  const [lastMove, setLastMove] = useState<{ task: Task; to: TaskArea } | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  const { data: tasks = [], error: loadError, isLoading, mutate } = useTasks('open');

  useEffect(() => {
    if (!lastMove) return;
    const t = setTimeout(() => setLastMove(null), UNDO_MS);
    return () => clearTimeout(t);
  }, [lastMove]);

  const handleAdd = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = newTask.trim();
    if (!trimmed) return;
    setAdding(true);
    setActionError(null);
    try {
      await api.addTask(trimmed, priority, area);
      setNewTask('');
      setPriority('normal');
      mutate();
      inputRef.current?.focus();
    } catch (err) {
      setActionError(friendlyError(err, 'Couldn’t add that task.'));
    } finally {
      setAdding(false);
    }
  };

  const handleComplete = async (id: string) => {
    setActionError(null);
    mutate(tasks.filter((t) => t.id !== id), { revalidate: false });
    try {
      await api.completeTask(id);
    } catch (err) {
      setActionError(friendlyError(err, 'Couldn’t complete that task.'));
    } finally {
      mutate();
    }
  };

  const handleDrop = async (id: string) => {
    setActionError(null);
    mutate(tasks.filter((t) => t.id !== id), { revalidate: false });
    try {
      await api.dropTask(id);
    } catch (err) {
      setActionError(friendlyError(err, 'Couldn’t drop that task.'));
    } finally {
      mutate();
    }
  };

  const cyclePriority = async (task: Task) => {
    setActionError(null);
    const next = PRIORITY_CYCLE[task.priority];
    mutate(
      tasks.map((t) => (t.id === task.id ? { ...t, priority: next } : t)),
      { revalidate: false },
    );
    try {
      await api.setTaskPriority(task.id, next);
    } catch (err) {
      setActionError(friendlyError(err, 'Couldn’t change priority.'));
    } finally {
      mutate();
    }
  };

  const moveTask = async (task: Task, to: TaskArea, offerUndo: boolean) => {
    setActionError(null);
    setLastMove(null);
    mutate(
      tasks.map((t) => (t.id === task.id ? { ...t, area: to } : t)),
      { revalidate: false },
    );
    try {
      const r = await api.setTaskArea(task.id, to);
      if (!r.ok) {
        setActionError('That task is no longer open.');
      } else if (offerUndo) {
        setLastMove({ task, to });
      }
    } catch (err) {
      setActionError(friendlyError(err, 'Couldn’t move that task.'));
    } finally {
      mutate();
    }
  };

  const toggleArea = (task: Task) => moveTask(task, areaOf(task) === 'work' ? 'personal' : 'work', true);

  // The backend returns open tasks in the order Jess surfaces them: work first
  // during work hours, personal first outside them, then high→low, oldest
  // first. Filtering keeps that order, so the first item is what `what_now`
  // would pick from that list.
  const visible = filter === 'all' ? tasks : tasks.filter((t) => areaOf(t) === filter);
  const next = visible[0];

  return (
    <div className="max-w-2xl mx-auto space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between">
        <h1 className="text-2xl font-bold text-content-primary flex items-center gap-3">
          <ListTodo size={24} className="text-brand-400" />
          Tasks
        </h1>
        <span className="text-sm text-content-muted">
          {visible.length} open
        </span>
      </div>

      {/* Add task form */}
      <form onSubmit={handleAdd} className="glass p-4 flex flex-wrap gap-3">
        <input
          ref={inputRef}
          type="text"
          value={newTask}
          onChange={(e) => setNewTask(e.target.value)}
          placeholder="Add a task…"
          className="input flex-1 min-w-[12rem]"
          disabled={adding}
        />
        <select
          value={area}
          onChange={(e) => setArea(e.target.value as TaskArea)}
          className="input w-auto shrink-0"
          aria-label="Work or personal"
        >
          <option value="personal">Personal</option>
          <option value="work">Work</option>
        </select>
        <select
          value={priority}
          onChange={(e) => setPriority(e.target.value as TaskPriority)}
          className="input w-auto shrink-0"
          aria-label="Priority"
        >
          <option value="low">Someday</option>
          <option value="normal">Normal</option>
          <option value="high">High</option>
        </select>
        <Button type="submit" variant="primary" className="ml-auto" disabled={adding || !newTask.trim()}>
          <Plus size={16} />
          Add
        </Button>
      </form>

      {/* Work / personal filter */}
      <div role="group" aria-label="Show tasks from" className="segmented inline-flex">
        {FILTERS.map(({ key, label }) => (
          <button
            key={key}
            type="button"
            onClick={() => setFilter(key)}
            aria-pressed={filter === key}
            className={`segmented-item min-h-[44px] px-5 ${filter === key ? 'segmented-item-active' : ''}`}
          >
            {label}
          </button>
        ))}
      </div>

      {/* Do-this-next callout — the one-thing-at-a-time nudge */}
      {!isLoading && !loadError && next && (
        <Card className="p-4 flex items-center gap-3 border-brand-500/30 bg-brand-500/5">
          <ArrowRight size={18} className="text-brand-400 shrink-0" />
          <div className="flex-1">
            <p className="text-[11px] uppercase tracking-wider text-content-muted">Start here</p>
            <p className="text-content-primary font-medium">{next.text}</p>
          </div>
          <Button size="sm" variant="primary" onClick={() => handleComplete(next.id)}>
            <Check size={14} />
            Done
          </Button>
        </Card>
      )}

      {/* Loading / Error */}
      {isLoading && (
        <div className="space-y-2">
          {[...Array(4)].map((_, i) => (
            <Skeleton key={i} className="h-12" />
          ))}
        </div>
      )}
      {!isLoading && loadError && (
        <ErrorState compact message="Couldn’t load your tasks." onRetry={() => mutate()} />
      )}
      {actionError && <p className="text-sm text-danger/70">{actionError}</p>}

      {/* Task list */}
      {!isLoading && !loadError && (
        <div className="space-y-2">
          {visible.length === 0 && (
            <p className="text-sm text-content-muted text-center py-12">
              {filter === 'all'
                ? 'Your list is clear — nothing on the backlog. Add a task above or tell Jess.'
                : `Nothing on your ${filter} list.`}
            </p>
          )}
          {visible.map((t) => (
            <Card key={t.id} padding="none" className="p-3 flex items-center gap-3 group">
              <button
                onClick={() => handleComplete(t.id)}
                aria-label={`Complete: ${t.text}`}
                className="w-6 h-6 rounded-md border-2 border-line-strong hover:border-success flex items-center justify-center transition-colors shrink-0"
              />
              <span className="flex-1 min-w-0 [overflow-wrap:anywhere] text-content-primary">{t.text}</span>
              <button
                onClick={() => toggleArea(t)}
                aria-label={`${areaOf(t) === 'work' ? 'Work' : 'Personal'} task: move ${t.text} to ${
                  areaOf(t) === 'work' ? 'personal' : 'work'
                }`}
                title="Tap to switch work / personal"
                className={`badge ${
                  areaOf(t) === 'work' ? 'badge-info' : 'badge-neutral'
                } shrink-0 min-h-[32px] px-2.5 text-xs relative after:absolute after:-inset-1.5 after:content-['']`}
              >
                {areaOf(t) === 'work' ? 'Work' : 'Personal'}
              </button>
              <button
                onClick={() => cyclePriority(t)}
                aria-label={`Priority: ${t.priority} (click to change)`}
                title={`${t.priority} — click to change`}
                className={`shrink-0 p-1.5 -m-1.5 transition-colors hover:text-content-primary ${priorityStyle(t.priority)}`}
              >
                <Flag size={15} fill={t.priority === 'high' ? 'currentColor' : 'none'} />
              </button>
              <button
                onClick={() => handleDrop(t.id)}
                aria-label={`Drop: ${t.text}`}
                title="Drop (no guilt)"
                className="shrink-0 p-1.5 -m-1.5 text-content-muted hover:text-danger transition-all sm:opacity-0 sm:group-hover:opacity-100 focus-visible:opacity-100"
              >
                <X size={14} />
              </button>
            </Card>
          ))}
        </div>
      )}

      {/* Undo bar for the last retag: the row moved away from under the finger */}
      {lastMove && (
        <div className="fixed inset-x-0 bottom-20 md:bottom-6 z-40 flex justify-center px-4 pointer-events-none">
          <Card
            padding="none"
            role="status"
            className="pointer-events-auto p-2 pl-4 flex items-center gap-3 text-sm shadow-lg max-w-md w-full"
          >
            <span className="flex-1 min-w-0 truncate">
              Moved <span className="font-medium">{lastMove.task.text}</span> to{' '}
              {lastMove.to === 'work' ? 'Work' : 'Personal'}
            </span>
            <Button
              size="sm"
              variant="ghost"
              className="min-h-[44px]"
              onClick={() => moveTask(lastMove.task, lastMove.to === 'work' ? 'personal' : 'work', false)}
            >
              Undo
            </Button>
          </Card>
        </div>
      )}
    </div>
  );
}
