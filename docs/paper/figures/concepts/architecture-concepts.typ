// Alternative ways to draw the harness architecture (Fig. 1).
//   typst compile --root docs/paper docs/paper/figures/concepts/architecture-concepts.typ
// Every concept states the same facts as the current figure; only the
// layout and emphasis differ.  Not part of the paper.

#import "@preview/fletcher:0.5.8" as fletcher: diagram, node, edge

#set page(width: 19cm, height: auto, margin: (x: 0.6cm, y: 0.8cm))
#set text(font: "TeX Gyre Termes", size: 9pt)

// Shared palette (same as harness-architecture.typ)
#let h-fill = rgb("#DCE7F1")
#let h-stroke = rgb("#2C5282")
#let a-fill = rgb("#F5E1C8")
#let a-stroke = rgb("#B8691F")
#let o-fill = rgb("#E4DAEA")
#let o-stroke = rgb("#6B4B8A")
#let m-fill = rgb("#F5EBC8")
#let m-stroke = rgb("#A8851F")
#let x-fill = rgb("#D4E4D0")
#let x-stroke = rgb("#4A7A3F")
#let ink-muted = luma(40%)

#let concept(n, title, why, pros, cons, body) = {
  block(width: 100%, inset: (bottom: 6pt), stroke: (bottom: 0.6pt + luma(70%)))[
    #text(size: 13pt, weight: "bold")[Concept #n --- #title]
    #v(2pt)
    #text(fill: ink-muted)[#why]
  ]
  v(6pt)
  align(center, body)
  v(8pt)
  grid(columns: (1fr, 1fr), gutter: 10pt,
    block(fill: x-fill.lighten(40%), inset: 6pt, radius: 3pt, width: 100%)[*Strengths* \ #pros],
    block(fill: a-fill.lighten(40%), inset: 6pt, radius: 3pt, width: 100%)[*Costs* \ #cons],
  )
}

#let small(c) = text(size: 7pt, fill: ink-muted, c)
#let lbl(t) = text(size: 7pt, style: "italic", fill: ink-muted, t)

// ------------------------------------------------------------------ title
#align(center)[
  #text(size: 16pt, weight: "bold")[Harness architecture: five display concepts]
  #v(2pt)
  #text(fill: ink-muted)[Same facts, different emphasis. Concept 1 is the figure now in the paper.]
]
#v(10pt)

// ------------------------------------------------------------- concept 1
#concept(1, [Vertical component stack (current)],
  [Components top to bottom in call order; shared harness parts blue, per-platform parts orange.],
  [Complete: every component and its responsibilities in one place. Familiar block-diagram reading.],
  [Tall (about 40% of a page). Says little about _where_ things run or what the agent can see; arrows carry no data labels.],
  [#include "../harness-architecture-stack.typ"],
)

#pagebreak()

// ------------------------------------------------------------- concept 2
#let lane-label(t, c) = box(width: 1.5cm, text(size: 8pt, weight: "bold", fill: c, t))
#concept(2, [Swimlanes by trust boundary],
  [Three lanes show where each step runs: the harness host, the platform's container (the only place agent code runs), and external services. Arrows carry what crosses each boundary.],
  [Makes isolation and the hidden acceptance tests visible at a glance: the agent never crosses into the host lane. Wide and short, so it suits a two-column `scope: "parent"` figure.],
  [Drops per-component detail (console, scenario loader internals) to captions or text. Five platforms appear only as one container.],
  {
    set text(size: 8pt)
    diagram(
      spacing: (9pt, 26pt),
      node-stroke: 0.7pt,
      node-corner-radius: 3pt,
      node-inset: 4pt,
      edge-stroke: 0.7pt,
      // lane bands (drawn first, full width)
      node(enclose: ((0, 0), (6, 0)), fill: h-fill.lighten(55%), stroke: (paint: h-stroke, dash: "dashed"), inset: 6pt, snap: false),
      node(enclose: ((0, 1), (6, 1)), fill: a-fill.lighten(45%), stroke: (paint: a-stroke, dash: "dashed"), inset: 6pt, snap: false),
      node(enclose: ((0, 2), (6, 2)), fill: x-fill.lighten(50%), stroke: (paint: x-stroke, dash: "dashed"), inset: 6pt, snap: false),
      node((0, 0), lane-label([Harness \ host], h-stroke), stroke: none),
      node((0, 1), lane-label([Platform \ container], a-stroke), stroke: none),
      node((0, 2), lane-label([External \ services], x-stroke), stroke: none),
      // host
      node((1, 0), [*CLI / console*], fill: o-fill, stroke: o-stroke, name: <cli>),
      node((2, 0), [*Runner* \ #small[platform × scenario \ × repeat]], fill: h-fill, stroke: h-stroke, name: <runner>),
      node((3, 0), [*Scenario loader* \ #small[YAML, prompts, \ criteria]], fill: h-fill, stroke: h-stroke, name: <loader>),
      node((5, 0), [*Verification* \ #small[workspace tests + hidden \ acceptance tests]], fill: h-fill, stroke: h-stroke, name: <verify>),
      node((6, 0), [*Result store* \ #small[runs + manifest, \ executions, stages]], fill: o-fill, stroke: o-stroke, name: <store>),
      // container
      node((2, 1), [`requirements`], fill: white, stroke: a-stroke, name: <s1>),
      node((3, 1), [`code`], fill: white, stroke: a-stroke, name: <s2>),
      node((4, 1), [`tests`], fill: white, stroke: a-stroke, name: <s3>),
      node((5, 1), [`build & deploy`], fill: white, stroke: a-stroke, name: <s4>),
      // external
      node((3, 2), [*LLM provider* \ #small[one model per run]], fill: x-fill, stroke: x-stroke, name: <llm>),
      node((5, 2), [*Deploy host* \ #small[SSH, per-run branch]], fill: x-fill, stroke: x-stroke, name: <host>),
      node((6, 2), [*Langfuse* \ #small[LLM + tool spans]], fill: x-fill, stroke: x-stroke, name: <lf>),
      // flow
      edge(<cli>, <runner>, "-|>"),
      edge(<loader>, <runner>, "-|>"),
      edge(<runner>, <s1>, "-|>", label: lbl[`docker exec`, \ context on stdin], label-side: left, label-pos: 0.55),
      edge(<s1>, <s2>, "-|>"),
      edge(<s2>, <s3>, "-|>"),
      edge(<s3>, <s4>, "-|>"),
      edge(<s2>, <llm>, "<|-|>", label: lbl[every stage: ≤ 50 calls, \ ≤ 180 s each], label-side: left, label-pos: 0.55),
      edge(<s4>, <verify>, "-|>", label: lbl[StageResult], label-side: left, label-pos: 0.5),
      edge(<s4>, <host>, "-|>", label: lbl[push, \ restart], label-side: right),
      edge(<verify>, (5.55, 0), (5.55, 2), <host>, "-|>", label: lbl[health check, \ teardown], label-side: left, label-pos: 0.62),
      edge(<verify>, <store>, "-|>"),
    )
  },
)

#pagebreak()

// ------------------------------------------------------------- concept 3
#let band(title, colour, stroke-col, body) = block(
  width: 100%, fill: colour, stroke: 0.7pt + stroke-col, radius: 3pt, inset: 6pt,
)[
  #grid(columns: (3.2cm, 1fr), gutter: 8pt, align: horizon,
    text(weight: "bold", fill: stroke-col)[#title], body)
]
#let chip(t, c: a-stroke, dashed: false) = box(
  inset: (x: 5pt, y: 3pt), radius: 2pt, fill: white,
  stroke: if dashed { (paint: c, dash: "dashed", thickness: 0.6pt) } else { 0.6pt + c },
  text(size: 8pt, t),
)

#concept(3, [Layered stack: what is shared, what is per-platform],
  [Horizontal layers from the interface down to the evidence. One thin layer is per-platform; everything above and below it is shared. The visual platforms appear as dashed chips (implemented, not reported).],
  [Answers RQ1 visually: the only per-platform code is one method per adapter. Compact (about a quarter page) and easy to scan. Shows all nine platforms and their status.],
  [No data flow or ordering; the four stages and the verification order must be read from the text. Isolation appears as a layer rather than as a boundary.],
  stack(dir: ttb, spacing: 4pt,
    band([Interface], o-fill, o-stroke)[CLI and management console --- run launch, live logs, rubric scoring beside trace evidence, cross-platform comparison],
    band([Orchestration], h-fill, h-stroke)[Runner (platform × scenario × repeat) #h(6pt) · #h(6pt) Scenario loader (YAML, prompt templates, Gherkin) builds the `StageContext`],
    band([Shared stage template], h-fill, h-stroke)[`ToolAgentAdapter`: prompts, tools, trace, retry, result, workspace audit; one LLM-call budget and counter; per-call deadline. \ Four stages: requirements & design → code → tests → build & deploy],
    band([Per-platform: `_run_agent`], a-fill, a-stroke)[
      #chip[LangGraph] #chip[CrewAI] #chip[MS Agent Framework] #chip[OpenAI Agents SDK] #chip[Google ADK] \
      #v(2pt)
      #chip(dashed: true)[Flowise] #chip(dashed: true)[LangFlow] #chip(dashed: true)[n8n] #chip(dashed: true)[Dify]
      #h(4pt) #small[dashed: visual platforms, `VisualAgentAdapter`, not in the reported runs]
    ],
    band([Isolation], h-fill, h-stroke)[One container per platform, built from the recorded commit; each stage a separate `docker exec` process, context on stdin, killed at the stage cap],
    band([Evidence], m-fill, m-stroke)[Verification (workspace tests, hidden acceptance tests, own health check) #h(4pt) · #h(4pt) metrics and scores #h(4pt) · #h(4pt) DuckDB store with run manifest #h(4pt) · #h(4pt) Langfuse traces],
  ),
)

#pagebreak()

// ------------------------------------------------------------- concept 4
#concept(4, [One execution, end to end (sequence view)],
  [Lifelines for the five participants of a single execution; time runs downwards. Shows the order of setup, the four stage processes, verification and persistence.],
  [The most precise about _behaviour_: per-stage processes, the call budget and deadline, that verification happens after the agent is gone, and when the deploy is torn down. Good for a reader who wants to reproduce a run.],
  [Static structure (adapter contract, console, scenario loader) is not shown. Tallest of the concepts unless the stage loop is collapsed, as here.],
  {
    let col(x) = x * 3.3cm
    let y(v) = -v * 1pt
    let names = ([*Runner* \ #small[harness host]], [*Platform container*], [*LLM provider*], [*Deploy host*], [*Store / Langfuse*])
    let fills = (h-fill, a-fill, x-fill, x-fill, o-fill)
    let strokes = (h-stroke, a-stroke, x-stroke, x-stroke, o-stroke)
    diagram(
      spacing: (0pt, 0pt),
      edge-stroke: 0.7pt,
      // stage loop frame first so it sits behind the arrows
      node(enclose: ((col(0) - 1.5cm, y(58)), (col(4) + 1.5cm, y(184))), stroke: (paint: a-stroke, dash: "dashed"),
        fill: a-fill.lighten(65%), inset: 0pt, snap: false,
        align(bottom + right, pad(4pt, lbl[repeated for each of the 4 stages; each stage ≤ 450 s]))),
      ..range(5).map(i => node((col(i), y(0)), names.at(i), fill: fills.at(i), stroke: 0.7pt + strokes.at(i),
        corner-radius: 3pt, inset: 5pt, width: 2.9cm)),
      ..range(5).map(i => edge((col(i), y(16)), (col(i), y(300)), stroke: (paint: luma(60%), dash: "dashed", thickness: 0.6pt))),
      node((col(0), y(38)), small[create workspace, baseline commit], fill: white, stroke: 0.5pt + h-stroke, inset: 3pt),
      edge((col(0), y(76)), (col(1), y(76)), "-|>", label: lbl[`docker exec`, StageContext on stdin], label-side: left),
      edge((col(1), y(98)), (col(2), y(98)), "-|>", label: lbl[LLM calls: ≤ 50 per stage, ≤ 180 s each], label-side: left),
      edge((col(2), y(110)), (col(1), y(110)), "-|>"),
      edge((col(1), y(130)), (col(4), y(130)), "--|>", label: lbl[Langfuse spans for every LLM and tool call], label-side: left),
      edge((col(1), y(150)), (col(3), y(150)), "-|>", label: lbl[stage 4 only: push, restart], label-side: left),
      edge((col(1), y(168)), (col(0), y(168)), "-|>", label: lbl[StageResult JSON on stdout], label-side: right),
      node((col(0), y(208)), small[verification container: \ workspace tests + hidden acceptance tests], fill: white, stroke: 0.5pt + h-stroke, inset: 3pt),
      edge((col(0), y(242)), (col(3), y(242)), "-|>", label: lbl[harness health check, then teardown], label-side: left),
      edge((col(0), y(272)), (col(4), y(272)), "-|>", label: lbl[execution + stage rows, run manifest], label-side: left),
    )
  },
)

#pagebreak()

// ------------------------------------------------------------- concept 5
#let c5-box(body, fill, stroke) = block(width: 100%, fill: fill, stroke: 0.7pt + stroke, radius: 2.5pt, inset: 4pt, align(center, body))
#let c5-arrow(t) = align(center, box(height: 10pt, place(center + horizon,
  stack(dir: ltr, spacing: 3pt, text(size: 9pt, fill: luma(45%))[#sym.arrow.b], if t != none { lbl(t) }))))
#concept(5, [Compact single-column figure],
  [The minimum that supports the text: one column wide (8.9 cm), the four stages in a container, verification and evidence below, limits as annotations.],
  [Frees roughly a third of a page compared with Concept 1 --- useful if the page budget tightens. Readable at column width.],
  [Leaves the console, scenario loader and observability to the text. Least informative of the five on its own.],
  block(width: 8.9cm, stroke: 0.4pt + luma(80%), inset: 6pt)[
    #set text(size: 7.5pt)
    #stack(dir: ttb, spacing: 3pt,
      c5-box([*Runner* + scenario loader], h-fill, h-stroke),
      c5-arrow[StageContext on stdin],
      block(width: 100%, fill: a-fill.lighten(40%), stroke: (paint: a-stroke, dash: "dashed", thickness: 0.7pt), radius: 2.5pt, inset: 5pt)[
        #align(center, diagram(
          spacing: (10pt, 0pt),
          node-stroke: 0.7pt + a-stroke,
          node-fill: white,
          node-corner-radius: 2pt,
          node-inset: 4pt,
          edge-stroke: 0.6pt,
          node((0, 0), [Req.], name: <a>),
          node((1, 0), [Code], name: <b>),
          node((2, 0), [Tests], name: <c>),
          node((3, 0), [Deploy], name: <d>),
          edge(<a>, <b>, "-|>"), edge(<b>, <c>, "-|>"), edge(<c>, <d>, "-|>"),
        ))
        #v(-2pt)
        #align(center, small[platform container · `_run_agent` per adapter])
      ],
      c5-arrow[StageResult],
      c5-box([*Verification* --- workspace + hidden acceptance tests, own health check], h-fill, h-stroke),
      c5-arrow(none),
      c5-box([*Evidence* --- metrics, DuckDB store + manifest, Langfuse traces], m-fill, m-stroke),
    )
    #v(2pt)
    #align(center, small[per stage: ≤ 450 s · ≤ 50 LLM calls · ≤ 180 s per call])
  ],
)
