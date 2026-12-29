# UI consistency assessment — 2026-12-27

Screenshots in this folder were captured fresh from the live server
(`:8797`, headless Chrome via the local `agent-browser` CLI) after the
Networks accordion (variant A) shipped. Verdict: **the app is already
structurally consistent** — one top bar, one metric-strip pattern, one
dark card family. What differs is *density and affordance*, not theme.
Redesign the pages for affordance, not for looks. Do not re-skin.

## What already matches (leave alone)

| Surface | State |
|---|---|
| Top bar, view headings, provenance line | Identical on all five views |
| Metric strip (`.strip`) | Roster, Networks, Optimization, Universe all use it the same way |
| Panel chrome (`.panel` / `.payer-roster`) | Same border, radius, dark surface everywhere |
| Docs light paper | **Deliberate** (D-theme comment: "light doc paper"; `#doc-body` light reset). Keep it — dark docs would fight the embedded figures. Only the tab bar needs to match the nav active state |
| Buttons / badges / LOB pills | One accent, one ghost style, one badge family |

## P0 — One CSS rule, four pages: table headers run together

`.payer-table th { padding: 6px 8px 6px 0; letter-spacing: 0.06em }`
plus uppercase + `white-space: nowrap` on compact tables makes adjacent
headers read as one word in the screenshots:

- Roster: `SERVICING MEMBERS SERVED SPECIALTIES`
- Universe: `PROVIDERS SPECIALTIES`
- Optimization plan: `COST NET GAIN`

Fix once, in the shared rule (more right padding, e.g. `10px`, and a
minimum column gap), then re-screenshot all four tables. This is the
single highest-value change in the app right now — it affects every
data view and costs one rule.

## P1 — Roster: apply the accordion pattern to the servicing breakdown

The Roster table is good for scanning, but the per-network servicing
detail lives behind **hover tooltips** ("Hover a count for the
per-network breakdown"). Hover-only detail fails on touch and is
undiscoverable. The Networks pattern solves exactly this: make each
Roster row expandable in place to show the per-network servicing /
members-served breakdown (the data already exists in the hover payload).
Keep the table for scanning; expansion for depth. Also de-densify the
right rail: "Servicing by network" is a paragraph wall — turn it into
the same definition-grid / stat-row treatment Networks uses, and give
LOB MIX a bar instead of a lone number.

## P1 — Optimization: plan table + control alignment

The suite panel is already card + strip like Networks — it just needs
the P0 header fix, plus: numeric inputs in the control row should share
one width (Contract cost / Extend cost / Rounds currently vary), and
the plan's numeric columns should right-align consistently (they do in
`.num` — extend that class to COST / NET GAIN). The per-network panel
below the fold follows the same pattern; no structural change needed.

## P2 — Universe: toolbar only

The table is fine (dense is right for 261k rows; row expansion would be
wrong here — paging is the affordance). Fix the toolbar: the search
placeholder truncates, and Reset / Prev / Next should group as one
pager cluster with the `1–50 of 261,965` readout, as the strip does
for counts. Apply the P0 header fix.

## P2 — Documentation: keep, align chrome only

Light paper stays. Align the sub-tab pills with the top-bar active
indicator (teal underline + filled pill is already close) and keep
headings on the same scale as panel titles. No content redesign.

## Recommended order

1. P0 header rule → re-screenshot 4 tables (one commit, one rule).
2. Roster row expansion for servicing detail + rail de-densification.
3. Optimization control widths + plan header alignment.
4. Universe toolbar grouping.
5. Docs tab chrome alignment.

Each step is independently shippable and testable with the existing
suite; none touches scoring, APIs, or the engine.
