// Result tables drawn from docs/paper/data/summary.json (written by
// extract_reported_runs.py), so every number traces to the artifact CSVs.
//
//   #import "../figures/results-tables.typ": *
//   #let summary = json("../data/summary.json")
//   #figure(scope: "parent", placement: top, effort-table(summary), caption: [...])
//
// Lower is better for every efficiency column; the best value per column
// is set in bold.

#import "results-charts.typ": platforms, models-of, model-name, cell-of

#let table-size = 7.5pt

// Fixed decimals (keeps trailing zeros, so columns line up).
#let fixed(v, digits) = {
  let r = calc.round(v, digits: digits)
  if digits == 0 { return str(int(r)) }
  let s = str(r)
  let parts = s.split(".")
  let frac = if parts.len() > 1 { parts.at(1) } else { "" }
  parts.at(0) + "." + frac + "0" * (digits - frac.len())
}
#let fmt-num(v, digits: 0) = if v == none { [--] } else { fixed(v, digits) }
#let fmt-cost(v) = if v == none { [--] } else { "$" + fixed(v, 2) }
#let fmt-min(seconds) = if seconds == none { [--] } else {
  fixed(seconds / 60, 1) + "\u{00A0}m"
}
#let bold-if(content, cond) = if cond { strong(content) } else { content }

// Median of `metric` for every (platform, model), with the lowest per model
// marked, as rows of table cells.
#let _median(summary, label, pid, metric) = {
  let c = cell-of(summary, label, pid)
  if c == none { none } else { c.at(metric).median }
}

// ------------------------------------------------------------ effort table

// Median cost, wall-clock and LLM calls per platform x model.
#let effort-table(summary) = {
  let models = models-of(summary)
  let metrics = (
    ("cost_usd", [Cost], fmt-cost),
    ("wall_clock_seconds", [Time], fmt-min),
    ("llm_calls", [Calls], v => fmt-num(v)),
  )
  let best = (:)
  for m in models {
    for (key, _, _) in metrics {
      let vals = platforms.map(((pid, _)) => _median(summary, m, pid, key)).filter(v => v != none)
      best.insert(m + key, calc.min(..vals))
    }
  }
  set text(size: table-size)
  table(
    columns: (1.7fr,) + (0.62fr,) * (models.len() * metrics.len()),
    align: (left,) + (right,) * (models.len() * metrics.len()),
    stroke: (x, y) => (
      top: if y <= 2 { 0.4pt } else { 0pt },
      bottom: 0.4pt,
      left: if x > 0 and calc.rem(x - 1, metrics.len()) == 0 { 0.4pt } else { 0pt },
    ),
    inset: 3pt,
    table.header(
      [],
      ..models.map(m => table.cell(colspan: metrics.len(), align: center, strong(model-name(m)))),
      [*Platform*],
      ..models.map(_ => metrics.map(((_, h, _)) => strong(h))).flatten(),
    ),
    ..platforms.map(((pid, name)) => (
      [#name],
      ..models.map(m => metrics.map(((key, _, fmt)) => {
        let v = _median(summary, m, pid, key)
        bold-if(fmt(v), v != none and v == best.at(m + key))
      })).flatten(),
    )).flatten(),
  )
}

// ----------------------------------------------------------- profile table

// Per platform, across models: mean rank (1 = lowest) on cost and time from
// the rank-agreement block, and the range of per-model medians for the
// framework-level signals.
#let profile-table(summary) = {
  let models = models-of(summary)
  let ra = summary.rank_agreement.metrics
  let span(pid, metric, digits) = {
    let vals = models.map(m => _median(summary, m, pid, metric)).filter(v => v != none)
    if vals.len() == 0 { [--] } else {
      let lo = calc.min(..vals)
      let hi = calc.max(..vals)
      if lo == hi { fmt-num(lo, digits: digits) } else {
        fmt-num(lo, digits: digits) + [--] + fmt-num(hi, digits: digits)
      }
    }
  }
  let crit(pid) = {
    let met = 0
    let total = 0
    for m in models {
      let c = cell-of(summary, m, pid)
      if c != none {
        met += c.correctness.criteria_met
        total += c.correctness.criteria_total
      }
    }
    (met, total)
  }
  let counts(pid, key) = models.map(m => {
    let c = cell-of(summary, m, pid)
    if c == none { 0 } else { c.at(key) }
  }).sum()
  let rank(metric, pid) = if ra.at(metric) == none { none } else { ra.at(metric).mean_rank.at(pid) }
  let best-rank(metric) = {
    if ra.at(metric) == none { none } else { calc.min(..ra.at(metric).mean_rank.values()) }
  }
  set text(size: table-size)
  table(
    columns: (1.7fr, 0.7fr, 0.7fr, 0.95fr, 0.95fr, 0.95fr, 0.8fr, 0.7fr),
    align: (left,) + (right,) * 7,
    stroke: (x, y) => (top: if y <= 1 { 0.4pt } else { 0pt }, bottom: 0.4pt),
    inset: 3pt,
    table.header(
      [*Platform*], [*Cost rank*], [*Time rank*], [*Tools / call*],
      [*Peak mem (MB)*], [*Redundant calls*], [*Criteria met*], [*Call limit*],
    ),
    ..platforms.map(((pid, name)) => {
      let (met, total) = crit(pid)
      let rc = rank("cost_usd", pid)
      let rt = rank("wall_clock_seconds", pid)
      (
        [#name],
        bold-if(fmt-num(rc, digits: 1), rc != none and rc == best-rank("cost_usd")),
        bold-if(fmt-num(rt, digits: 1), rt != none and rt == best-rank("wall_clock_seconds")),
        span(pid, "tool_calls_per_llm_call", 1),
        span(pid, "peak_memory_mb", 0),
        span(pid, "redundant_tool_call_rate", 2),
        [#met/#total],
        [#counts(pid, "budget_exhausted_stages")],
      )
    }).flatten(),
  )
}

// -------------------------------------------------------- agreement table

// Kendall's W across models for the platform ranking on each metric.
#let agreement-table(summary) = {
  let ra = summary.rank_agreement
  let names = (
    cost_usd: [Cost], wall_clock_seconds: [Wall-clock time],
    llm_calls: [LLM calls], tokens_total: [Tokens],
  )
  let order(metric) = {
    let mr = ra.metrics.at(metric).mean_rank
    let pairs = platforms.map(((pid, name)) => (name, mr.at(pid)))
    pairs.sorted(key: p => p.at(1)).map(p => p.at(0)).join([ < ])
  }
  set text(size: table-size)
  table(
    columns: (1fr, 0.45fr, 0.65fr, 0.45fr, 3.4fr),
    align: (left, right, right, right, left),
    stroke: (x, y) => (top: if y <= 1 { 0.4pt } else { 0pt }, bottom: 0.4pt),
    inset: 3pt,
    table.header([*Metric*], [*W*], [*$chi^2$ (df)*], [*p*], [*Platform order (median, lowest first)*]),
    ..names.pairs().filter(((k, _)) => ra.metrics.at(k) != none).map(((k, name)) => {
      let r = ra.metrics.at(k)
      (
        name,
        str(calc.round(r.kendall_w, digits: 2)),
        str(calc.round(r.friedman_chi2, digits: 1)) + " (" + str(r.df) + ")",
        if r.p == none { [--] } else { str(calc.round(r.p, digits: 3)) },
        order(k),
      )
    }).flatten(),
  )
}
