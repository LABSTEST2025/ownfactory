---
name: ux-mockups
description: Produce static HTML/CSS mockups of every screen and every state of a graphical interface, as the visual reference coders implement and reviewers check against. Use in the UX phase whenever the product has a GUI (web, desktop or mobile screens), alongside the written UX spec. Not for CLI or API-only products.
---

# UX mockups

The written UX spec says how the product behaves; the mockups show what each screen looks like, in
every state, with its real content. Coders build from them and reviewers compare against them: they
must be complete and exact. The visual direction itself (palette, type, layout, quality floor) comes
from the `frontend-design` skill when it is available; this skill covers the deliverable.

## Files

- In `docs/factory/ux/mockups/` only (nothing outside `docs/factory/` may change):
  `index.html` (screens, each linked, with the FRs it serves), one `<screen-id>.html` per screen of the
  spec's inventory, and `mockups.css` holding the design tokens as custom properties on `:root`.
- **Self-contained:** opens with `file://`; no build, framework, CDN, remote font or image. Fonts are a
  system stack or files committed in `mockups/fonts/` with an open licence. JavaScript only when a state
  cannot be shown otherwise.
- An existing UI wins: reuse its tokens, look and wording. For a new UI, record the chosen tokens in the
  spec's design system section, as a decision the human gate reviews.

## Each screen file

1. A header comment: screen id, purpose, FRs, journeys.
2. **Every state the spec lists**, each in its own labelled section
   (`<section class="state" aria-label="empty">`): default, empty, loading, error, partial, success,
   no permission…
3. **Real content**: the actual labels, messages and realistic data in the spec's formats. No lorem
   ipsum, no placeholder bars: coders copy these texts.
4. **Numbered notes** (`<aside class="note">`) for what a static page cannot show: interactions,
   validation, focus order, transitions, each with the spec section it implements.
5. Narrow and wide layouts when they differ structurally. Semantic HTML throughout: the mockup is
   also the accessibility reference.

## Done when

- Every screen of the inventory has a file and every named state appears.
- Spec and mockups agree and link to each other; no colour or spacing outside `mockups.css`.
- If a headless browser is available, you looked at each file at the target widths (screenshots in
  `.factory-scratch/`, never in `docs/`); otherwise your summary says they were not rendered.
