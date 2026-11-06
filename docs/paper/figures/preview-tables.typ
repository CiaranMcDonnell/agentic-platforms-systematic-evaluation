// Preview of the result tables at IEEE page width.
//   typst compile docs/paper/figures/preview-tables.typ
// reads docs/paper/data/summary.json; to preview another summary, pass
//   --root <dir> --input summary=/<path under root>
#import "results-tables.typ": *

#set page(width: 18.4cm, height: auto, margin: 0.4cm)
#set text(font: "TeX Gyre Termes", size: 10pt)

#let summary = json(sys.inputs.at("summary", default: "../data/summary.json"))

#figure(effort-table(summary),
  caption: [Median cost, wall-clock time and LLM calls per execution of US-001 (three repeats per cell). Lowest per column in bold.])

#figure(profile-table(summary),
  caption: [Framework profile across the three models. Ranks are the mean over models of each platform's rank by median (1 = lowest). Tool calls per LLM call, peak memory and redundant-call rate show the range of per-model medians. Criteria met and call-limit stages are totals over all nine executions.])

#figure(agreement-table(summary),
  caption: [Agreement of the platform ranking across models: Kendall's W with the Friedman test (5 platforms, 3 models).])
