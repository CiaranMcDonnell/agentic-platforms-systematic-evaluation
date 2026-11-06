/**
 * Shaping a Langfuse trace for the viewers.
 *
 * One Langfuse trace holds every repeat of a platform/story in a run: the
 * harness opens one trace per pair and each repeat is a child
 * ``story-<id>`` span. The viewers score one execution, so ``scopeToRepeat``
 * cuts the tree down to that repeat's story span. It matches, in order of
 * preference, the span's ``execution_id`` metadata, its ``repeat_index``
 * metadata (both recorded by runs after 2026-11-06), then the repeat's
 * position among the story spans by start time (repeats run in order).
 *
 * Every tree is also sorted by start time (Langfuse returns siblings in no
 * useful order), and ``displayName`` turns framework span names into
 * readable ones.
 */
import type { LangfuseObservation, LangfuseTraceDetail } from './api';

const t = (s: string | null | undefined) => (s ? new Date(s).getTime() : 0);

export function sortTree(obs: LangfuseObservation[]): LangfuseObservation[] {
  return [...obs]
    .sort((a, b) => t(a.start_time) - t(b.start_time))
    .map((o) => ({ ...o, children: sortTree(o.children) }));
}

export const isStorySpan = (o: LangfuseObservation) => /^story-/.test(o.name ?? '');
export const stageOfSpan = (o: LangfuseObservation) => /^stage-(.+)$/.exec(o.name ?? '')?.[1] ?? null;

/** Story spans in start order, not descending into them. */
export function storySpans(obs: LangfuseObservation[]): LangfuseObservation[] {
  const out: LangfuseObservation[] = [];
  const walk = (list: LangfuseObservation[]) => {
    for (const o of list) {
      if (isStorySpan(o)) out.push(o);
      else walk(o.children);
    }
  };
  walk(obs);
  return out.sort((a, b) => t(a.start_time) - t(b.start_time));
}

export interface Scope {
  data: LangfuseTraceDetail;
  /** 1-based position of the shown repeat among the trace's story spans. */
  shown: number | null;
  count: number;
  /** How the repeat was matched; 'order' is inferred from start times. */
  matchedBy: 'execution_id' | 'repeat_index' | 'order' | null;
}

const endOf = (o: LangfuseObservation) => (o.end_time ? t(o.end_time) : t(o.start_time) + (o.latency_ms || 0));

/** Does this subtree contain a story span? */
function holdsStory(o: LangfuseObservation): boolean {
  return isStorySpan(o) || o.children.some(holdsStory);
}

/**
 * Some frameworks' spans lose their parent in transit (Google ADK's arrive
 * as top-level observations of the trace). Re-attach each such orphan to
 * the story span whose time window holds its start, under the stage span
 * that holds it; repeats and stages run one after another, so the windows
 * do not overlap.
 */
function adoptOrphans(obs: LangfuseObservation[]): LangfuseObservation[] {
  const roots = obs.filter(holdsStory);
  const orphans = obs.filter((o) => !holdsStory(o));
  if (!roots.length || !orphans.length) return obs;
  const stories = storySpans(roots);
  const placed = new Map<string, LangfuseObservation[]>(); // target span id -> adopted
  const left: LangfuseObservation[] = [];
  for (const o of orphans) {
    const at = t(o.start_time);
    const story = stories.find((s) => at >= t(s.start_time) && at <= endOf(s));
    if (!story) {
      left.push(o);
      continue;
    }
    const stage = story.children.find((c) => stageOfSpan(c) && at >= t(c.start_time) && at <= endOf(c));
    const target = (stage ?? story).id;
    placed.set(target, [...(placed.get(target) ?? []), o]);
  }
  const graft = (o: LangfuseObservation): LangfuseObservation => ({
    ...o,
    children: sortTree([...o.children.map(graft), ...(placed.get(o.id) ?? [])]),
  });
  return sortTree([...roots.map(graft), ...left]);
}

/** Sorted tree with orphaned spans re-attached (see ``adoptOrphans``). */
export const normaliseTree = (obs: LangfuseObservation[]) => adoptOrphans(sortTree(obs));

export function scopeToRepeat(
  data: LangfuseTraceDetail,
  opts: { repeatIndex?: number | null; executionId?: string | null },
): Scope {
  const sorted: LangfuseTraceDetail = { ...data, observations: normaliseTree(data.observations) };
  const stories = storySpans(sorted.observations);
  if (stories.length === 0) return { data: sorted, shown: null, count: 0, matchedBy: null };

  let i = -1;
  let matchedBy: Scope['matchedBy'] = null;
  if (opts.executionId) {
    i = stories.findIndex((s) => s.metadata?.execution_id === opts.executionId);
    if (i >= 0) matchedBy = 'execution_id';
  }
  if (i < 0 && opts.repeatIndex != null) {
    i = stories.findIndex((s) => Number(s.metadata?.repeat_index) === opts.repeatIndex);
    if (i >= 0) matchedBy = 'repeat_index';
  }
  if (i < 0) {
    i = Math.min(Math.max(opts.repeatIndex ?? 0, 0), stories.length - 1);
    matchedBy = 'order';
  }
  const story = stories[i];
  const tok = sumTokens([story]);
  return {
    data: {
      trace: {
        ...data.trace,
        timestamp: story.start_time ?? data.trace.timestamp,
        latency_ms: story.latency_ms,
        total_tokens: tok.total,
        cost: sumCost([story]),
      },
      observations: [story],
    },
    shown: i + 1,
    count: stories.length,
    matchedBy,
  };
}

// ── Totals ──────────────────────────────────────────────

export function walk(
  obs: LangfuseObservation[],
  fn: (o: LangfuseObservation, depth: number, ancestors: LangfuseObservation[]) => void,
  depth = 0,
  ancestors: LangfuseObservation[] = [],
): void {
  for (const o of obs) {
    fn(o, depth, ancestors);
    walk(o.children, fn, depth + 1, [...ancestors, o]);
  }
}

export function sumTokens(obs: LangfuseObservation[]) {
  let input = 0, output = 0, total = 0;
  walk(obs, (o) => {
    input += o.tokens.input;
    output += o.tokens.output;
    total += o.tokens.total;
  });
  return { input, output, total };
}

export function sumCost(obs: LangfuseObservation[]): number {
  let c = 0;
  walk(obs, (o) => (c += o.cost || 0));
  return c;
}

export function countWhere(obs: LangfuseObservation[], pred: (o: LangfuseObservation) => boolean): number {
  let n = 0;
  walk(obs, (o) => { if (pred(o)) n++; });
  return n;
}

export function models(obs: LangfuseObservation[]): string[] {
  const set = new Set<string>();
  walk(obs, (o) => { if (o.model) set.add(o.model); });
  return [...set];
}

// ── Kinds and names ─────────────────────────────────────

/**
 * What an observation is, the same way for every platform: OpenAI Agents
 * SDK traces tools as plain spans named ``tool-*``, CrewAI and ADK as tool
 * observations; agents appear as ``agent``/``invoke_agent``/``agent-*``/
 * ``*._execute_core``.
 */
export type Kind = 'llm' | 'tool' | 'agent' | 'other';
export function kindOf(o: LangfuseObservation): Kind {
  const n = o.name ?? '';
  if (o.type === 'generation') return 'llm';
  if (o.type === 'tool' || /^tool-/.test(n)) return 'tool';
  if (o.type === 'agent' || /^(invoke_agent |agent-)/.test(n) || /\._execute_core$/.test(n)) return 'agent';
  return 'other';
}

const titleCase = (s: string) => s.replace(/_/g, ' ').replace(/^./, (c) => c.toUpperCase());
const STAGE_KEYS = 'requirements|codegen|testing|deploy';
// "desmet_requirements_planner" -> "Planner"
const ROLE = new RegExp(`^(?:desmet_)?(?:(?:${STAGE_KEYS})_)?(.+)$`);
const roleOf = (id: string) => titleCase(ROLE.exec(id)?.[1] ?? id);

// LangGraph nodes that stand for an agent.
const LANGGRAPH_AGENT: Record<string, string> = {
  executor_node: 'Executor',
  executor: 'Executor',
  review: 'Reviewer',
  reviewer: 'Reviewer',
  plan: 'Planner',
  plan_node: 'Planner',
  planner: 'Planner',
};

/** The agent this span stands for, if any. */
export function agentLabel(o: LangfuseObservation): string | null {
  const n = o.name ?? '';
  let m: RegExpExecArray | null;
  if ((m = /^(.*)\._execute_core$/.exec(n))) return m[1];
  if ((m = /^(?:invoke_agent |agent-)(.+)$/.exec(n))) return roleOf(m[1]);
  if ((m = /^executor\.process (desmet_.+)$/.exec(n))) return roleOf(m[1]);
  // MAF's own orchestrator makes LLM calls too (the Magentic manager).
  if ((m = /^executor\.process (.+)$/.exec(n))) return titleCase(m[1]);
  if (LANGGRAPH_AGENT[n]) return LANGGRAPH_AGENT[n];
  if (o.type === 'agent' && n) return n;
  return null;
}

/** The agent an observation runs under: its nearest agent ancestor. */
export function agentOf(ancestors: LangfuseObservation[]): string | null {
  for (let k = ancestors.length - 1; k >= 0; k--) {
    const a = agentLabel(ancestors[k]);
    if (a) return a;
  }
  return null;
}

/** The pipeline stage an observation belongs to, from its ancestors. */
export function stageOf(ancestors: LangfuseObservation[], self?: LangfuseObservation): string | null {
  if (self) {
    const s = stageOfSpan(self);
    if (s) return s;
  }
  for (let k = ancestors.length - 1; k >= 0; k--) {
    const s = stageOfSpan(ancestors[k]);
    if (s) return s;
  }
  return null;
}

/** Readable name for any platform's span ("invoke_agent desmet_requirements_planner" -> "Planner"). */
export function displayName(o: LangfuseObservation, ancestors: LangfuseObservation[] = []): string {
  const n = o.name || 'unnamed';
  let m: RegExpExecArray | null;
  if ((m = /^story-(.+)$/.exec(n))) return `Execution · ${m[1]}`;
  if ((m = /^stage-(.+)$/.exec(n))) return `Stage · ${STAGE_LABEL[m[1]] ?? m[1]}`;
  if (kindOf(o) === 'llm') {
    const agent = agentOf(ancestors);
    return agent ? `LLM · ${agent}` : 'LLM call';
  }
  const agent = agentLabel(o);
  if (agent) return agent;
  if (/^Crew_[0-9a-f-]{8,}\.kickoff$/i.test(n)) return 'Crew kickoff';
  if (/^Crew_[0-9a-f-]{8,}/i.test(n)) return 'Crew';
  if ((m = /^tool-(.+)$/.exec(n))) return m[1];
  if ((m = /^(.+)\.run$/.exec(n)) && kindOf(o) === 'tool') return m[1];
  if (/^edge_group\.process/.test(n)) return 'Edge group';
  if (n === 'message.send') return 'Message';
  if (/^workflow(\.run)?$/.test(n)) return 'Workflow';
  if ((m = /^workflow\.(.+)$/.exec(n))) return `Workflow ${m[1]}`;
  // LangGraph names each stage's compiled graph desmet-langgraph-<stage>.
  if (new RegExp(`^desmet-[a-z_]+-(?:${STAGE_KEYS})$`).test(n)) return 'Graph';
  if (n === 'tool_node') return 'Tool node';
  if ((m = /^route_(.+)$/.exec(n))) return `Route · ${m[1].replace(/_/g, ' ')}`;
  if (n === 'LangGraph') return 'Graph';
  if (/^desmet-single-/.test(n)) return 'Run';
  return n;
}

// ── Stages ──────────────────────────────────────────────

export const STAGE_LABEL: Record<string, string> = {
  requirements: 'requirements',
  codegen: 'code generation',
  testing: 'testing',
  deploy: 'deploy',
};

/** One blue ramp in pipeline order, as in the paper's stage chart, lightened
 * so the last stage still shows on the dark UI. */
export const STAGE_COLOUR: Record<string, string> = {
  requirements: '#c7dcf7',
  codegen: '#8bb8ee',
  testing: '#4f93e3',
  deploy: '#2a6cc9',
};

export function fmtMs(ms: number): string {
  if (ms < 1) return `${ms.toFixed(1)} ms`;
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`;
  const m = Math.floor(ms / 60_000);
  const s = Math.round((ms % 60_000) / 1000);
  return `${m} m ${s} s`;
}
