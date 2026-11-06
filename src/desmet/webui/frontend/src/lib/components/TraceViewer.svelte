<script lang="ts">
    import { fetchLangfuseTrace } from "../api";
    import type { LangfuseTraceDetail, LangfuseObservation } from "../api";
    import SpanNode from "./SpanNode.svelte";
    import TimelineView from "./TimelineView.svelte";
    import MessageThreadView from "./MessageThreadView.svelte";
    import ToolsLogView from "./ToolsLogView.svelte";
    import {
        scopeToRepeat, normaliseTree, kindOf, sumTokens, sumCost, countWhere, models, fmtMs,
    } from "../traceModel";

    interface Message {
        role?: string;
        content?: string;
    }

    interface Props {
        messages?: Message[];
        langfuseTraceId?: string | null;
        /** Repeat within its run (0-based): the trace holds every repeat. */
        repeatIndex?: number | null;
        executionId?: string | null;
    }

    let {
        messages = [],
        langfuseTraceId = null,
        repeatIndex = null,
        executionId = null,
    }: Props = $props();

    let traceData = $state<LangfuseTraceDetail | null>(null);
    let loading = $state(false);
    let error = $state("");
    let wholeTrace = $state(false);

    // (Re)load whenever the trace changes: the viewer stays mounted while
    // the scoring page moves from one execution to the next.
    let loadSeq = 0;
    $effect(() => {
        const id = langfuseTraceId;
        traceData = null;
        error = "";
        if (!id) return;
        const seq = ++loadSeq;
        loading = true;
        fetchLangfuseTrace(id)
            .then((data) => {
                if (seq !== loadSeq) return;
                if ((data as any).error) error = (data as any).error;
                else traceData = data;
            })
            .catch(() => {
                if (seq === loadSeq) error = "Failed to load Langfuse trace";
            })
            .finally(() => {
                if (seq === loadSeq) loading = false;
            });
    });

    // The execution being scored: its repeat's story span, unless the
    // whole trace (every repeat) is asked for.
    let scope = $derived(
        traceData
            ? scopeToRepeat(traceData, { repeatIndex, executionId })
            : null,
    );
    let view = $derived.by((): LangfuseTraceDetail | null => {
        if (!traceData || !scope) return null;
        if (!wholeTrace || scope.count <= 1) return scope.data;
        return { ...traceData, observations: normaliseTree(traceData.observations) };
    });

    type Tab = "timeline" | "steps" | "tools" | "spans";
    let activeTab = $state<Tab>("timeline");
    const TAB_LABEL: Record<Tab, string> = {
        timeline: "Timeline",
        steps: "Steps",
        tools: "Tools",
        spans: "Spans",
    };

    let expandAll = $state(false);
    type SpanFilter = "all" | "llm" | "tool" | "error";
    let spanFilter = $state<SpanFilter>("all");

    let obs = $derived(view?.observations ?? []);
    let tokens = $derived(sumTokens(obs));
    let llmCalls = $derived(countWhere(obs, (o) => kindOf(o) === "llm"));
    let toolCalls = $derived(countWhere(obs, (o) => kindOf(o) === "tool"));
    let errs = $derived(countWhere(obs, (o) => o.level === "ERROR"));
    let cost = $derived(sumCost(obs));
    let modelList = $derived(models(obs));
    let durationMs = $derived(view?.trace.latency_ms ?? 0);

    let filteredObs = $derived(filterObs(obs, spanFilter));
    let filteredCount = $derived(countWhere(filteredObs, () => true));
    $effect(() => {
        if (activeTab !== "spans") expandAll = false;
    });

    function filterObs(
        list: LangfuseObservation[],
        filter: SpanFilter,
    ): LangfuseObservation[] {
        if (filter === "all") return list;
        return list.flatMap((o) => {
            const filteredChildren = filterObs(o.children, filter);
            const matches =
                (filter === "llm" && kindOf(o) === "llm") ||
                (filter === "tool" && kindOf(o) === "tool") ||
                (filter === "error" && o.level === "ERROR");
            if (matches || filteredChildren.length > 0) {
                return [{ ...o, children: filteredChildren }];
            }
            return [];
        });
    }
</script>

{#if langfuseTraceId && loading}
    <div class="trace-status">Loading Langfuse trace…</div>
{:else if langfuseTraceId && error}
    <div class="trace-status trace-err">{error}</div>
{:else if view && scope}
    <div class="trace-wrap">
        {#if scope.count > 1}
            <div class="scope-note">
                <span>
                    {#if wholeTrace}
                        Showing <strong>all {scope.count} repeats</strong> of this platform from this run, which Langfuse records as one trace.
                    {:else}
                        Showing <strong>repeat {scope.shown} of {scope.count}</strong> only. Langfuse records all {scope.count} repeats of this platform from this run as one trace.
                    {/if}
                </span>
                {#if !wholeTrace && scope.matchedBy === "order"}
                    <span class="dim" title="This run's trace does not label its repeats, so they are told apart by when each started. Runs after 2026-11-06 label them.">Repeat identified by start time</span>
                {/if}
                <button class="link" onclick={() => (wholeTrace = !wholeTrace)}>
                    {wholeTrace ? `Show repeat ${scope.shown} only` : `Show all ${scope.count} repeats`}
                </button>
            </div>
        {/if}

        <!-- Summary of the execution shown -->
        <div class="trace-pills">
            <div class="pill"><span class="pill-lbl">Duration</span><span class="pill-val">{fmtMs(durationMs)}</span></div>
            <div class="pill"><span class="pill-lbl">LLM calls</span><span class="pill-val">{llmCalls}</span></div>
            <div class="pill" title="Tool spans in the trace; the harness count in the stored results can differ, as not every tool call is traced as a tool span"><span class="pill-lbl">Tool spans</span><span class="pill-val">{toolCalls}</span></div>
            <div class="pill"><span class="pill-lbl">Tokens in</span><span class="pill-val">{tokens.input.toLocaleString()}</span></div>
            <div class="pill"><span class="pill-lbl">Tokens out</span><span class="pill-val">{tokens.output.toLocaleString()}</span></div>
            {#if cost > 0}
                <div class="pill" title="Langfuse estimate; the harness cost is in the stored results">
                    <span class="pill-lbl">Est. cost</span><span class="pill-val">${cost.toFixed(3)}</span>
                </div>
            {/if}
            {#if errs > 0}
                <div class="pill pill-err"><span class="pill-lbl">Errors</span><span class="pill-val">{errs}</span></div>
            {/if}
            {#if modelList.length}
                <div class="model-note" title="Model used by the LLM calls shown">
                    {modelList.join(", ")}
                </div>
            {/if}
        </div>

        <!-- Tab bar -->
        <div class="tab-bar" role="tablist">
            {#each ["timeline", "steps", "tools", "spans"] as Tab[] as tab}
                <button
                    role="tab"
                    aria-selected={activeTab === tab}
                    class="tab-btn"
                    class:active={activeTab === tab}
                    onclick={() => (activeTab = tab)}
                >
                    {TAB_LABEL[tab]}
                    {#if tab === "tools"}<span class="tab-count">{toolCalls}</span>{/if}
                    {#if tab === "steps"}<span class="tab-count">{llmCalls + toolCalls}</span>{/if}
                </button>
            {/each}
        </div>

        <!-- Tab content -->
        <div class="tab-content">
            {#if activeTab === "timeline"}
                <TimelineView traceData={view} />
            {:else if activeTab === "steps"}
                <div class="scroll-area">
                    <MessageThreadView traceData={view} />
                </div>
            {:else if activeTab === "tools"}
                <div class="scroll-area">
                    <ToolsLogView traceData={view} />
                </div>
            {:else}
                <div class="spans-controls">
                    <button class="ctrl-btn" onclick={() => (expandAll = !expandAll)}>
                        {expandAll ? "Collapse all" : "Expand all"}
                    </button>
                    <div class="filter-chips">
                        {#each ["all", "llm", "tool", "error"] as SpanFilter[] as f}
                            <button class="chip" class:active={spanFilter === f} onclick={() => (spanFilter = f)}>
                                {f === "all" ? "All" : f === "llm" ? "LLM" : f === "tool" ? "Tool" : "Error"}
                            </button>
                        {/each}
                    </div>
                    <span class="spans-count">{filteredCount} spans</span>
                </div>
                <div class="scroll-area">
                    <div class="trace-tree">
                        {#each filteredObs as o (o.id)}
                            <SpanNode observation={o} rootLatency={view.trace.latency_ms} {expandAll} />
                        {/each}
                    </div>
                </div>
            {/if}
        </div>
    </div>
{:else if messages.length > 0}
    <!-- Legacy flat message view (no Langfuse) -->
    <div class="trace-wrap">
        {#each messages as msg}
            <div class="msg msg-{msg.role || 'system'}">
                <div class="msg-role">{msg.role || "system"}</div>
                <div class="msg-body">{msg.content || ""}</div>
            </div>
        {/each}
    </div>
{:else}
    <div class="trace-status">No trace data available</div>
{/if}

<style>
    .trace-wrap {
        background: var(--bg-1);
        border: 1px solid var(--border);
        border-radius: 8px;
        padding: 16px;
        max-height: 800px;
        display: flex;
        flex-direction: column;
        overflow: hidden;
    }

    /* ── Scope note ────────────────── */
    .scope-note {
        display: flex;
        align-items: center;
        flex-wrap: wrap;
        gap: 10px;
        font-size: 12px;
        color: var(--text-1);
        background: color-mix(in srgb, var(--blue) 10%, var(--bg-2));
        border: 1px solid color-mix(in srgb, var(--blue) 35%, var(--border));
        border-radius: 6px;
        padding: 7px 12px;
        margin-bottom: 12px;
        flex-shrink: 0;
    }
    .scope-note strong {
        color: var(--text-0);
    }
    .scope-note .dim {
        color: var(--text-2);
        font-size: 11px;
    }
    .link {
        margin-left: auto;
        background: none;
        border: none;
        color: var(--text-1);
        font: inherit;
        font-size: 12px;
        text-decoration: underline;
        text-underline-offset: 2px;
        cursor: pointer;
    }
    .link:hover {
        color: var(--text-0);
    }
    .model-note {
        align-self: center;
        margin-left: auto;
        font-family: var(--mono);
        font-size: 11px;
        color: var(--text-2);
    }
    .tab-count {
        margin-left: 6px;
        font-family: var(--mono);
        font-size: 10px;
        color: var(--text-2);
    }

    /* ── Summary pills ─────────────── */
    .trace-pills {
        display: flex;
        gap: 8px;
        flex-wrap: wrap;
        margin-bottom: 14px;
        padding-bottom: 14px;
        border-bottom: 1px solid var(--border);
        flex-shrink: 0;
    }
    .pill {
        display: flex;
        flex-direction: column;
        gap: 2px;
        padding: 8px 14px;
        border-radius: 6px;
        background: var(--bg-2);
        border: 1px solid var(--border);
    }
    .pill-err {
        border-color: var(--red);
    }
    .pill-lbl {
        font-size: 10px;
        color: var(--text-2);
        text-transform: uppercase;
        letter-spacing: 0.06em;
        font-weight: 500;
    }
    .pill-val {
        font-size: 15px;
        font-weight: 600;
        font-family: var(--mono);
        color: var(--text-0);
    }
    .pill-err .pill-val {
        color: var(--red);
    }

    /* ── Tab bar ───────────────────── */
    .tab-bar {
        display: flex;
        gap: 2px;
        margin-bottom: 12px;
        background: var(--bg-2);
        border: 1px solid var(--border);
        border-radius: 6px;
        padding: 3px;
        flex-shrink: 0;
    }
    .tab-btn {
        flex: 1;
        padding: 6px 10px;
        font-size: 12px;
        font-family: var(--sans);
        border: none;
        border-radius: 4px;
        background: transparent;
        color: var(--text-2);
        cursor: pointer;
        font-weight: 500;
        transition:
            background 0.12s,
            color 0.12s;
        white-space: nowrap;
    }
    .tab-btn:hover {
        color: var(--text-1);
    }
    .tab-btn.active {
        background: var(--bg-1);
        color: var(--text-0);
        border: 1px solid var(--border);
    }

    /* ── Tab content ───────────────── */
    .tab-content {
        flex: 1;
        min-height: 0;
        display: flex;
        flex-direction: column;
        overflow: hidden;
    }

    /* For non-timeline tabs, the child can simply scroll the whole area. */
    :global(.tab-content > .scroll-area) {
        flex: 1;
        min-height: 0;
        overflow-y: auto;
    }

    /* ── Spans tab controls ────────── */
    .spans-controls {
        display: flex;
        align-items: center;
        gap: 8px;
        margin-bottom: 10px;
        padding-bottom: 10px;
        border-bottom: 1px solid var(--border);
        flex-shrink: 0;
    }
    .ctrl-btn {
        padding: 4px 10px;
        font-size: 11px;
        border: 1px solid var(--border);
        border-radius: 4px;
        background: var(--bg-2);
        color: var(--text-1);
        cursor: pointer;
        font-family: var(--sans);
    }
    .ctrl-btn:hover {
        border-color: var(--border-hover);
        color: var(--text-0);
    }

    .filter-chips {
        display: flex;
        gap: 4px;
    }
    .chip {
        padding: 3px 10px;
        font-size: 11px;
        border-radius: 12px;
        border: 1px solid var(--border);
        background: transparent;
        color: var(--text-2);
        cursor: pointer;
        font-family: var(--sans);
    }
    .chip:hover {
        color: var(--text-1);
    }
    .chip.active {
        background: var(--bg-2);
        color: var(--text-0);
        border-color: var(--text-2);
    }
    .spans-count {
        font-size: 11px;
        color: var(--text-2);
        margin-left: auto;
    }

    .trace-tree {
        display: flex;
        flex-direction: column;
        gap: 3px;
    }

    /* ── Legacy messages ───────────── */
    .msg {
        padding: 8px 12px;
        margin: 4px 0;
        border-radius: 6px;
        font-size: 13px;
        border-left: 2px solid var(--border);
        background: var(--bg-2);
    }
    .msg-human {
        border-left-color: var(--text-0);
    }
    .msg-ai {
        border-left-color: var(--green);
    }
    .msg-tool {
        border-left-color: var(--yellow);
        font-family: var(--mono);
        font-size: 12px;
    }
    .msg-system {
        border-left-color: var(--text-2);
    }
    .msg-role {
        font-size: 10px;
        font-weight: 600;
        text-transform: uppercase;
        letter-spacing: 0.06em;
        color: var(--text-2);
        margin-bottom: 3px;
    }
    .msg-body {
        white-space: pre-wrap;
        word-break: break-word;
        color: var(--text-1);
        line-height: 1.5;
    }

    /* ── Status / error ────────────── */
    .trace-status {
        padding: 24px;
        text-align: center;
        font-size: 13px;
        color: var(--text-2);
        background: var(--bg-1);
        border: 1px solid var(--border);
        border-radius: 8px;
    }
    .trace-err {
        color: var(--red);
        border-color: var(--red);
    }
</style>
