// Palettes for Fig. 1 (harness-architecture.typ).  Each entry is
// (fill, stroke) for: the harness-host lane, the platform-container lane,
// the external-services lane, and `io` (console and store boxes).
// Compared, in colour and greyscale, in figures/concepts/palette-comparison.pdf.

#let palettes = (
  // A. Current: blue / orange / green lanes, purple console and store.
  // Its three hues are the results charts' model colours.
  current: (
    host: (rgb("#DCE7F1"), rgb("#2C5282")),
    container: (rgb("#F5E1C8"), rgb("#B8691F")),
    external: (rgb("#D4E4D0"), rgb("#4A7A3F")),
    io: (rgb("#E4DAEA"), rgb("#6B4B8A")),
  ),
  // B. Neutral lanes, one accent: slate host, plum container, warm-grey
  // external.  Plum is not a chart colour; console and store share the
  // host colour, so colour means only "where it runs".
  accent: (
    host: (rgb("#E2E8F0"), rgb("#4A5568")),
    container: (rgb("#EDE4F7"), rgb("#6B46C1")),
    external: (rgb("#F1EFEC"), rgb("#7A746C")),
    io: (rgb("#E2E8F0"), rgb("#4A5568")),
  ),
  // C. One hue, lightness ramp: the container (where agent code runs) is
  // darkest, the host lighter, external services palest.  Survives
  // greyscale printing by construction.
  ramp: (
    host: (rgb("#E3ECF6"), rgb("#2C5282")),
    container: (rgb("#B9CEE6"), rgb("#1A365D")),
    external: (rgb("#F4F7FB"), rgb("#7F95B2")),
    io: (rgb("#E3ECF6"), rgb("#2C5282")),
  ),
  // D. Greyscale: print-first; lanes differ only in lightness, the
  // container lane darkest with the darkest border.
  grey: (
    host: (luma(91%), luma(35%)),
    container: (luma(80%), luma(15%)),
    external: (luma(97%), luma(55%)),
    io: (luma(91%), luma(35%)),
  ),
)
