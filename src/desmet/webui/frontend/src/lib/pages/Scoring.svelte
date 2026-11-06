<script lang="ts">
  import { onMount } from 'svelte';
  import { get } from 'svelte/store';
  import { scoringTarget, selectedResultsRunId } from '../stores';
  import {
    fetchRubric, fetchStoryScore, submitScore,
    fetchLangSmithStatus, fetchAvailability, fetchScoringQueue,
  } from '../api';
  import type { AvailabilityData, ScoringRubric, StoryScoreData, ScoringQueueData, ScoringQueueItem } from '../api';
  import TraceViewer from '../components/TraceViewer.svelte';
  import LangSmithTraceViewer from '../components/LangSmithTraceViewer.svelte';
  import ExecutionView from '../components/ExecutionView.svelte';
  import ScoringQueue from '../components/ScoringQueue.svelte';

  let rubric = $state<ScoringRubric | null>(null);

  let selectedPlatform = $state('');
  let selectedStory = $state('');
  let scoreData = $state<StoryScoreData | null>(null);
  // null = not set yet (a manual dimension awaiting review).
  let scores = $state<Record<string, number | null>>({});
  let notes = $state<Record<string, string>>({});
  let saving = $state(false);
  let saveMsg = $state('');
  let loadingScore = $state(false);
  let selectedRepeat = $state<number | null>(null);
  let activeTab = $state<'langfuse' | 'langsmith' | 'graph'>('langfuse');
  let langsmithAvailable = $state<boolean | null>(null);
  let availability = $state<AvailabilityData | null>(null);

  // Review queue: the day's executions grouped by model, across runs.
  let queue = $state<ScoringQueueData | null>(null);
  let queueDay = $state<string | null>(null);
  let excludedRuns = $state(new Set<string>());
  let selectedItem = $state<ScoringQueueItem | null>(null);
  // The run the form reads and saves; pinned to the picked item.
  let selectedRun = $state<string | null>(null);

  let manualDims = $derived(queue?.manual_dimensions ?? ['autonomy']);

  async function loadQueue() {
    try {
      queue = await fetchScoringQueue(queueDay);
      if (!queueDay) queueDay = queue.day;
    } catch {
      queue = null;
    }
  }

  function changeDay(day: string) {
    queueDay = day;
    excludedRuns = new Set();
    loadQueue();
  }

  function pickItem(item: ScoringQueueItem) {
    selectedItem = item;
    selectedRun = item.run_id;
    // Point the rest of the dashboard (trace views, header) at this run.
    selectedResultsRunId.set(item.run_id);
    selectedPlatform = item.platform_id;
    selectedStory = item.story_id;
    selectedRepeat = item.repeat_index;
    loadScore();
  }

  // Next unscored item after the current one, in queue order.
  function nextToScore(): ScoringQueueItem | null {
    const items = (queue?.groups ?? []).flatMap((g) => g.items)
      .filter((i) => i.ran && !excludedRuns.has(i.run_id));
    const at = items.findIndex((i) => i.execution_id === selectedItem?.execution_id);
    const rest = [...items.slice(at + 1), ...items.slice(0, Math.max(at, 0))];
    return rest.find((i) => !i.scored) ?? null;
  }

  // Which platform/story pairs have a run (or at least a trace), so the
  // picker can say so before anything is picked.
  async function loadAvailability() {
    try {
      availability = await fetchAvailability();
    } catch {
      availability = null;
    }
  }

  $effect(() => {
    void $selectedResultsRunId;
    loadAvailability();
  });

  onMount(async () => {
    loadQueue();
    const rub = await fetchRubric();
    rubric = rub;
    // init scores
    if (rubric) {
      for (const dim of rubric.dimensions) {
        scores[dim] = 0;
        notes[dim] = '';
      }
    }
    // Pre-select from navigation hint (e.g. "Score this" from Story Detail)
    const target = get(scoringTarget);   // get() reads store value imperatively
    if (target) {
      selectedRun = get(selectedResultsRunId);
      selectedPlatform = target.platform_id;
      selectedStory = target.story_id;
      selectedRepeat = target.repeat_index ?? null;
      scoringTarget.set(null);
      await loadScore();
    }
  });

  let loadSeq = 0;

  async function loadScore() {
    if (!selectedPlatform || !selectedStory) return;
    const seq = ++loadSeq;
    saveMsg = '';
    loadingScore = true;
    // Drop the old form so evidence/scores can never be saved onto another repeat.
    scoreData = null;
    let data = await fetchStoryScore(selectedPlatform, selectedStory, selectedRepeat, selectedRun ?? undefined);
    const repeats = data?.repeat_indices ?? [];
    if (selectedRepeat === null && repeats.length > 1) {
      // Repeats are scored one at a time; default to the first that exists.
      selectedRepeat = repeats[0];
      if (repeats[0] !== 0) data = await fetchStoryScore(selectedPlatform, selectedStory, selectedRepeat, selectedRun ?? undefined);
    }
    if (seq !== loadSeq) return;  // superseded by a newer selection
    scoreData = data;
    loadingScore = false;
    // Lazy-check LangSmith only when relevant (langgraph + has run ID)
    if (selectedPlatform === 'langgraph' && scoreData?.langsmith_run_id && langsmithAvailable === null) {
      fetchLangSmithStatus().then(s => langsmithAvailable = s.available).catch(() => langsmithAvailable = false);
    }
    // Start from the stored values: most dimensions are filled
    // automatically, and resetting them to 0 would overwrite them on save.
    if (rubric) {
      const stored = scoreData?.scores ?? {};
      const storedNotes = scoreData?.notes ?? {};
      for (const dim of rubric.dimensions) {
        const v = stored[dim];
        scores[dim] = v === undefined || v === null ? null : v;
        notes[dim] = storedNotes[dim] ?? '';
      }
    }
    // Default tab: use langfuse if trace data exists, otherwise fall back to graph
    if (scoreData && !scoreData.langfuse_trace_id && !scoreData.trace?.messages?.length) {
      activeTab = 'graph';
    } else {
      activeTab = 'langfuse';
    }
  }

  let missingManual = $derived(manualDims.filter((d) => scores[d] === null || scores[d] === undefined));

  async function handleSave() {
    if (missingManual.length) return;
    saving = true;
    saveMsg = '';
    // Submit only dimensions that have a value; never write a placeholder.
    const set: Record<string, number> = {};
    for (const [dim, v] of Object.entries(scores)) if (v !== null && v !== undefined) set[dim] = v;
    try {
      await submitScore({
        platform_id: selectedPlatform,
        story_id: selectedStory,
        scores: set,
        notes,
        ...(selectedRepeat !== null ? { repeat_index: selectedRepeat } : {}),
      }, selectedRun ?? undefined);
      loadAvailability();
      await loadQueue();
      const next = selectedItem ? nextToScore() : null;
      if (next) {
        pickItem(next);  // clears the message as it loads; set it after
        saveMsg = `Saved · now: ${next.platform_name} r${next.repeat}`;
      } else {
        saveMsg = 'Saved';
      }
    } catch {
      saveMsg = 'Error saving';
    }
    saving = false;
  }

  const dimLabels: Record<string, string> = {
    pipeline_completeness: 'Pipeline Completeness',
    tool_integration: 'Tool Integration',
    error_recovery: 'Error Recovery',
    time_efficiency: 'Time Efficiency',
    autonomy: 'Autonomy',
    trace_quality: 'Trace Quality',
  };

  const FM_KEYS = [
    'tokens_per_stage',
    'iteration_ratio',
    'first_action_latency_ms',
    'redundant_tool_call_rate',
    'tool_failure_rate',
    'framework_overhead_ms',
  ] as const;

  const FM_LABELS: Record<string, string> = {
    tokens_per_stage: 'Tokens / Stage',
    iteration_ratio: 'Iteration Ratio',
    first_action_latency_ms: 'First-Action Latency',
    redundant_tool_call_rate: 'Redundant Calls',
    tool_failure_rate: 'Tool Failure Rate',
    framework_overhead_ms: 'Framework Overhead',
  };

  function fmFormat(key: string, val: number | null | undefined): string {
    if (val === null || val === undefined) return 'N/A';
    if (key === 'tokens_per_stage') return val.toLocaleString();
    if (key === 'iteration_ratio' || key === 'redundant_tool_call_rate' || key === 'tool_failure_rate') {
      return (val * 100).toFixed(1) + '%';
    }
    if (key === 'first_action_latency_ms' || key === 'framework_overhead_ms') {
      return val.toLocaleString() + ' ms';
    }
    return String(val);
  }

  function hasFmData(fm: Record<string, number | null> | undefined): boolean {
    if (!fm) return false;
    return Object.values(fm).some(v => v !== null && v !== undefined);
  }
</script>

<div>
  <h1 style="margin-bottom: 20px;">Scoring</h1>

  <div class="layout">
  <aside class="queue-pane">
    <ScoringQueue
      {queue}
      selectedId={selectedItem?.execution_id ?? null}
      bind:excludedRuns
      day={queueDay}
      onday={changeDay}
      onselect={pickItem}
    />
  </aside>

  <section class="work-pane">
  {#if scoreData && rubric}
    {#if selectedItem}
      <div class="target">
        <span class="t-name">{selectedItem.platform_name}</span>
        <span class="t-meta">{selectedItem.story_id} · repeat {selectedItem.repeat}</span>
        <span class="t-run mono" title="Run {selectedItem.run_id}">run {selectedItem.run_id.slice(0, 8)}</span>
      </div>
    {/if}
    {#if !selectedItem && (scoreData.repeat_indices?.length ?? 0) > 1}
      <div style="margin-bottom: 28px; max-width: 240px;">
        <label class="label" for="score-repeat">Repeat</label>
        <select id="score-repeat" class="input" bind:value={selectedRepeat} onchange={loadScore}>
          {#each scoreData.repeat_indices ?? [] as r}
            <option value={r}>Repeat {r + 1}</option>
          {/each}
        </select>
      </div>
    {/if}
    <!-- Execution Evidence -->
    <div style="display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 28px;">
      <div class="card">
        <div class="stat-label">Wall Clock</div>
        <div class="stat-number">{scoreData.wall_clock_seconds?.toFixed(1) ?? '—'}s</div>
      </div>
      <div class="card">
        <div class="stat-label">Iterations</div>
        <div class="stat-number">{scoreData.iterations ?? '—'}</div>
      </div>
      <div class="card">
        <div class="stat-label">Tool Calls</div>
        <div class="stat-number">{scoreData.tool_calls ?? '—'}</div>
      </div>
      <div class="card">
        <div class="stat-label">Success</div>
        <div class="stat-number">
          {#if scoreData.success === true}
            <span style="color: var(--green);">Yes</span>
          {:else if scoreData.success === false}
            <span style="color: var(--red);">No</span>
          {:else}
            —
          {/if}
        </div>
      </div>
    </div>

    <!-- Framework Metrics card (read-only, informational) -->
    {#if hasFmData(scoreData.framework_metrics)}
      <div class="card fm-card" style="margin-bottom: 28px;">
        <h2 style="font-size: 13px; font-weight: 600; margin-bottom: 12px; color: var(--text-1);">Automated Framework Metrics</h2>
        <div class="fm-grid">
          {#each FM_KEYS as key}
            <div class="fm-item">
              <span class="fm-label">{FM_LABELS[key]}</span>
              <span class="fm-value mono">{fmFormat(key, scoreData.framework_metrics?.[key])}</span>
            </div>
          {/each}
        </div>
      </div>
    {/if}

    <!-- Rubric form -->
    <div class="card" style="margin-bottom: 28px;">
      <h2 style="font-size: 14px; font-weight: 600; margin-bottom: 20px;">DESMET Rubric (0–3)</h2>
      {#each rubric.dimensions as dim}
        <div style="margin-bottom: 20px;">
          <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px;">
            <span style="font-size: 13px; font-weight: 500;">
              {dimLabels[dim] || dim}
              {#if manualDims.includes(dim)}
                <span class="tag manual" title="Scored by the evaluator">manual</span>
              {:else}
                <span class="tag" title="Filled automatically; adjust if the trace says otherwise">auto</span>
              {/if}
            </span>
            <span class="mono" style="font-size: 14px; font-weight: 600; color: var(--text-0);">{scores[dim] ?? '—'}</span>
          </div>

          <!-- Level descriptions -->
          <div style="display: grid; grid-template-columns: repeat(4, 1fr); gap: 4px; margin-bottom: 8px;">
            {#each [0, 1, 2, 3] as lvl}
              <button
                class="score-level"
                class:active={scores[dim] === lvl}
                onclick={() => scores[dim] = lvl}
              >
                <span class="score-level-num">{lvl}</span>
                <span class="score-level-desc">{rubric.rubric[dim]?.[String(lvl)] || ''}</span>
              </button>
            {/each}
          </div>

          <input
            type="text"
            class="input"
            placeholder="Notes (optional)…"
            bind:value={notes[dim]}
            style="font-size: 12px;"
          />
        </div>
      {/each}

      <div style="display: flex; align-items: center; gap: 12px; margin-top: 16px;">
        <button class="btn btn-primary" onclick={handleSave} disabled={saving || missingManual.length > 0}
          title={missingManual.length ? `Set ${missingManual.map((d) => dimLabels[d] || d).join(', ')} first` : ''}>
          {saving ? 'Saving…' : selectedItem ? 'Save and next' : 'Save Scores'}
        </button>
        {#if missingManual.length && !saveMsg}
          <span style="font-size: 12px; color: var(--text-2);">Set {missingManual.map((d) => dimLabels[d] || d).join(', ')} to save</span>
        {/if}
        {#if saveMsg}
          <span style="font-size: 12px; color: {saveMsg === 'Saved' ? 'var(--green)' : 'var(--red)'};">{saveMsg}</span>
        {/if}
      </div>
    </div>

    <!-- Trace / Agent Graph -->
    {@const showLangSmithTab =
      selectedPlatform === 'langgraph' &&
      !!scoreData.langsmith_run_id &&
      langsmithAvailable === true}
    {@const hasLangfuseData = !!(scoreData.langfuse_trace_id || scoreData.trace?.messages?.length)}
    <div>
      <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px;">
        <h2 style="font-size: 14px; font-weight: 600;">Execution Trace</h2>
        <div class="trace-tabs">
          {#if hasLangfuseData}
            <button class="trace-tab" class:active={activeTab === 'langfuse'}
              onclick={() => activeTab = 'langfuse'}>{scoreData.langfuse_trace_id ? 'Langfuse Trace' : 'Local Trace'}</button>
          {/if}
          {#if showLangSmithTab}
            <button class="trace-tab" class:active={activeTab === 'langsmith'}
              onclick={() => activeTab = 'langsmith'}>LangSmith Graph</button>
          {/if}
          <button class="trace-tab" class:active={activeTab === 'graph'}
            onclick={() => activeTab = 'graph'}>Agent Graph</button>
        </div>
      </div>
      {#if scoreData.trace && scoreData.trace_matched === false}
        <div class="trace-warn">
          This run's own trace file is not on disk, so local trace data here is the newest file for
          this platform and story and may come from another run.
          {#if scoreData.langfuse_trace_id}The Langfuse trace is this run's own.{/if}
        </div>
      {/if}

      {#if activeTab === 'graph'}
        <ExecutionView platformId={selectedPlatform} storyId={selectedStory} langfuseTraceId={scoreData.langfuse_trace_id} repeatIndex={selectedRepeat ?? 0} availability={availability?.platforms ?? null} />
      {:else if showLangSmithTab && activeTab === 'langsmith'}
        <LangSmithTraceViewer runId={scoreData.langsmith_run_id!} />
      {:else if scoreData.langfuse_trace_id}
        <TraceViewer langfuseTraceId={scoreData.langfuse_trace_id} />
      {:else if scoreData.trace?.messages?.length}
        <TraceViewer messages={scoreData.trace.messages} />
      {:else}
        <div class="card" style="padding: 32px; color: var(--text-2); text-align: center; font-size: 13px;">
          No trace data available. Select the Agent Graph tab to view agent interactions.
        </div>
      {/if}
    </div>
  {:else if loadingScore}
    <div class="card" style="padding: 48px; color: var(--text-2); text-align: center;">Loading score data…</div>
  {:else if selectedPlatform && selectedStory && scoreData && !scoreData.found}
    <div class="card" style="padding: 48px; color: var(--text-2); text-align: center;">
      No execution data found for this platform/story combination.
    </div>
  {:else if !selectedPlatform || !selectedStory}
    <div class="card" style="padding: 48px; color: var(--text-2); text-align: center;">
      Pick an execution from the review queue. Its rubric, evidence and trace open here; after you save, the next one opens.
    </div>
  {/if}
  </section>
  </div>
</div>

<style>
  /* Queue on the left (scrolls on its own), work on the right. */
  .layout {
    display: grid;
    grid-template-columns: minmax(340px, 420px) 1fr;
    gap: 20px;
    align-items: start;
  }
  .queue-pane {
    position: sticky;
    top: 12px;
    height: calc(100vh - 120px);
  }
  .work-pane {
    min-width: 0;
  }
  @media (max-width: 1100px) {
    .layout {
      grid-template-columns: 1fr;
    }
    .queue-pane {
      position: static;
      height: 420px;
    }
  }
  .target {
    display: flex;
    align-items: baseline;
    gap: 12px;
    margin-bottom: 16px;
  }
  .t-name {
    font-size: 18px;
    font-weight: 600;
    color: var(--text-0);
  }
  .t-meta {
    font-size: 13px;
    color: var(--text-1);
  }
  .t-run {
    margin-left: auto;
    font-size: 11px;
    color: var(--text-2);
  }
  .tag {
    margin-left: 8px;
    font-size: 10px;
    font-weight: 500;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    padding: 1px 6px;
    border-radius: 3px;
    border: 1px solid var(--border-hover);
    color: var(--text-2);
    vertical-align: middle;
  }
  .tag.manual {
    color: var(--yellow);
    border-color: color-mix(in srgb, var(--yellow) 50%, transparent);
  }
  .fm-card {
    background: var(--bg-1);
    border: 1px solid var(--border);
  }
  .fm-grid {
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 8px 16px;
  }
  .fm-item {
    display: flex;
    flex-direction: column;
    gap: 2px;
  }
  .fm-label {
    font-size: 10px;
    color: var(--text-2);
    text-transform: uppercase;
    letter-spacing: 0.04em;
  }
  .fm-value {
    font-size: 13px;
    color: var(--text-1);
  }

  .score-level {
    display: flex; flex-direction: column; gap: 2px;
    padding: 8px; border-radius: 4px; cursor: pointer;
    border: 1px solid var(--border); background: var(--bg-1);
    text-align: left; transition: all 0.15s;
  }
  .score-level:hover { border-color: var(--border-hover); }
  .score-level.active { border-color: var(--text-0); background: var(--bg-2); }
  .score-level-num { font-family: var(--mono); font-size: 12px; font-weight: 700; color: var(--text-0); }
  .score-level-desc { font-size: 10px; color: var(--text-2); line-height: 1.3; }
  .trace-warn {
    margin-bottom: 12px;
    padding: 8px 12px;
    font-size: 12px;
    color: var(--yellow);
    background: color-mix(in srgb, var(--yellow) 8%, transparent);
    border: 1px solid color-mix(in srgb, var(--yellow) 35%, transparent);
    border-radius: 6px;
  }

  .trace-tabs {
    display: flex;
    gap: 4px;
    background: var(--bg-2);
    border-radius: 6px;
    padding: 3px;
  }
  .trace-tab {
    padding: 5px 14px;
    font-size: 12px;
    font-family: var(--sans);
    font-weight: 500;
    border: none;
    border-radius: 4px;
    background: transparent;
    color: var(--text-2);
    cursor: pointer;
    transition: background 0.1s, color 0.1s;
  }
  .trace-tab.active {
    background: var(--bg-0, #fff);
    color: var(--text-0);
    box-shadow: 0 1px 3px rgba(0,0,0,0.1);
  }
</style>
