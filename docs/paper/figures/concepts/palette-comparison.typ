// Fig. 1 colour options, each in colour and as a greyscale print.
//   typst compile --root docs/paper docs/paper/figures/concepts/palette-comparison.typ
// The greyscale images in _grey/ are made from the colour renders with
// Pillow (convert("L")); rebuild them after changing a palette.

#import "../harness-architecture.typ": arch-diagram
#import "../palettes.typ": palettes

#set page(width: 19cm, height: auto, margin: (x: 0.6cm, y: 0.8cm))
#set text(font: "TeX Gyre Termes", size: 9pt)
#let muted = luma(40%)

// The results charts' model colours (results-charts.typ), for comparison.
#let chart-swatch(c, name) = box(stack(dir: ltr, spacing: 3pt,
  box(width: 9pt, height: 9pt, fill: c, radius: 1.5pt), text(size: 8pt, name)))

#let option(letter, title, key, verdict, notes) = {
  block(width: 100%, inset: (bottom: 4pt), stroke: (bottom: 0.6pt + luma(70%)))[
    #text(size: 12pt, weight: "bold")[#letter --- #title]
    #h(8pt) #text(fill: muted)[#verdict]
  ]
  v(4pt)
  text(fill: muted, notes)
  v(6pt)
  align(center, arch-diagram(palettes.at(key)))
  v(4pt)
  align(center, stack(dir: ttb, spacing: 3pt,
    text(size: 7.5pt, fill: muted)[greyscale print],
    image("_grey/" + key + ".png", width: 13cm)))
}

#align(center)[
  #text(size: 15pt, weight: "bold")[Fig. 1 colour options]
  #v(2pt)
  #text(fill: muted)[Each option in colour, then as it prints in greyscale. The results charts already use these colours for the three models:]
  #v(3pt)
  #chart-swatch(rgb("#2a78d6"), [gemini-3.8-flash]) #h(10pt)
  #chart-swatch(rgb("#eb6834"), [gpt-5.6-terra]) #h(10pt)
  #chart-swatch(rgb("#1baf7a"), [sonnet-5.5])
]
#v(8pt)

#option([A], [Current: blue / orange / green, purple boxes], "current", [not recommended],
  [The three lane hues are the charts' model colours, so a reader can cross-read "orange" as Terra. Purple adds a fourth colour that means nothing about where code runs. In greyscale the three lanes print as similar light greys, so the container lane does not stand out.])

#pagebreak()

#option([B], [Neutral lanes, one plum accent], "accent", [good on screen only],
  [Slate host, plum container, warm-grey external. Plum is not a chart colour, so colour in Fig. 1 means only "where it runs", and the one saturated hue sits on the lane the caption is about: the only place agent code runs. Console and store take the host colour. In greyscale, though, the plum lane prints lightest of the three, so the emphasis is lost in print.])

#pagebreak()

#option([C], [Single-hue lightness ramp], "ramp", [recommended],
  [One blue, three lightnesses: the container darkest, host lighter, external palest. Order of darkness carries the trust boundary, so it reads the same in colour and greyscale. Blue is also a chart colour, but as the only hue here it does not encode a category.])

#pagebreak()

#option([D], [Greyscale], "grey", [safe fallback],
  [Lightness only. Identical in print and on screen, and cannot clash with the charts; the least lively on screen.])
