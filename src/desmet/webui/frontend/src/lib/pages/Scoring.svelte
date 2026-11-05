<script lang="ts">
  import { onMount } from 'svelte';
  import { get } from 'svelte/store';
  import { scoringTarget, selectedResultsRunId } from '../stores';
  import {
    fetchRubric, fetchStoryScore, submitScore,
    fetchLangSmithStatus, fetchAvailability,
  } from '../api';
  import type { AvailabilityData, ScoringRubric, StoryScoreData } from '../api';
  import { store } from '../data.svelte';
  import TraceViewer from '../components/TraceViewer.svelte';
  import LangSmithTraceViewer from '../components/LangSmithTraceViewer.svelte';
  import ExecutionView from '../components/ExecutionView.svelte';
  import ScoringPicker from '../components/ScoringPicker.svelte';

  let rubric = $state<ScoringRubric | null>(null);

  let selectedPlatform = $state('');
  let selectedStory = $state('');
  let scoreData = $state<StoryScoreData | null>(null);
  let scores = $state<Record<string, number>>({});
  let notes = $state<Record<string, string>>({});
  let saving = $state(false);
  let saveMsg = $state('');
  let loadingScore = $state(false);
  let selectedRepeat = $state<number | null>(null);
  let activeTab = $state<'langfuse' | 'langsmith' | 'graph'>('langfuse');
  let langsmithAvailable = $state<boolean | null>(null);
  let availability = $state<AvailabilityData | null>(null);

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

  function pickTarget(platformId: string, storyId: string) {
    if (platformId === selectedPlatform && storyId === selectedStory) return;
    selectedPlatform = platformId;
    selectedStory = storyId;
    onTargetChange();
  }

  onMount(async () => {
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
      selectedPlatform = target.platform_id;
      selectedStory = target.story_id;
      selectedRepeat = target.repeat_index ?? null;
      scoringTarget.set(null);
      await loadScore();
    }
  });

  // Platform/story change: forget the repeat and load the story's first one.
  function onTargetChange() {
    selectedRepeat = null;
    return loadScore();
  }

  let loadSeq = 0;

  async function loadScore() {
    if (!selectedPlatform || !selectedStory) return;
    const seq = ++loadSeq;
    saveMsg = '';
    loadingScore = true;
    // Drop the old form so evidence/scores can never be saved onto another repeat.
    scoreData = null;
    let data = await fetchStoryScore(selectedPlatform, selectedStory, selectedRepeat);
    const repeats = data?.repeat_indices ?? [];
    if (selectedRepeat === null && repeats.length > 1) {
      // Repeats are scored one at a time; default to the first that exists.
      selectedRepeat = repeats[0];
      if (repeats[0] !== 0) data = await fetchStoryScore(selectedPlatform, selectedStory, selectedRepeat);
    }
    if (seq !== loadSeq) return;  // superseded by a newer selection
    scoreData = data;
    loadingScore = false;
    // Lazy-check LangSmith only when relevant (langgraph + has run ID)
    if (selectedPlatform === 'langgraph' && scoreData?.langsmith_run_id && langsmithAvailable === null) {
      fetchLangSmithStatus().then(s => langsmithAvailable = s.available).catch(() => langsmithAvailable = false);
    }
    if (scoreData?.scored && scoreData.scores) {
      scores = { ...scoreData.scores };
      notes = { ...(scoreData.notes || {}) };
    } else if (rubric) {
      for (const dim of rubric.dimensions) {
        scores[dim] = 0;
        notes[dim] = '';
      }
    }
    // Default tab: use langfuse if trace data exists, otherwise fall back to graph
    if (scoreData && !scoreData.langfuse_trace_id && !scoreData.trace?.messages?.length) {
      activeTab = 'graph';
    } else {
      activeTab = 'langfuse';
    }
  }

  async function handleSave() {
    saving = true;
    saveMsg = '';
    try {
      await submitScore({
        platform_id: selectedPlatform,
        story_id: selectedStory,
        scores,
        notes,
        ...(selectedRepeat !== null ? { repeat_index: selectedRepeat } : {}),
      });
      saveMsg = 'Saved';
      loadAvailability();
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
  <h1 style="margin-bottom: 28px;">Scoring</h1>

  <ScoringPicker
    platforms={store.platforms}
    stories={store.stories}
    availability={availability?.platforms ?? null}
    {selectedPlatform}
    {selectedStory}
    onselect={pickTarget}
  />

  {#if scoreData && rubric}
    {#if (scoreData.repeat_indices?.length ?? 0) > 1}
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
            <span style="font-size: 13px; font-weight: 500;">{dimLabels[dim] || dim}</span>
            <span class="mono" style="font-size: 14px; font-weight: 600; color: var(--text-0);">{scores[dim]}</span>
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
        <button class="btn btn-primary" onclick={handleSave} disabled={saving}>
          {saving ? 'Saving…' : 'Save Scores'}
        </button>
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
      Select a platform and story above to begin scoring.
    </div>
  {/if}
</div>

<style>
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
