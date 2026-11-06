// bun test src/lib/traceModel.test.ts
import { describe, expect, test } from 'bun:test';
import type { LangfuseObservation, LangfuseTraceDetail } from './api';
import { displayName, scopeToRepeat, sortTree, countWhere } from './traceModel';

function ob(name: string, start: number, children: LangfuseObservation[] = [], extra: Partial<LangfuseObservation> = {}): LangfuseObservation {
  return {
    id: `${name}@${start}`,
    name,
    type: 'span',
    start_time: new Date(Date.UTC(2026, 10, 6, 0, 0, start)).toISOString(),
    end_time: null,
    latency_ms: 1000,
    model: null,
    tokens: { input: 0, output: 0, total: 0 },
    cost: 0,
    level: 'DEFAULT',
    status_message: null,
    children,
    ...extra,
  };
}

const llm = (start: number) => ob('llm-call', start, [], { type: 'generation', tokens: { input: 10, output: 5, total: 15 } });

// Three repeats under one root, returned out of order (as Langfuse does).
function trace(meta = false): LangfuseTraceDetail {
  const story = (i: number, start: number, calls: number) =>
    ob('story-US-001', start, Array.from({ length: calls }, (_, k) => llm(start + k + 1)),
      meta ? { metadata: { repeat_index: i, execution_id: `e${i}` } } : {});
  return {
    trace: { id: 't', name: 'desmet-single-p-US-001', timestamp: '', total_tokens: 0, latency_ms: 9000, cost: 0, tags: [], metadata: {} },
    observations: [ob('desmet-single-p-US-001', 0, [story(2, 300, 3), story(0, 100, 1), story(1, 200, 2)])],
  };
}

const calls = (t: LangfuseTraceDetail) => countWhere(t.observations, (o) => o.type === 'generation');

describe('scopeToRepeat', () => {
  test('falls back to start order when spans carry no repeat', () => {
    for (const [r, n] of [[0, 1], [1, 2], [2, 3]]) {
      const s = scopeToRepeat(trace(), { repeatIndex: r });
      expect([s.shown, s.count, s.matchedBy]).toEqual([r + 1, 3, 'order']);
      expect(calls(s.data)).toBe(n);
    }
  });

  test('prefers execution_id, then repeat_index metadata', () => {
    expect(scopeToRepeat(trace(true), { executionId: 'e2', repeatIndex: 0 }).matchedBy).toBe('execution_id');
    const s = scopeToRepeat(trace(true), { repeatIndex: 1 });
    expect([s.matchedBy, calls(s.data)]).toEqual(['repeat_index', 2]);
  });

  test('a trace without story spans is returned whole, sorted', () => {
    const t: LangfuseTraceDetail = { ...trace(), observations: [ob('b', 2), ob('a', 1)] };
    const s = scopeToRepeat(t, { repeatIndex: 0 });
    expect([s.count, s.data.observations.map((o) => o.name)]).toEqual([0, ['a', 'b']]);
  });
});

test('sortTree orders siblings by start time', () => {
  const tree = sortTree([ob('late', 5), ob('early', 1, [ob('c2', 4), ob('c1', 2)])]);
  expect(tree.map((o) => o.name)).toEqual(['early', 'late']);
  expect(tree[0].children.map((o) => o.name)).toEqual(['c1', 'c2']);
});

test('displayName makes framework span names readable', () => {
  const agent = ob('Technical Lead._execute_core', 0);
  expect(displayName(ob('story-US-001', 0))).toBe('Execution · US-001');
  expect(displayName(ob('stage-codegen', 0))).toBe('Stage · code generation');
  expect(displayName(agent)).toBe('Technical Lead');
  expect(displayName(ob('Crew_8454b7d3-afe3-48ba-9035-25bdeb987e7e.kickoff', 0))).toBe('Crew kickoff');
  expect(displayName(ob('write_file.run', 0))).toBe('write_file');
  expect(displayName(llm(1), [agent])).toBe('LLM · Technical Lead');
  expect(displayName(llm(1))).toBe('LLM call');
});
