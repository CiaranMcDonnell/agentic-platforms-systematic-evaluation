<script lang="ts">
  import { fetchStoryDetail } from '../api';
  import type { StoryDetailData } from '../api';
  import { store } from '../data.svelte';
  import TraceViewer from '../components/TraceViewer.svelte';
  import EChart from '../components/EChart.svelte';
  import DimScorePills from '../components/DimScorePills.svelte';
  import { currentPage, scoringTarget } from '../stores';

  const SCORING_DIMS = [
    'pipeline_completeness',
    'tool_integration',
    'error_recovery',
    'time_efficiency',
    'autonomy',
    'trace_quality',
  ];

  let selectedStory = $state('');
  let detail = $state<StoryDetailData | null>(null);
  let expandedTrace = $state<string | null>(null);
  let metric = $state('wall_clock_seconds');

  const METRIC_LABELS: Record<string, string> = {
    wall_clock_seconds: 'Wall clock (s)',
    tokens_total: 'Tokens',
    cost_usd: 'Cost (USD)',
    llm_calls: 'LLM calls',
  };

  // Spread over repeats for this story only (the run comes from the selector).
  let chartEndpoint = $derived(
    `/api/dashboard/charts/spread?${new URLSearchParams({ metric, story_id: selectedStory })}`
  );
  let loadError = $state('');

  async function loadDetail() {
    if (!selectedStory) return;
    expandedTrace = null;
    loadError = '';
    try {
      detail = await fetchStoryDetail(selectedStory);
    } catch {
      detail = null;
      loadError = 'Failed to load story details';
    }
  }

  function dimScores(platform: Record<string, unknown>): Record<string, number | null> {
    const out: Record<string, number | null> = {};
    for (const dim of SCORING_DIMS) {
      const v = platform[`${dim}_score`];
      out[dim] = (v !== undefined && v !== null) ? Number(v) : null;
    }
    return out;
  }

  function hasAnyDimScore(scores: Record<string, number | null>): boolean {
    return Object.values(scores).some(v => v !== null);
  }

  function goToScoring(platformId: string, repeatIndex: number) {
    scoringTarget.set({ platform_id: platformId, story_id: selectedStory, repeat_index: repeatIndex });
    currentPage.set('scoring');
  }
</script>

<div>
  <h1 style="margin-bottom: 28px;">Story Detail</h1>

  <!-- Story selector -->
  <div style="display: grid; grid-template-columns: 1fr auto; gap: 12px; margin-bottom: 28px; max-width: 500px;">
    <div>
      <label class="label" for="detail-story">Story</label>
      <select id="detail-story" class="input" bind:value={selectedStory} onchange={loadDetail}>
        <option value="">Select story…</option>
        {#each store.stories as s}
          <option value={s.id}>{s.title}</option>
        {/each}
      </select>
    </div>
    <div style="display: flex; align-items: flex-end;">
      <button class="btn btn-primary" onclick={loadDetail} disabled={!selectedStory}>Load</button>
    </div>
  </div>

  {#if detail && detail.platforms.length > 0}
    <!-- Metrics chart for this story: median, range and each repeat -->
    <div style="margin-bottom: 28px;">
      <div style="display: flex; justify-content: flex-end; margin-bottom: 8px;">
        <label style="display: flex; align-items: center; gap: 8px; font-size: 12px;">
          <span class="text-muted">Metric:</span>
          <select class="input" bind:value={metric} style="padding: 4px 8px; font-size: 12px;">
            {#each Object.keys(METRIC_LABELS) as key}
              <option value={key}>{METRIC_LABELS[key]}</option>
            {/each}
          </select>
        </label>
      </div>
      {#key chartEndpoint}
        <EChart endpoint={chartEndpoint} height={320} />
      {/key}
    </div>

    <!-- Platform performance table -->
    <div class="table-wrap" style="margin-bottom: 28px;">
      <table>
        <thead>
          <tr>
            <th>Platform</th>
            <th style="text-align: center;">Repeat</th>
            <th style="text-align: center;">Stages</th>
            <th style="text-align: right;">Tests</th>
            <th style="text-align: right;">Wall Clock</th>
            <th style="text-align: right;">Iterations</th>
            <th style="text-align: right;">Tool Calls</th>
            <th style="text-align: center;">Trace</th>
          </tr>
        </thead>
        <tbody>
          {#each detail.platforms as p (p.key)}
            {@const scores = dimScores(p)}
            {@const scored = hasAnyDimScore(scores)}
            <tr>
              <td>
                <span style="display: inline-flex; align-items: center; gap: 8px;">
                  <span style="width: 8px; height: 8px; border-radius: 50%; background: {p.colour}; display: inline-block;"></span>
                  {p.platform_name}
                </span>
              </td>
              <td class="mono text-muted" style="text-align: center; font-size: 12px;">
                {p.repeat_count > 1 ? `${p.repeat_index + 1}/${p.repeat_count}` : '—'}
              </td>
              <td style="text-align: center;">
                {#if p.success}
                  <span class="badge badge-green">Pass</span>
                {:else}
                  <span class="badge badge-red">Fail</span>
                {/if}
              </td>
              <td class="mono" style="text-align: right;">
                {p.tests_run != null && p.tests_passed != null ? `${p.tests_passed}/${p.tests_run}` : '—'}
              </td>
              <td class="mono" style="text-align: right;">{p.wall_clock_seconds != null ? `${p.wall_clock_seconds.toFixed(1)}s` : '—'}</td>
              <td class="mono" style="text-align: right;">{p.iterations ?? '—'}</td>
              <td class="mono" style="text-align: right;">{p.tool_calls ?? '—'}</td>
              <td style="text-align: center;">
                {#if detail.traces[p.key]?.messages?.length || detail.langfuse_trace_ids[p.key]}
                  <button
                    class="btn btn-outline btn-sm"
                    onclick={() => expandedTrace = expandedTrace === p.key ? null : p.key}
                  >
                    {expandedTrace === p.key ? 'Hide' : 'View'}
                  </button>
                {:else}
                  <span class="text-muted" style="font-size: 11px;">—</span>
                {/if}
              </td>
            </tr>
            <!-- Dim score sub-row -->
            <tr class="dim-subrow">
              <td colspan="8">
                {#if scored}
                  <DimScorePills {scores} />
                {:else}
                  <span class="no-scores">
                    Not scored —
                    <button class="score-link" onclick={() => goToScoring(p.platform_id, p.repeat_index)}>
                      Score this →
                    </button>
                  </span>
                {/if}
              </td>
            </tr>
            {#if expandedTrace === p.key}
              <tr>
                <td colspan="8" style="padding: 0;">
                  <div style="padding: 12px;">
                    <TraceViewer
                      langfuseTraceId={detail.langfuse_trace_ids[p.key]}
                      repeatIndex={p.repeat_index ?? 0}
                      messages={detail.traces[p.key]?.messages || []}
                    />
                  </div>
                </td>
              </tr>
            {/if}
          {/each}
        </tbody>
      </table>
    </div>
  {:else if detail && detail.platforms.length === 0}
    <div class="card" style="padding: 48px; color: var(--text-2); text-align: center;">
      No evaluation results for this story yet. Run a benchmark that includes it first.
    </div>
  {:else if loadError}
    <div class="card" style="padding: 40px; color: var(--red); text-align: center;">{loadError}</div>
  {:else if selectedStory && !detail}
    <div class="card" style="padding: 40px; color: var(--text-2); text-align: center;">Loading…</div>
  {/if}
</div>

<style>
  .dim-subrow td {
    padding: 4px 12px 10px;
    border-top: none;
  }
  .no-scores {
    font-size: 11px;
    color: var(--text-2);
  }
  .score-link {
    background: none;
    border: none;
    cursor: pointer;
    font-size: 11px;
    color: var(--text-1);
    padding: 0;
    font-family: var(--sans);
    text-decoration: underline;
  }
  .score-link:hover { color: var(--text-0); }
</style>
