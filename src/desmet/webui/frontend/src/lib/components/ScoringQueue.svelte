<script lang="ts">
  /**
   * Scoring queue: the day's executions as a to-do list, grouped by model.
   *
   * A model's re-runs sit together (repeats numbered across its runs); each
   * group lists its runs as chips that can be switched off, e.g. a one-off
   * check run. Executions that failed before any agent ran are shown under
   * "All" only, since there is nothing to review.
   */
  import type { ScoringQueueData, ScoringQueueItem } from '../api';
  import { formatCost, formatDuration } from '../execution';

  let {
    queue,
    selectedId,
    excludedRuns = $bindable(new Set<string>()),
    day,
    onday,
    onselect,
    onclose,
  }: {
    queue: ScoringQueueData | null;
    selectedId: string | null;
    excludedRuns?: Set<string>;
    day: string | null;
    onday: (day: string) => void;
    onselect: (item: ScoringQueueItem) => void;
    /** When given, the header shows a button that hides the queue. */
    onclose?: () => void;
  } = $props();

  type Tab = 'todo' | 'done' | 'all';
  let tab = $state<Tab>('todo');
  let modelFilter = $state('all');

  function shortModel(m: string): string {
    return m.includes('/') ? m.split('/').slice(1).join('/') : m;
  }

  function included(i: ScoringQueueItem): boolean {
    return !excludedRuns.has(i.run_id);
  }

  function visible(i: ScoringQueueItem): boolean {
    if (!included(i)) return false;
    if (tab === 'todo') return i.ran && !i.scored;
    if (tab === 'done') return i.ran && i.scored;
    return true;
  }

  let groups = $derived(
    (queue?.groups ?? [])
      .filter((g) => modelFilter === 'all' || g.model === modelFilter)
      .map((g) => {
        const reviewable = g.items.filter((i) => i.ran && included(i));
        return {
          ...g,
          shown: g.items.filter(visible),
          done: reviewable.filter((i) => i.scored).length,
          total: reviewable.length,
        };
      }),
  );

  let counts = $derived.by(() => {
    const items = (queue?.groups ?? []).flatMap((g) => g.items).filter((i) => i.ran && included(i));
    return { todo: items.filter((i) => !i.scored).length, done: items.filter((i) => i.scored).length };
  });

  function toggleRun(runId: string) {
    const next = new Set(excludedRuns);
    if (next.has(runId)) next.delete(runId);
    else next.add(runId);
    excludedRuns = next;
  }

  function runPlatforms(g: { items: ScoringQueueItem[] }, runId: string): number {
    return g.items.filter((i) => i.run_id === runId && i.ran).length;
  }
</script>

<div class="queue">
  <div class="head">
    <div class="title">
      <span class="h">Review queue</span>
      <span class="count">{counts.todo} to score · {counts.done} done</span>
      {#if onclose}
        <button class="hide" onclick={onclose} title="Hide the review queue" aria-label="Hide the review queue">
          <span aria-hidden="true">«</span> Hide
        </button>
      {/if}
    </div>
    <div class="controls">
      <div class="tabs" role="tablist">
        <button role="tab" class:active={tab === 'todo'} aria-selected={tab === 'todo'} onclick={() => (tab = 'todo')}>To score</button>
        <button role="tab" class:active={tab === 'done'} aria-selected={tab === 'done'} onclick={() => (tab = 'done')}>Done</button>
        <button role="tab" class:active={tab === 'all'} aria-selected={tab === 'all'} onclick={() => (tab = 'all')}>All</button>
      </div>
      <select class="input sel" bind:value={modelFilter} aria-label="Model">
        <option value="all">All models</option>
        {#each queue?.groups ?? [] as g}
          <option value={g.model}>{shortModel(g.model)}</option>
        {/each}
      </select>
      {#if (queue?.days.length ?? 0) > 1}
        <select class="input sel" value={day ?? ''} onchange={(e) => onday((e.currentTarget as HTMLSelectElement).value)} aria-label="Day">
          {#each queue?.days ?? [] as d}
            <option value={d.day}>{d.day} ({d.runs} run{d.runs === 1 ? '' : 's'})</option>
          {/each}
        </select>
      {/if}
    </div>
  </div>

  <div class="list">
    {#if !queue}
      <div class="empty">Loading…</div>
    {:else if groups.length === 0}
      <div class="empty">No runs on this day.</div>
    {/if}
    {#each groups as g (g.model)}
      <section class="group">
        <div class="ghead">
          <span class="gname">{shortModel(g.model)}</span>
          <span class="gprog">
            <span class="bar"><span class="fill" style="width: {g.total ? (g.done / g.total) * 100 : 0}%"></span></span>
            {g.done}/{g.total}
          </span>
        </div>
        {#if g.runs.length > 1}
          <div class="runs">
            {#each g.runs as rid}
              <button
                class="run-chip"
                class:off={excludedRuns.has(rid)}
                title={excludedRuns.has(rid) ? 'Excluded from the queue: click to include' : 'Click to exclude this run'}
                onclick={() => toggleRun(rid)}
              >
                {rid.slice(0, 8)} · {runPlatforms(g, rid)} exec.
              </button>
            {/each}
          </div>
        {/if}
        {#if g.shown.length === 0}
          <div class="none">{tab === 'todo' ? 'All reviewed.' : 'Nothing here.'}</div>
        {/if}
        {#each g.shown as i (i.execution_id)}
          <button
            class="row"
            class:selected={i.execution_id === selectedId}
            class:dead={!i.ran}
            disabled={!i.ran}
            title={i.ran ? `${i.platform_name} · ${i.story_id} · repeat ${i.repeat} · run ${i.run_id.slice(0, 8)}` : 'Failed before any agent ran: nothing to review'}
            onclick={() => onselect(i)}
          >
            <span class="pname">{i.platform_name}</span>
            <span class="meta">{i.story_id}{#if i.repeat !== null} · r{i.repeat}{/if}</span>
            {#if i.ran}
              <span class="facts">
                <span class:warn={i.stages_passed < i.stages_run}>{i.stages_passed}/{i.stages_run} stages</span>
                <span class:warn={i.criteria_met < i.criteria_total}>{i.criteria_met}/{i.criteria_total} criteria</span>
                <span>{i.wall_clock_seconds !== null ? formatDuration(i.wall_clock_seconds * 1000) : '—'}</span>
                <span>{i.cost_usd !== null ? formatCost(i.cost_usd) : '—'}</span>
              </span>
              <span class="state" class:ok={i.scored}>
                {#if i.scored}
                  ✓ {Object.values(i.manual_scores).map((v) => v).join(', ')}
                {:else}
                  Score →
                {/if}
              </span>
            {:else}
              <span class="facts dim">failed at setup</span>
              <span class="state dim">—</span>
            {/if}
          </button>
        {/each}
      </section>
    {/each}
  </div>
</div>

<style>
  .queue {
    background: var(--bg-1);
    border: 1px solid var(--border);
    border-radius: 8px;
    display: flex;
    flex-direction: column;
    min-height: 0;
    height: 100%;
  }
  .head {
    padding: 12px 14px 10px;
    border-bottom: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .title {
    display: flex;
    align-items: baseline;
    gap: 10px;
  }
  .hide {
    margin-left: auto;
    align-self: center;
    padding: 2px 8px;
    font: inherit;
    font-size: 12px;
    color: var(--text-2);
    background: transparent;
    border: 1px solid transparent;
    border-radius: 5px;
    cursor: pointer;
  }
  .hide:hover,
  .hide:focus-visible {
    color: var(--text-0);
    border-color: var(--border-hover);
  }
  .h {
    font-size: 14px;
    font-weight: 600;
    color: var(--text-0);
  }
  .count {
    font-size: 12px;
    color: var(--text-2);
  }
  .controls {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
  }
  .tabs {
    display: inline-flex;
    border: 1px solid var(--border-hover);
    border-radius: 6px;
    overflow: hidden;
  }
  .tabs button {
    background: none;
    border: none;
    color: var(--text-1);
    font: inherit;
    font-size: 12px;
    padding: 5px 12px;
    cursor: pointer;
  }
  .tabs button + button {
    border-left: 1px solid var(--border-hover);
  }
  .tabs button.active {
    background: var(--bg-3);
    color: var(--text-0);
  }
  .sel {
    width: auto;
    font-size: 12px;
    padding: 4px 8px;
  }
  .list {
    overflow-y: auto;
    padding: 6px 8px 10px;
    flex: 1;
    min-height: 0;
  }
  .empty,
  .none {
    color: var(--text-2);
    font-size: 12px;
    padding: 10px 8px;
  }
  .group {
    margin-top: 8px;
  }
  .ghead {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 6px 6px 4px;
    position: sticky;
    top: -6px;
    background: var(--bg-1);
    z-index: 1;
  }
  .gname {
    font-size: 13px;
    font-weight: 600;
    color: var(--text-0);
  }
  .gprog {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    font-family: var(--mono);
    font-size: 11px;
    color: var(--text-2);
  }
  .bar {
    width: 70px;
    height: 4px;
    border-radius: 2px;
    background: var(--bg-3);
    overflow: hidden;
    display: inline-block;
  }
  .fill {
    display: block;
    height: 100%;
    background: var(--blue);
  }
  .runs {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    padding: 2px 6px 6px;
  }
  .run-chip {
    font-family: var(--mono);
    font-size: 11px;
    color: var(--text-1);
    background: var(--bg-2);
    border: 1px solid var(--border-hover);
    border-radius: 10px;
    padding: 1px 8px;
    cursor: pointer;
  }
  .run-chip.off {
    color: var(--text-3);
    text-decoration: line-through;
    border-style: dashed;
    background: none;
  }
  .row {
    width: 100%;
    display: grid;
    grid-template-columns: 1fr auto;
    grid-template-areas:
      'name state'
      'facts state';
    column-gap: 10px;
    row-gap: 2px;
    text-align: left;
    background: none;
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 8px 10px;
    margin: 2px 0;
    font: inherit;
    color: inherit;
    cursor: pointer;
  }
  .row:hover:not(:disabled) {
    background: var(--bg-2);
  }
  .row.selected {
    background: var(--bg-2);
    border-color: var(--text-1);
  }
  .row.dead {
    cursor: default;
    opacity: 0.55;
  }
  .pname {
    grid-area: name;
    font-size: 13px;
    color: var(--text-0);
  }
  .meta {
    grid-area: name;
    justify-self: end;
    font-family: var(--mono);
    font-size: 11px;
    color: var(--text-2);
  }
  .facts {
    grid-area: facts;
    display: flex;
    flex-wrap: wrap;
    gap: 4px 12px;
    font-size: 11px;
    color: var(--text-2);
  }
  .facts .warn {
    color: var(--yellow);
  }
  .state {
    grid-area: state;
    align-self: center;
    font-size: 12px;
    color: var(--text-1);
    white-space: nowrap;
  }
  .state.ok {
    color: var(--blue);
  }
  .dim {
    color: var(--text-3);
  }
</style>
