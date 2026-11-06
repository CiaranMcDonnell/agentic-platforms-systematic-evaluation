// bun test src/lib/traceModel.test.ts
import { describe, expect, test } from 'bun:test';
import type { LangfuseObservation, LangfuseTraceDetail } from './api';
import { displayName, scopeToRepeat, sortTree, countWhere, kindOf } from './traceModel';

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
  // CrewAI tool spans have type 'tool'; '.run' is only stripped from tools (MAF has workflow.run).
  expect(displayName(ob('write_file.run', 0, [], { type: 'tool' }))).toBe('write_file');
  expect(displayName(llm(1), [agent])).toBe('LLM · Technical Lead');
  expect(displayName(llm(1))).toBe('LLM call');
});

test('orphaned top-level spans join the repeat and stage whose window holds them (Google ADK)', () => {
  const stage = (name: string, start: number) => ob(name, start, [], { latency_ms: 50_000 });
  const story = (start: number) =>
    ob('story-US-001', start, [stage('stage-requirements', start), stage('stage-codegen', start + 60)], { latency_ms: 120_000 });
  const data: LangfuseTraceDetail = {
    trace: { id: 't', name: 'r', timestamp: '', total_tokens: 0, latency_ms: 0, cost: 0, tags: [], metadata: {} },
    observations: [
      ob('desmet-single-google_adk-US-001', 0, [story(0), story(200)]),
      ob('invoke_agent desmet_codegen_executor', 70, [llm(71)]),   // repeat 1, codegen
      ob('invoke_agent desmet_requirements_planner', 205, [llm(206), llm(207)]), // repeat 2
    ],
  };
  const r1 = scopeToRepeat(data, { repeatIndex: 0 });
  expect(calls(r1.data)).toBe(1);
  const codegen = r1.data.observations[0].children.find((c) => c.name === 'stage-codegen')!;
  expect(codegen.children.map((c) => c.name)).toEqual(['invoke_agent desmet_codegen_executor']);
  expect(calls(scopeToRepeat(data, { repeatIndex: 1 }).data)).toBe(2);
});

test('kinds and names agree across platforms', () => {
  const oaTool = ob('tool-write_file', 0);
  expect(kindOf(oaTool)).toBe('tool');                       // OpenAI Agents: tools as plain spans
  expect(displayName(oaTool)).toBe('write_file');
  const maf = ob('invoke_agent desmet_requirements_manager', 0, [], { type: 'agent' });
  expect(displayName(maf)).toBe('Manager');
  expect(displayName(ob('chat google/gemini-3.8-flash', 0, [], { type: 'generation' }), [maf])).toBe('LLM · Manager');
  expect(displayName(ob('executor.process magentic_orchestrator', 0))).toBe('Magentic orchestrator');
  expect(displayName(ob('workflow.run', 0))).toBe('Workflow');
  expect(displayName(ob('agent-desmet_testing_executor', 0))).toBe('Executor');  // OpenAI Agents
  expect(displayName(ob('call_llm', 0, [], { type: 'generation' }), [ob('invoke_agent desmet_deploy_executor', 0)])).toBe('LLM · Executor'); // ADK
  expect(displayName(ob('desmet-langgraph-requirements', 0))).toBe('Graph');
  expect(displayName(ob('ChatOpenAI', 0, [], { type: 'generation' }), [ob('executor_node', 0)])).toBe('LLM · Executor'); // LangGraph
});
