<script lang="ts">
  import { fetchOverview } from '../api';
  import type { OverviewData } from '../api';
  import EChart from '../components/EChart.svelte';
  import FrameworkMetricsTable from '../components/comparison/FrameworkMetricsTable.svelte';
  import { selectedResultsRunId } from '../stores';
  import { RUBRIC_DIMS, RUBRIC_MAX, SCORE_LEVELS, isScored, scoreColour, fmtScore, fmtCategory } from '../rubric';

  let data = $state<OverviewData | null>(null);
  let overviewError = $state('');

  let currentRunId = $state<string | null>(null);
  selectedResultsRunId.subscribe((v) => (currentRunId = v));

  $effect(() => {
    const rid = currentRunId;
    fetchOverview(rid)
      .then((d) => (data = d))
      .catch(() => (overviewError = 'Failed to load overview'));
  });

  // Any rubric dimension still unscored: the overall score is provisional.
  function isProvisional(dimScores: Record<string, number | null | undefined> | undefined): boolean {
    return RUBRIC_DIMS.some((d) => !isScored(dimScores?.[d.id]));
  }
</script>

<div>
  <h1 style="margin-bottom: 28px;">Results Overview</h1>

  {#if overviewError}
    <div class="card" style="padding: 40px; color: var(--red); text-align: center;">{overviewError}</div>
  {:else if !data}
    <div class="card" style="padding: 40px; color: var(--text-2); text-align: center;">Loading...</div>
  {:else if !data.has_data}
    <div class="card" style="padding: 48px; color: var(--text-2); text-align: center;">
      No evaluation results yet. Run a benchmark first.
    </div>
  {:else}
    <!-- Scoring progress -->
    <div style="display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: 12px; margin-bottom: 28px;">
      {#each data.platforms || [] as p}
        <div class="card" style="padding: 14px;">
          <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px;">
            <span style="font-size: 13px; font-weight: 500;">{p.platform_name}</span>
            <span class="mono text-muted" style="font-size: 11px;">{p.scored}/{p.total_to_score}</span>
          </div>
          <div class="progress-bar">
            <div class="progress-fill" style="width: {p.total_to_score ? p.scored / p.total_to_score * 100 : 0}%; background: {p.colour};"></div>
          </div>
        </div>
      {/each}
    </div>

    <!-- Rankings table: one column per rubric dimension -->
    <div class="table-wrap" style="margin-bottom: 8px;">
      <table>
        <thead>
          <tr>
            <th>#</th>
            <th>Platform</th>
            <th>Category</th>
            {#each RUBRIC_DIMS as d}
              <th class="dim-head" title="{d.full}: {d.help}. Scored 0–{RUBRIC_MAX}.">{d.short}</th>
            {/each}
            <th style="text-align: right;" title="Overall score, 1–5">Score</th>
            <th style="text-align: right;">Completion</th>
          </tr>
        </thead>
        <tbody>
          {#each data.platforms || [] as p, i}
            <tr>
              <td class="mono" style="font-weight: 600;">{i + 1}</td>
              <td>
                <span style="display: inline-flex; align-items: center; gap: 8px;">
                  <span style="width: 8px; height: 8px; border-radius: 50%; background: {p.colour}; display: inline-block;"></span>
                  {p.platform_name}
                </span>
              </td>
              <td class="text-muted" style="font-size: 12px;">{fmtCategory(p.category)}</td>
              {#each RUBRIC_DIMS as d}
                {@const s = p.dim_scores?.[d.id]}
                <td class="dim-cell" title="{d.full}: {isScored(s) ? `${fmtScore(s)} of ${RUBRIC_MAX}` : 'not scored yet'}">
                  {#if isScored(s)}
                    <span class="dim-score">
                      <span class="dim-dot" style="background: {scoreColour(s)};"></span>{fmtScore(s)}
                    </span>
                  {:else}
                    <span class="no-scores">not scored</span>
                  {/if}
                </td>
              {/each}
              <td class="mono" style="text-align: right;">
                {#if p.overall_score !== null}
                  {p.overall_score.toFixed(2)}{#if isProvisional(p.dim_scores)}<span class="provisional" title="Provisional: some rubric dimensions are not scored yet">*</span>{/if}
                {:else}<span class="no-scores">not scored</span>{/if}
              </td>
              <td style="text-align: right;">
                <span style="display: inline-flex; align-items: center; gap: 8px;">
                  <span class="progress-bar" style="width: 64px;">
                    <span class="progress-fill" style="width: {p.completion_rate * 100}%; background: var(--text-0);"></span>
                  </span>
                  <span class="mono text-secondary" style="font-size: 12px;">{(p.completion_rate * 100).toFixed(0)}%</span>
                </span>
              </td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
    <!-- Legend for the dimension columns -->
    <div class="legend">
      <span>Rubric dimensions, 0–{RUBRIC_MAX} each (hover a column for what it measures):</span>
      {#each SCORE_LEVELS as l}
        <span class="legend-item"><span class="dim-dot" style="background: {l.colour};"></span>{l.label}</span>
      {/each}
      <span class="legend-item"><span class="no-scores">not scored</span> = awaiting a score</span>
      <span class="legend-item"><span class="provisional">*</span> provisional overall score</span>
    </div>

    <!-- Charts -->
    <div class="grid-2" style="margin-bottom: 28px;">
      <EChart endpoint="/api/dashboard/charts/rankings" />
      <EChart endpoint="/api/dashboard/charts/completion" />
    </div>

    <div style="margin-bottom: 28px;">
      <EChart endpoint="/api/dashboard/charts/radar" height={400} />
    </div>

    <EChart endpoint="/api/dashboard/charts/efficiency" />

    <!-- Framework Metrics -->
    <div style="margin-top: 28px;">
      <FrameworkMetricsTable runId={currentRunId} />
    </div>
  {/if}
</div>

<style>
  .dim-head {
    text-align: center;
    cursor: help;
  }
  .dim-cell {
    text-align: center;
    white-space: nowrap;
  }
  .dim-score {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    font-size: 13px;
    font-weight: 600;
  }
  .dim-dot {
    width: 9px;
    height: 9px;
    border-radius: 50%;
    display: inline-block;
    flex: none;
  }
  .no-scores {
    font-size: 11px;
    color: var(--text-2);
    font-style: italic;
  }
  .provisional {
    color: var(--text-2);
    margin-left: 2px;
    cursor: help;
  }
  .legend {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px 16px;
    font-size: 12px;
    color: var(--text-2);
    margin-bottom: 28px;
  }
  .legend-item {
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }
</style>
