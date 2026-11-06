<script lang="ts">
  /**
   * Execution scores: the DESMET rubric (0–3 per dimension), built around
   * the one thing the evaluator does:
   * the manual dimensions come first with large level buttons; the
   * automatic ones are one line each (value, its nearest level, Adjust to
   * override). The card folds to a row of score chips when only the stats
   * are wanted; the choice is remembered per browser.
   *
   * Keys while open (outside a text field): 0–3 set the manual dimension,
   * Enter saves.
   */
  import type { ScoringRubric } from '../api';
  import { RUBRIC_DIMS, isScored, scoreColour, fmtScore } from '../rubric';

  let {
    rubric,
    scores = $bindable(),
    notes = $bindable(),
    manualDims,
    saving,
    saveMsg,
    saveLabel,
    onsave,
  }: {
    rubric: ScoringRubric;
    scores: Record<string, number | null>;
    notes: Record<string, string>;
    manualDims: string[];
    saving: boolean;
    saveMsg: string;
    saveLabel: string;
    onsave: () => void;
  } = $props();

  const OPEN_KEY = 'desmet.scoring.rubricOpen';
  function readOpen(): boolean {
    try {
      return localStorage.getItem(OPEN_KEY) !== '0';
    } catch {
      return true;
    }
  }
  let open = $state(readOpen());
  function toggle() {
    open = !open;
    try {
      localStorage.setItem(OPEN_KEY, open ? '1' : '0');
    } catch {
      /* storage unavailable: keep the in-page state only */
    }
  }

  const byId = Object.fromEntries(RUBRIC_DIMS.map((d) => [d.id, d]));
  const label = (dim: string) => byId[dim]?.full ?? dim;
  const short = (dim: string) => byId[dim]?.short ?? dim;

  let manual = $derived(rubric.dimensions.filter((d) => manualDims.includes(d)));
  let auto = $derived(rubric.dimensions.filter((d) => !manualDims.includes(d)));
  let missing = $derived(manual.filter((d) => !isScored(scores[d])));
  let adjusting = $state<Record<string, boolean>>({});

  function levelOf(v: number | null | undefined): number | null {
    return isScored(v) ? Math.max(0, Math.min(3, Math.round(v))) : null;
  }
  function desc(dim: string, lvl: number | null): string {
    return lvl === null ? '' : rubric.rubric[dim]?.[String(lvl)] ?? '';
  }

  function onKey(e: KeyboardEvent) {
    if (!open || e.ctrlKey || e.metaKey || e.altKey) return;
    const t = e.target as HTMLElement | null;
    if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) return;
    if (/^[0-3]$/.test(e.key) && manual.length) {
      const dim = missing[0] ?? manual[0];
      scores[dim] = Number(e.key);
      e.preventDefault();
    } else if (e.key === 'Enter' && !missing.length && !saving) {
      onsave();
      e.preventDefault();
    }
  }
</script>

<svelte:window onkeydown={onKey} />

<div class="card rubric" class:closed={!open}>
  <button class="head" onclick={toggle} aria-expanded={open}>
    <span class="chev" class:open>▸</span>
    <span class="title">Execution scores</span>
    <span class="range" title="DESMET rubric: each dimension scored 0 (worst) to 3 (best)">0–3 per dimension</span>
    <span class="chips">
      {#each [...manual, ...auto] as dim}
        {@const v = scores[dim]}
        <span class="chip" class:pending={!isScored(v)} title="{label(dim)}: {isScored(v) ? fmtScore(v) : 'not set'}">
          {#if isScored(v)}<span class="dot" style="background: {scoreColour(v)}"></span>{/if}
          {short(dim)} <strong>{isScored(v) ? fmtScore(v) : '—'}</strong>
        </span>
      {/each}
    </span>
    <span class="toggle-hint">{open ? 'Hide' : 'Show'}</span>
  </button>

  {#if open}
    <div class="body">
      {#if manual.length}
        <div class="section-label">Your judgement</div>
        {#each manual as dim}
          <div class="manual">
            <div class="mhead">
              <span class="mname">{label(dim)}</span>
              {#if !isScored(scores[dim])}<span class="needed">needed to save</span>{/if}
              <span class="mhelp">{byId[dim]?.help ?? ''}</span>
            </div>
            <div class="levels">
              {#each [0, 1, 2, 3] as lvl}
                <button class="level" class:active={scores[dim] === lvl} onclick={() => (scores[dim] = lvl)}>
                  <span class="lnum">{lvl}</span>
                  <span class="ldesc">{desc(dim, lvl)}</span>
                </button>
              {/each}
            </div>
            <input class="input note" type="text" placeholder="Why this score? (optional, kept with the score)" bind:value={notes[dim]} />
          </div>
        {/each}
      {/if}

      <div class="section-label">Automatic <span class="sub">from the trace and the run's outcome; adjust only if the trace says otherwise</span></div>
      <div class="autos">
        {#each auto as dim}
          {@const v = scores[dim]}
          {@const lvl = levelOf(v)}
          <div class="arow">
            <span class="aname">{label(dim)}</span>
            <span class="aval">
              {#if isScored(v)}<span class="dot" style="background: {scoreColour(v)}"></span>{fmtScore(v)}{:else}—{/if}
            </span>
            <span class="adesc" title={byId[dim]?.help ?? ''}>
              {#if lvl !== null}{#if !Number.isInteger(v)}≈ {lvl} · {/if}{desc(dim, lvl)}{:else}not derived for this execution{/if}
            </span>
            <button class="link" onclick={() => (adjusting[dim] = !adjusting[dim])}>{adjusting[dim] ? 'Done' : 'Adjust'}</button>
          </div>
          {#if adjusting[dim]}
            <div class="adjust">
              <div class="levels small">
                {#each [0, 1, 2, 3] as l}
                  <button class="level" class:active={scores[dim] === l} onclick={() => (scores[dim] = l)}>
                    <span class="lnum">{l}</span>
                    <span class="ldesc">{desc(dim, l)}</span>
                  </button>
                {/each}
              </div>
              <input class="input note" type="text" placeholder="Why override the automatic score?" bind:value={notes[dim]} />
            </div>
          {/if}
        {/each}
      </div>

      <div class="savebar">
        <button class="btn btn-primary" onclick={onsave} disabled={saving || missing.length > 0}>
          {saving ? 'Saving…' : saveLabel}
        </button>
        {#if saveMsg}
          <span class="msg" class:err={saveMsg.startsWith('Error')}>{saveMsg}</span>
        {:else if missing.length}
          <span class="msg muted">Set {missing.map(label).join(', ')} to save</span>
        {/if}
        <span class="keys">keys: <kbd>0</kbd>–<kbd>3</kbd> set {manual.map(short).join(', ') || 'score'} · <kbd>Enter</kbd> save</span>
      </div>
    </div>
  {/if}
</div>

<style>
  .rubric {
    padding: 0;
    margin-bottom: 24px;
    overflow: hidden;
  }
  .head {
    width: 100%;
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 12px 16px;
    background: none;
    border: none;
    color: inherit;
    font: inherit;
    cursor: pointer;
    text-align: left;
  }
  .head:hover {
    background: var(--bg-2);
  }
  .chev {
    display: inline-block;
    transition: transform 0.15s;
    color: var(--text-2);
    font-size: 12px;
  }
  .chev.open {
    transform: rotate(90deg);
  }
  .title {
    font-size: 14px;
    font-weight: 600;
    color: var(--text-0);
  }
  .range {
    font-size: 11px;
    color: var(--text-2);
  }
  .chips {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin-left: 8px;
  }
  .chip {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    font-size: 12px;
    color: var(--text-1);
    border: 1px solid var(--border-hover);
    border-radius: 12px;
    padding: 2px 9px;
  }
  .chip strong {
    color: var(--text-0);
  }
  .chip.pending {
    border-color: color-mix(in srgb, var(--yellow) 60%, transparent);
    color: var(--yellow);
  }
  .chip.pending strong {
    color: var(--yellow);
  }
  .toggle-hint {
    margin-left: auto;
    font-size: 12px;
    color: var(--text-2);
  }
  .dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    display: inline-block;
    flex: none;
  }
  .body {
    padding: 4px 16px 16px;
    border-top: 1px solid var(--border);
  }
  .section-label {
    margin: 16px 0 8px;
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.05em;
    text-transform: uppercase;
    color: var(--text-2);
  }
  .section-label .sub {
    text-transform: none;
    letter-spacing: 0;
    font-weight: 400;
    margin-left: 6px;
  }
  .manual {
    border: 1px solid color-mix(in srgb, var(--yellow) 35%, var(--border));
    border-radius: 8px;
    padding: 12px;
  }
  .mhead {
    display: flex;
    align-items: baseline;
    flex-wrap: wrap;
    gap: 10px;
    margin-bottom: 10px;
  }
  .mname {
    font-size: 15px;
    font-weight: 600;
    color: var(--text-0);
  }
  .needed {
    font-size: 11px;
    color: var(--yellow);
  }
  .mhelp {
    font-size: 12px;
    color: var(--text-2);
    flex-basis: 100%;
  }
  .levels {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 8px;
  }
  .level {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 4px;
    min-height: 64px;
    padding: 10px 12px;
    background: var(--bg-2);
    border: 1px solid var(--border-hover);
    border-radius: 6px;
    color: inherit;
    font: inherit;
    text-align: left;
    cursor: pointer;
  }
  .level:hover {
    border-color: var(--text-2);
  }
  .level.active {
    border-color: var(--text-0);
    box-shadow: 0 0 0 1px var(--text-0);
    background: var(--bg-3);
  }
  .lnum {
    font-family: var(--mono);
    font-size: 16px;
    font-weight: 700;
    color: var(--text-0);
  }
  .ldesc {
    font-size: 12px;
    color: var(--text-1);
    line-height: 1.35;
  }
  .levels.small .level {
    min-height: 48px;
    padding: 8px 10px;
  }
  .levels.small .lnum {
    font-size: 13px;
  }
  .note {
    margin-top: 8px;
    font-size: 12px;
  }
  .autos {
    border: 1px solid var(--border);
    border-radius: 8px;
  }
  .arow {
    display: grid;
    grid-template-columns: 170px 70px 1fr auto;
    align-items: center;
    gap: 12px;
    padding: 9px 12px;
  }
  .arow + .arow,
  .adjust + .arow {
    border-top: 1px solid var(--border);
  }
  .aname {
    font-size: 13px;
    color: var(--text-0);
  }
  .aval {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    font-family: var(--mono);
    font-size: 13px;
    font-weight: 600;
    color: var(--text-0);
  }
  .adesc {
    font-size: 12px;
    color: var(--text-1);
  }
  .link {
    background: none;
    border: none;
    color: var(--text-2);
    font: inherit;
    font-size: 12px;
    cursor: pointer;
    text-decoration: underline;
    text-underline-offset: 2px;
  }
  .link:hover {
    color: var(--text-0);
  }
  .adjust {
    padding: 2px 12px 12px;
  }
  .savebar {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 12px;
    margin-top: 16px;
  }
  .msg {
    font-size: 12px;
    color: var(--green);
  }
  .msg.err {
    color: var(--red);
  }
  .msg.muted {
    color: var(--text-2);
  }
  .keys {
    margin-left: auto;
    font-size: 11px;
    color: var(--text-2);
  }
  kbd {
    font-family: var(--mono);
    font-size: 10px;
    border: 1px solid var(--border-hover);
    border-radius: 3px;
    padding: 0 4px;
    color: var(--text-1);
  }
</style>
