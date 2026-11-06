// Harness architecture as swimlanes by trust boundary (Concept 2 in
// figures/concepts/architecture-concepts.pdf): the harness host, the
// platform's container (the only place agent code runs) and external
// services, with what crosses each boundary on the arrows.  Spans both
// columns.  The earlier vertical component stack is kept in
// harness-architecture-stack.typ.

#import "@preview/fletcher:0.5.8" as fletcher: diagram, node, edge

#let h-fill   = rgb("#DCE7F1")
#let h-stroke = rgb("#2C5282")
#let a-fill   = rgb("#F5E1C8")
#let a-stroke = rgb("#B8691F")
#let o-fill   = rgb("#E4DAEA")
#let o-stroke = rgb("#6B4B8A")
#let x-fill   = rgb("#D4E4D0")
#let x-stroke = rgb("#4A7A3F")
#let muted    = luma(40%)

#let small(c) = text(size: 6.5pt, fill: muted, c)
#let lbl(t) = text(size: 6.5pt, style: "italic", fill: muted, t)
#let lane-label(t, sub, c) = box(width: 2.5cm, align(left, {
  text(size: 7.5pt, weight: "bold", fill: c, t)
  if sub != none { linebreak(); text(size: 6pt, fill: c, sub) }
}))

#figure(
  scope: "parent",
  placement: top,
  kind: image,
  {
    set text(size: 7.5pt, hyphenate: false)
    diagram(
      spacing: (8pt, 30pt),
      node-stroke: 0.7pt,
      node-corner-radius: 3pt,
      node-inset: 4pt,
      edge-stroke: 0.7pt,
      // Lanes, drawn first so nodes and arrows sit on top.
      node(enclose: ((0, 0), (6, 0)), fill: h-fill.lighten(55%), stroke: (paint: h-stroke, dash: "dashed"), inset: 6pt, snap: false),
      node(enclose: ((0, 1), (6, 1)), fill: a-fill.lighten(45%), stroke: (paint: a-stroke, dash: "dashed"), inset: 6pt, snap: false),
      node(enclose: ((0, 2), (6, 2)), fill: x-fill.lighten(50%), stroke: (paint: x-stroke, dash: "dashed"), inset: 6pt, snap: false),
      node((0, 0), lane-label([Harness host], none, h-stroke), stroke: none),
      node((0, 1), lane-label([Platform container], [one per platform; `_run_agent`], a-stroke), stroke: none),
      node((0, 2), lane-label([External services], none, x-stroke), stroke: none),
      // Harness host
      node((1, 0), [*CLI / console* \ #small[runs, logs, \ rubric scoring]], fill: o-fill, stroke: o-stroke, name: <cli>),
      node((2, 0), [*Runner* \ #small[platform × scenario \ × repeat]], fill: h-fill, stroke: h-stroke, name: <runner>),
      node((3, 0), [*Scenario loader* \ #small[YAML, prompts, \ Gherkin criteria]], fill: h-fill, stroke: h-stroke, name: <loader>),
      node((5, 0), [*Verification* \ #small[workspace tests + hidden \ acceptance tests, clean container]], fill: h-fill, stroke: h-stroke, name: <verify>),
      node((6, 0), [*Metrics + store* \ #small[scores; DuckDB: runs + \ manifest, executions, stages]], fill: o-fill, stroke: o-stroke, name: <store>),
      // Platform container: the shared stage template, one process per stage
      node((2, 1), [`requirements`], fill: white, stroke: a-stroke, name: <s1>),
      node((3, 1), [`code`], fill: white, stroke: a-stroke, name: <s2>),
      node((4, 1), [`tests`], fill: white, stroke: a-stroke, name: <s3>),
      node((5, 1), [`build & deploy`], fill: white, stroke: a-stroke, name: <s4>),
      node((6, 1), lbl[harness health \ check, teardown], stroke: none),
      // External services
      node((3, 2), [*LLM provider* \ #small[one model per run]], fill: x-fill, stroke: x-stroke, name: <llm>),
      node((5, 2), [*Deploy host* \ #small[SSH, per-run branch]], fill: x-fill, stroke: x-stroke, name: <host>),
      node((6, 2), [*Langfuse* \ #small[span per LLM \ and tool call]], fill: x-fill, stroke: x-stroke, name: <lf>),
      // Flow
      edge(<cli>, <runner>, "-|>"),
      edge(<loader>, <runner>, "-|>"),
      edge(<runner>, <s1>, "-|>", label: lbl[`docker exec` · StageContext on stdin · ≤ 450 s], label-side: left, label-pos: 0.5),
      edge(<s1>, <s2>, "-|>"),
      edge(<s2>, <s3>, "-|>"),
      edge(<s3>, <s4>, "-|>"),
      edge(<s2>, <llm>, "<|-|>", label: lbl[≤ 50 calls per stage · ≤ 180 s per call], label-side: right, label-pos: 0.5),
      edge(<s4>, <verify>, "-|>", label: lbl[StageResult], label-side: left, label-pos: 0.5),
      edge(<s4>, <host>, "-|>", label: lbl[push, restart], label-side: right),
      edge(<verify>, (5.62, 0.3), (5.62, 1.75), <host>, "-|>"),
      edge(<verify>, <store>, "-|>"),
    )
  },
  caption: [Harness architecture by where each part runs. Agent code runs only in the platform's container, one `docker exec` process per stage (orange); the runner, the scenario loader, verification and the store run on the harness host (blue and purple); the model, the deploy host and the trace server are external (green). The hidden acceptance tests are never placed in the agent's workspace, and verification runs after the agent's last stage has exited.],
) <fig-arch>
