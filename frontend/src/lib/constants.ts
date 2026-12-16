export const ORCHESTRATOR_URL =
  process.env.ORCHESTRATOR_URL || 'http://localhost:8888';

/**
 * Fallback name for the primary "brain" model, shown when the live `/health`
 * `primary` field isn't available (e.g. anonymous render or orchestrator down).
 * The diagrams prefer the live value; this is the single hard-coded default.
 */
export const PRIMARY_MODEL_FALLBACK = 'Primary LLM';

/**
 * Baseline power/reachability classification for a node.
 *
 * - `always-on`  — expected up whenever the cluster is up.
 * - `wake-on-demand` — power-tiered; asleep by default, woken on demand. A
 *   configured-but-unhealthy service on such a node means "asleep", not "down".
 * - `unreachable` — known-offline box; never expected to be live (no node uses
 *   it today: the old Uranus test box was decommissioned 2026-11-26).
 */
export type NodePower = 'always-on' | 'wake-on-demand' | 'unreachable';

export interface ClusterNode {
  id: string;
  name: string;
  ip: string;
  gpu: string | null;
  role: string;
  services: readonly string[];
  power: NodePower;
  /**
   * Keys from the orchestrator `/api/services` summary that physically run on
   * this node. Used to derive LIVE status. Empty = nothing the orchestrator
   * probes runs here, so status is `unknown` (or `offline` if unreachable).
   */
  serviceKeys: readonly string[];
}

/**
 * Single source of truth for the cluster topology (2026-11-26).
 *
 * Both the NodeCard grid (architecture page) and the SVG SystemDiagram derive
 * node identity from this list, and node LIVE status from `serviceKeys` +
 * `/api/services`. Keep this list — not the diagrams — authoritative.
 */
export const CLUSTER_NODES: readonly ClusterNode[] = [
  {
    id: 'jupiter',
    name: 'Jupiter',
    ip: '10.0.0.248',
    gpu: '2x RTX 5080',
    role: "Always-on hub: orchestrator, dashboard, Home Assistant, budget, calendar, monitoring & Jess's voice",
    services: [
      'Orchestrator :8888',
      'Dashboard (HTTPS via Tailscale)',
      'Home Assistant :8123',
      'TTS: VoxCPM2 voice clone (one RTX 5080)',
      'Actual Budget',
      'Radicale CalDAV',
      'Grafana / Prometheus / Loki / Alertmanager',
      'Second RTX 5080: experiments',
    ],
    power: 'always-on',
    // Orchestrator, HA and the TTS live here; HA and the TTS are probe-able via
    // /api/services. Online while either is healthy, so a stopped voice shows on
    // the diagram's TTS node (red), not as the whole hub offline.
    serviceKeys: ['ha', 'tts'],
  },
  {
    id: 'helios',
    name: 'Helios',
    ip: '10.0.0.195',
    gpu: 'RTX 5090 + RTX PRO 5000',
    role: 'GPU model layer — asleep most of the time, woken by an HA smart plug',
    services: [
      'Brain: Qwen4-35B-A3B-Unbound on llama.cpp (RTX 5090 alone) — also does vision',
      'STT: Parakeet TDT v2, int8 ONNX on CPU',
      'Pictures + short videos: ComfyUI on the RTX PRO 5000 (make_media; wakes Helios)',
    ],
    power: 'wake-on-demand',
    // The TTS moved to Jupiter: an always-on box answering for it must not
    // make a sleeping Helios look online. `comfyui` stays out too: it is
    // checked once at startup, so a stale "healthy" would do the same.
    serviceKeys: ['model', 'vision', 'stt'],
  },
  {
    id: 'saturn',
    name: 'Saturn',
    ip: '10.0.0.58',
    gpu: 'RTX 3090',
    role: 'Backup box: off-box nightly backup target; songs (make_music)',
    services: [
      'Nightly backups: Jess state, HA config, calendars, budget, spreadsheets',
      'Songs: ACE-Step on the RTX 3090 (make_music)',
    ],
    power: 'always-on',
    // Nothing the orchestrator probes live runs here (ACE-Step is checked once
    // at startup), so status is "unknown" rather than a guessed "online".
    serviceKeys: [],
  },
] as const;

export const CAPABILITIES = [
  { icon: 'Mic', label: 'Voice Chat', desc: 'Dashboard mic + spoken replies' },
  { icon: 'Timer', label: 'Focus Timer', desc: 'Pomodoro + body doubling' },
  { icon: 'Calendar', label: 'Calendar', desc: 'Proactive scheduling' },
  { icon: 'Home', label: 'Smart Home', desc: 'Lights, climate, scenes' },
  { icon: 'Brain', label: 'Memory', desc: 'MemPalace — learns as you chat' },
  { icon: 'Search', label: 'Web Search', desc: 'Real-time answers' },
] as const;
