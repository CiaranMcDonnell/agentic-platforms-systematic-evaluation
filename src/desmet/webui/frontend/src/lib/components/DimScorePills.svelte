<script lang="ts">
    /**
     * DimScorePills — one pill per rubric dimension (0–3).
     *
     * Each pill names its dimension in a word ("Tools 3") with a colour dot
     * for the level (red 0, amber 1, lime 2, green 3); an unscored dimension
     * reads "not scored" in a dashed pill. The tooltip says what the
     * dimension measures. Labels and colours come from lib/rubric.ts.
     */
    import { RUBRIC_DIMS, RUBRIC_MAX, isScored, scoreColour, fmtScore } from '../rubric';

    interface Props {
        /** Map of dimension id → score (0–3 int or float avg, or null if unscored). */
        scores: Record<string, number | null | undefined>;
        /** Subset of dims to show. Defaults to all 6. */
        dims?: string[];
    }

    let { scores, dims = RUBRIC_DIMS.map((d) => d.id) }: Props = $props();

    const byId = Object.fromEntries(RUBRIC_DIMS.map((d) => [d.id, d]));
</script>

<div class="pills">
    {#each dims as dim}
        {@const d = byId[dim]}
        {@const score = scores?.[dim] ?? null}
        <span
            class="pill"
            class:unscored={!isScored(score)}
            title="{d?.full ?? dim}: {isScored(score) ? `${fmtScore(score)} of ${RUBRIC_MAX}` : 'not scored yet'}{d ? ` — ${d.help}` : ''}"
        >
            <span class="name">{d?.short ?? dim}</span>
            {#if isScored(score)}
                <span class="dot" style="background:{scoreColour(score)};"></span>
                <span class="val">{fmtScore(score)}</span>
            {:else}
                <span class="val muted">not scored</span>
            {/if}
        </span>
    {/each}
</div>

<style>
    .pills {
        display: flex;
        flex-wrap: wrap;
        gap: 6px;
    }
    .pill {
        display: inline-flex;
        align-items: center;
        gap: 5px;
        padding: 2px 8px;
        border-radius: 4px;
        border: 1px solid var(--border-hover);
        font-size: 12px;
        white-space: nowrap;
        line-height: 1.6;
        cursor: help;
    }
    .pill.unscored {
        border-style: dashed;
    }
    .name {
        color: var(--text-1, inherit);
    }
    .dot {
        width: 8px;
        height: 8px;
        border-radius: 50%;
        display: inline-block;
    }
    .val {
        font-weight: 600;
    }
    .val.muted {
        font-weight: 400;
        font-style: italic;
        color: var(--text-2);
    }
</style>
