/**
 * The six rubric dimensions (0–3 each) as the UI names and explains them.
 * One place for labels, help text and the score colour scale, so tables,
 * pills and legends agree.
 */

export interface RubricDim {
  id: string;
  /** Column header / pill label: one readable word. */
  short: string;
  full: string;
  /** What the dimension measures, shown as a tooltip. */
  help: string;
}

export const RUBRIC_DIMS: RubricDim[] = [
  {
    id: 'pipeline_completeness',
    short: 'Pipeline',
    full: 'Pipeline completeness',
    help: 'Share of the four stages that passed; runs are unattended, so none is bridged by hand (derived from the outcome)',
  },
  {
    id: 'tool_integration',
    short: 'Tools',
    full: 'Tool integration',
    help: 'Tool-call reliability and argument correctness (auto-seeded from the trace)',
  },
  {
    id: 'error_recovery',
    short: 'Errors',
    full: 'Error recovery',
    help: 'Detects, diagnoses and retries on tool or build failures (auto-seeded from the trace)',
  },
  {
    id: 'time_efficiency',
    short: 'Time',
    full: 'Time efficiency',
    help: 'Wall-clock time and tokens against the scenario budgets, 300 s and 100k tokens for US-001 (derived from the outcome)',
  },
  {
    id: 'autonomy',
    short: 'Autonomy',
    full: 'Autonomy',
    help: 'Inverse of the human interventions needed. Manual: unattended runs log no interventions, so the evaluator judges it from the trace',
  },
  {
    id: 'trace_quality',
    short: 'Trace',
    full: 'Trace quality',
    help: 'Completeness of the trace: messages, tool calls, tokens, timing (auto-seeded from the trace)',
  },
];

export const RUBRIC_MAX = 3;

/** Score colour: red 0, amber 1, lime 2, green 3 (averages round to the nearest level). */
export const SCORE_LEVELS = [
  { level: 0, colour: '#ef4444', label: '0' },
  { level: 1, colour: '#f59e0b', label: '1' },
  { level: 2, colour: '#84cc16', label: '2' },
  { level: 3, colour: '#22c55e', label: '3' },
];

export type Score = number | null | undefined;

export function isScored(s: Score): s is number {
  return s !== null && s !== undefined;
}

export function scoreColour(s: Score): string | null {
  if (!isScored(s)) return null;
  const level = Math.max(0, Math.min(RUBRIC_MAX, Math.round(s)));
  return SCORE_LEVELS[level].colour;
}

/** "3", "2.8": integers plain, averages to one decimal. */
export function fmtScore(s: Score): string {
  if (!isScored(s)) return '';
  return Number.isInteger(s) ? String(s) : s.toFixed(1);
}

/** "agent_sdk_runtime" -> "Agent SDK runtime". */
export function fmtCategory(c: string | null | undefined): string {
  if (!c) return '';
  const words = c.split('_').map((w) => (w === 'sdk' ? 'SDK' : w));
  const s = words.join(' ');
  return s.charAt(0).toUpperCase() + s.slice(1);
}
