# Roster Optimizer — Live Demo Agenda

**Date:** TBD (was tentatively 2027-01-06 — confirm) · **Length:** 30 minutes · **Format:** live demo, built in front of the room
**Audience:** data analysts (mostly non-technical; they know networks and adequacy), a few technical people
**App:** Roster Optimizer, as it is — `http://<host>:8797` (LAN/Tailscale), `data/roster_real.db`
**Type:** demonstration + discussion, not a status report.

**Rules for this demo (decided):**
- Everything is built live in the app, in front of colleagues. No pre-seeding, no database copy, no rehearsal run on the live DB (a rehearsal would mutate it).
- The starting state is deliberately thin. Narrate it, don't hide it.
- QES is Quest Analytics' Quest Enterprise Services® — the tool this company sells. Frame the gap honestly: tiles measure well; they don't decide jointly.

---

## The one goal

Leave the room with one idea they did not have before:

> **QES tiles answer “is this network adequate?” This app answers “what should the payer contract next — once — so all their networks get better?”**

The discussion in the last 5 minutes is the deliverable. The demo only earns the right to it.

## The spine

Tile silo → Shared stock → Joint decision → Live proof → Discussion → Ask.

Lead with the problem (the tile), not the project. Never open with “here is what I built.”

---

## Starting state (verified on the live app — re-check on the morning)

| Item | State |
|---|---|
| Networks | 2 — **Michigan Commercial** (LoB `commercial`, 15 mi global, 70/30 adequacy/access) and **Michigan Medicare** (LoB `medicare`, 15 mi global, adequacy-only) |
| Network membership | Empty on both; no stored scores |
| Roster | 2 entities, both `commercial`: Ascension St John Hospital (341 providers), William Beaumount Hospital (104 providers) |
| Universe | 264,731 entities · 837,621 providers · 2,166,060 members (CMS NPD + QHP, public data) |

Do not rescore before optimizing: an empty membership scores ~0 and looks broken. Do not run per-network optimization on Medicare: the roster holds no `medicare` contracts, so the plan would be empty. The suite run is the demo, because it can contract new (entity, LoB) pairs.

---

## Time-boxed agenda

| Time | Section | Do | Say / land this |
|---|---|---|---|
| 0:00–0:03 | **1. The tile** | Open on **Roster**, then **Networks**. No slides. | Opening script below. Land: *tiles measure one network; they don't share state, so no joint decision is possible.* |
| 0:03–0:08 | **2. Build the stock, live** | **Healthcare Universe** → search MI → **Add** two large systems (e.g. Regent's of the University of Michigan, 1,176 providers; Corewell Health Medical Group West, 688). Go to **Networks**, point at the overlap counts. Then **create Michigan Medicaid live**: name, state `mi`, LoB `medicaid`, global radius 15 mi, weights 70/30, suite weight 1.0, **no counties, no specialties** (whole state). Save. | “Contracting is one click. A new network instantly draws on the same roster stock — in QES you'd rebuild that tile from scratch. Three LoBs now: Commercial, Medicare, Medicaid — one stock.” |
| 0:08–0:11 | **3. Kick off the joint search** | **Optimization → Suite.** Leave defaults (contract cost 0.01, extend 0.005). Hit **Run**. Watch live progress. | “One search, all three networks at once. Add a contract, re-pick every network's membership, keep the best sequence. A proposal only — nothing writes until a human applies.” |
| 0:11–0:20 | **4. While it runs: why joint** | **Documentation → Motivations** §01–02 (contract once, extend cheaper, three scores move on one payment), then §04 *Reach, not filing* (56 of 235 entities covering Wayne members — 24% — are filed in other counties). | Adequacy/access in analyst terms (Appendix A). Costs are placeholders; LoBs are a model construct. Geometry is operational truth, not county filing. |
| 0:20–0:26 | **5. Reveal the plan** | Objective before → after, moves **in order**. Point at any *extension* (entity already commercial, add Medicare/Medicaid at half price) and any contract lifting two networks. | “This is the answer tile-by-tile scoring can't give you: what, in what order, at what cost — counted once.” |
| 0:26–0:30 | **6. Discussion + ask** | Ask the questions below, then be quiet. Close with the ask. | The room decides relevance. |

If the suite is still searching at 0:16, pivot (see Risks): run **per-network optimization on Michigan Commercial** and keep the joint story verbal. Do not let the room watch a spinner.

**Apply policy:** show the plan first, pause for reaction, and only **Apply** if the room is positive. Apply writes the live database (contracts + membership + rescored networks) and is not undone by a button. Ending on an un-applied proposal is also a clean close: “proposals are proposals until a human says yes.”

---

## Opening script (0:00–0:03, say almost verbatim)

> “QES tiles are great at telling me whether one network is adequate. But a tile is a silo — what I do in the Commercial tile doesn't exist in the Medicare tile. So when a payer asks ‘should I contract this health system, and for which lines of business?’, there's nowhere to answer that jointly. That's the gap I built this for.”

Then show the thin starting state: “Two contracts, two empty networks. We're building from almost nothing, live.”

---

## The QES contrast — what to claim, and what not to

| | QES (as it works today) | This app |
|---|---|---|
| **Job** | Is this network adequate? What do I file, fix, or recruit? | What should the payer contract next — once — for the whole book? |
| **Decision unit** | The tile / network. Each tile carries its own state. | The roster: the master stock of (entity, LoB) contracts. Networks arrange it. |
| **Costs** | Paid per tile, in the analyst's head. | Fresh contract once; extension into another LoB cheaper. Membership itself is free. |
| **Output** | Scores, gaps, templates, reports. | An ordered proposal across all networks, applied by a human. |

**Pushback line (have it ready):** if someone cites Quest's enterprise dashboard or provider-impact-across-LoBs, concede reporting and hold the deciding line:

> “Reporting across tiles ≠ deciding across tiles. You can *look* at all your networks. You can't make one joint decision over them — the state doesn't carry. Cross-tile optimization happens in the analyst's head, one tile at a time.”

**Do not claim:** that QES has no cross-LoB reporting, no scenario modeling, or no dual-membership analysis — Quest markets all three. “Tile” is internal language, not public documentation; say “in QES as we run it today.” If a colleague knows a workaround, take it as data.

---

## While-it-runs talk track (0:11–0:20)

- **Motivations §01** — the shared stock QES tiles don't have: one entity, five decisions, cost paid five times in the head — or one contract, many networks.
- **Motivations §02** — try the collective objective: contract Health System X for commercial (cost 1.0), then extend to Medicaid (0.5). Watch three network scores move on one payment. *Without costs, more is always better and a narrow network can never win. Costs make narrow a decision.*
- **Motivations §04** — reach, not filing: toggle County-filed → Reach. 179 filed in Wayne; 235 actually cover Wayne members.
- **Honest limits (say them, don't wait to be caught):** contract costs (0.01 / 0.005) are placeholders, uncalibrated. LoBs are a construct in this model — CMS does not publish the payer-network half. The universe assumes any of 264,731 entities can sign; real providers have capacity, rates, exclusivity, and willingness. A suite average can rise while one network gets worse — per-network floors guard that. This is a total optimizer for **access and adequacy**, on public data — not yet for payer operations as a whole.

**Motivations §03** (the QES-morning / App-morning toggle) is now accurate — it *is* the tile workflow. It is safe to show, but keep it respectful: tiles are excellent at measuring one network; the architecture doesn't let you decide jointly.

**Do not show:** the Hardware Stack, Engine Tour, C++ bitsets, or GPU R&D. Point the few technical people at those tabs afterwards, if they ask.

---

## Discussion questions (0:26–0:30 — pick 3, do not read all)

1. **If tiles shared a roster stock, what's the first decision you'd make jointly that you currently make tile-by-tile?** *(The best question you have.)*
2. Where does this sit relative to QES in your workflow — before it, inside it, or beside it?
3. What costs would you actually trust in the objective — whose numbers, at what grain?
4. If the suite average rises but one network falls, what floor would you insist on?
5. Which payer's real suite would be the honest pilot, using QES data?

Listen for three signals: genuine interest, a concrete objection, and “we already do X.” Each is useful. Write them down.

## The ask

> “I want to pilot this on one real suite — using real data and real costs — and find out whether joint, roster-level optimization changes a decision you'd actually make. What is the one thing that would make this a yes?”

---

## Honest status

| State | What |
|---|---|
| **Live and demoable** | National data layer (CMS NPD + QHP). Scoring engine (adequacy / access / weighted). Web app: Roster, Networks, Healthcare Universe, Documentation. Per-network membership optimizer (O2) and suite optimizer (O3) run live from Optimization; Apply is the sole writer. |
| **Prototype limits** | Public data only — no claims, rates, capacity, or real contract costs. Costs and LoBs are model constructs. Suite runtime on three whole-state networks is unmeasured. |

**Say this:** “The optimizer is live. What's missing is real data, real costs, and a verdict from people who do this work — which is why I'm showing you.”

---

## Risks and pivots (live, as-is)

| Risk | Pivot |
|---|---|
| Suite still searching at 0:16 (runtime unproven for 3 whole-state networks) | Run per-network optimization on Michigan Commercial (roster ∩ commercial, small pool). Keep the joint story verbal. |
| Rescore looks broken | Never rescore an empty network. Scores appear after Apply. |
| Medicare per-network plan is empty | Expected — roster holds no `medicare`. Use the suite run, which can contract new LoBs. |
| County/specialty pickers slow the build | Leave counties and specialties empty (whole state, all specialties). Only the Medicaid form fields above. |
| Apply goes wrong | Apply only on a positive reaction. If unsure, end on the proposal. |
| Colleague knows a QES workaround for cross-tile work | Take it. “Show me — that's exactly the question.” |

## Pre-demo checklist

1. Confirm the date and that colleagues know it's a live build, not a recorded demo.
2. Verify the app is up on `:8797` and the starting state still matches the table above (2 networks, 2 roster entities).
3. Walk the click sequence once **without writing** (Universe search → Add → Networks form fields), so it's muscle memory. Do not run a rehearsal optimization — it mutates the live DB.
4. Decide the Apply policy before you start (recommended: plan first, Apply only if positive).
5. Memorize the 30-second scoring answer (Appendix A) and the reporting-vs-deciding line.
6. One-line pre-read, if appropriate: “Building roster-level network optimization live in 30 minutes — how a shared contract stock changes the decision QES tiles can't make jointly.”

---

## Appendix A — How scoring works (30-second answer)

> “The score has two parts. **Adequacy**: is every member within the access radius of a provider of their specialty — pass/fail coverage. **Access**: how close is the nearest provider — a graded distance. We weight the two (usually 70/30) and the optimizer maximizes that weighted score, jointly across networks, minus contract costs.”

| Score | Question | How it's computed |
|---|---|---|
| **Adequacy** | Is the member covered at all? | Per cell (county × specialty): covered if some in-network provider of that specialty is within the cell radius. Score = mean coverage % over cells. |
| **Access** | How close is coverage? | Per cell: grade each member `100 × max(0, 1 − d/r)`, where d = distance to the nearest provider and r = the radius. Score = mean over cells. |
| **Weighted** | The objective | `w_adequacy × adequacy + w_access × access`. Suite objective = weight-normalized average across networks − contract costs. |

Adequacy is the pass/fail bit; access is the graded distance. Network adequacy is a real payer/CMS concept — this app doesn't invent scoring. It makes it explicit, fast enough to search over, and computed jointly over a shared roster. Deep link for the technical few, on request: `/#docs/scoring`.
