---
name: ux-mockups
description: Produce static HTML/CSS mockups of every screen and every state of a graphical interface, as the visual reference coders implement and reviewers check against. Use in the UX phase whenever the product has a GUI (web, desktop or mobile screens), alongside the written UX spec. Not for CLI or API-only products.
---

# UX mockups

The written UX spec says how the product behaves. The mockups show what each screen looks like,
in every state, with its real content. Coders build from them and reviewers compare the result
with them, so they must be complete and exact, not pretty pictures.

## Where and how

- Folder: `docs/factory/ux/mockups/`. Nothing outside `docs/factory/` may change.
- `index.html`: the list of screens, each linking to its file, with the FRs it serves.
- One file per screen: `<screen-id>.html` (ids from the spec's inventory, kebab-case).
- `mockups.css`: shared styles. Design tokens first, as CSS custom properties on `:root`
  (colors, type scale, spacing, radii), matching the design system section of the spec.
- **Static and self-contained.** Opens with `file://`, no build, no framework, no CDN, no remote
  font or image. JavaScript only if a state cannot be shown otherwise (prefer showing states side by side).
- If the repository already has a UI, reuse its tokens, components' look and wording: read its
  styles first. A mockup that contradicts the existing product is a defect.
- For a new UI, set the visual direction (palette, type, layout) with the `frontend-design` skill
  when it is available, and record the resulting tokens in the spec's design system section:
  coders will apply the same skill and must land on the same tokens. You cannot confirm the
  direction with the client: state it as a decision in the spec; the human gate reviews it.
- Typefaces are never loaded remotely: use a system font stack, or commit the font files in
  `mockups/fonts/` with their licence (open licences only) so coders can ship the same files.

## What each screen file contains

1. A header comment: screen id, purpose, FRs served, journeys it appears in.
2. **Every state as its own labelled section**, side by side or stacked:
   `<section class="state" aria-label="empty">` … default, empty, loading, error, partial,
   success, no permission — every state the spec lists for this screen.
3. **Real content**: real labels, button texts, error messages, realistic data (names, amounts,
   dates in the spec's formats). No lorem ipsum, no grey placeholder bars: coders copy these texts.
4. **Annotations** for what a static page cannot show: `<aside class="note">` numbered callouts
   for interactions, validation rules, focus order, transitions (with the spec section they implement).
5. **Responsive behavior**: lay out at the widths the spec requires with media queries, or show
   the narrow and wide layouts side by side when they differ structurally.

## Quality bar

- **Semantic HTML**: `button`, `label` + `input`, headings in order, landmarks. The mockup is
  the accessibility reference: visible focus style, contrast ≥ 4.5:1 for text, targets ≥ 44px on touch.
- **One source of truth**: the spec states behavior, the mockups state layout and look. Each
  screen in the spec links to its mockup; nothing in a mockup contradicts the spec. When you
  change one, update the other.
- **Coverage**: every screen in the inventory has a mockup; every state the spec names appears.
- Consistent tokens everywhere: no one-off colors or spacings outside `mockups.css`.

## Checking your work

If a headless browser is available, screenshot each file at the target widths to check layout,
overflow and contrast. Save screenshots in `.factory-scratch/` (never committed), not in `docs/`.
If no browser is available, say in your summary that the mockups were not rendered.
