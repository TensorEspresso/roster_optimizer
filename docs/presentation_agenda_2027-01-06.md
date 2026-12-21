# Roster Optimizer — Validation Session Agenda

**Date:** Tuesday 2027-01-06 (confirm) · **Length:** 30 minutes · **Audience:** team + managers
**Type:** validation session, not a status report.

---

## The one goal

Leave the room with three things:

1. A mental model the team did not have before: payers operate at the **roster** level.
2. A shared verdict on whether this is **relevant** to the work they do.
3. A decision on whether the **next phase** is worth investing in.

Talk less than you think you should. The discussion is the deliverable. The
presentation only earns the right to it.

---

## The spine (narrative arc)

Reframe → Thesis → Evidence → Demo → Discuss → Ask.

Lead with the problem, not the project. Open with a reframe that challenges how
the room thinks. Close with a specific ask. Do not open with "here is what I
built."

---

## Time-boxed agenda

| Time | Section | What you say | Land this |
|---|---|---|---|
| 0:00–0:03 | **1. The reframe** | "You think in networks. Payers contract in rosters." CMS defines a network as "a list of providers that a plan contracts with." The roster — the master set of (entity, LoB) contracts — is the primary unit. A network is an arrangement of contracts you already hold: one insurer arranges its contracted providers into different networks for different plans, with no new provider relationships. | The team sees a gap in how they currently model contracting. |
| 0:03–0:07 | **2. The thesis** | "Network creation is discrete space optimization." Choosing entities to contract and assigning them to networks is a discrete problem over space and cost. Two decision layers: roster moves and membership moves. The score is the objective: each network is graded on **adequacy** (is every member within radius of a provider) and **access** (how close is the nearest provider), weighted. Objective = Σ(suite_weight × score)/Σ(suite_weight) − costs — the weight-normalized average, on the 0–100 scale. | A fuzzy business problem becomes a solvable math problem. |
| 0:07–0:12 | **3. The evidence** | Three facts, no more. (a) Real national data: 264,731 entities, 837,621 providers, 2.17M members. (b) Native engine scores a candidate in 1.5–4.5 ms on 5 real networks. (c) It runs on commodity hardware — no cluster. | National scale is reachable on hardware the team already owns. |
| 0:12–0:18 | **4. Live demo** | Universe search → add one real entity → score one network → watch the score move, naming adequacy and access as it changes. One entity, one network, one score change. | The scoring and contracting loop is real and live, not a slide. |
| 0:18–0:28 | **5. Validation discussion** | Ask, do not tell. Use 3–4 questions below. Listen for enthusiasm, objections, and "we already do X." | The room tells you whether this is relevant. This is the point. |
| 0:28–0:30 | **6. The ask + close** | State one specific ask. End with "What is the one thing that would make this a yes?" | A concrete next step, not "any questions?" |

If you run long, compress section 3. Do NOT cut section 5. The discussion is the
reason for the meeting.

---

## Your three motivations, mapped

| # | Your motivation | Where it lands | How to frame it for this audience |
|---|---|---|---|
| 1 | PC hardware passion, maximizing consumer hardware | Section 3 | Not a hardware demo. The message is **cost and access**: national-scale optimization runs on a consumer laptop or a desktop GPU. Hardware is the means, not the headline. |
| 2 | Payers operate at roster level, not per network | Section 1 | This is your strongest hook. It is a fresh, defensible reframe. Open with it as a question to the room. |
| 3 | Network creation is discrete space optimization | Section 2 | The intellectual core. State it as a hypothesis the team can attack, not a claim you demand. |

---

## Validation questions (pick 3–4, do not read all)

These surface whether the topic is relevant. Ask them and be quiet.

1. When you build or review a network today, what is the real bottleneck — data, time, or judgment?
2. Does the roster-level framing match how contracting decisions actually get made here?
3. If a tool could answer "which entities do I contract to hit this adequacy target at this cost," would that change how you work?
4. What would make this worth pursuing — and what would make it a non-starter?
5. Whose problem does this solve first?

Listen for three signals: genuine interest, a concrete objection, and "we already
have something like this." Each one is useful. Write them down.

---

## The ask (prepare this before the meeting)

Do not improvise the ask. Fill in the blank with your real intent.

> "I want to build the next phase — the optimization search that picks network
> membership and roster contracts together. I am asking for **[relevance feedback
> / a pilot on one real network / X hours of time]**. What is the one thing that
> would make this a yes?"

Recommended default ask if you are unsure: **a pilot on one real network the team
cares about.** It is low-commitment and it produces evidence either way.

---

## Honest status — what is real now vs. roadmap

Do not overclaim. The room will test you. Say what is done, say what is next.

| State | What |
|---|---|
| **Done and demoable** | National data layer (CMS NPD + QHP). Scoring engine (adequacy / access / weighted). Web app: Roster, Networks, Healthcare Universe, Documentation. Network scoring with stored scores and staleness flags. |
| **Built and wired** | The optimizer search — two-phase steepest-ascent local search (add / swap). Per-network membership plans (O2) and suite optimization (O3.2) run live from the Optimization view; Apply is the sole writer. The headless CLI run is retired. |
| **Roadmap (the next phase)** | O1 search mechanics. O2 network-scoped search. O3 collective objective with costs. O4 gates. |

**Say this:** "The data and scoring foundation is proven and measured. The search
is built. The collective optimization is the next phase. This session is about
whether that next phase is worth it."

**Do NOT say:** "the optimizer is live in the product." It is not. The Optimization
section is parked on purpose.

---

## Anticipated objections and answers

| Objection | Answer |
|---|---|
| "The Optimization section is parked. This is not finished." | True, and intentional. The foundation is done and measured. The search exists in code. The collective objective is the next phase. Validation is exactly about whether to fund it. |
| "Is this relevant to our networks and LOBs?" | That is the question for the room. Offer to pilot on one real network they choose. |
| "Why spend time on low-level hardware optimization?" | It is not a hardware demo. It proves national scale is reachable without expensive infrastructure. The hardware is the means, not the message. |
| "How is this different from what we have?" | The roster-level and collective framing. Most tools optimize one network in isolation. This optimizes the roster across networks, with costs. |
| "How do you actually score a network?" | See Appendix A. Give the 30-second answer first; open the deep version only on request. |

---

## Pre-meeting checklist

1. Confirm the date, format, and who attends.
2. Decide the ask before the meeting. Write it down.
3. Rehearse the demo once. Prepare a fallback screenshot in case the app hiccups.
4. Pick one or two examples tied to the team's real networks or LOBs if you can.
5. Send a one-line pre-read if appropriate: "Exploring whether roster-level network
   optimization is relevant to our work. 30 minutes, discussion-heavy."
6. Memorize the 30-second scoring answer (Appendix A). Know where the
   Documentation → Scoring Engine tab is, in case they want depth.

---

## What the team walks away with (your takeaways promise)

1. **A reframe:** roster-level contracting. Networks are arrangements of contracts you already hold — no new provider relationships.
2. **A lens:** network creation is discrete optimization.
3. **A tool:** a working app they can touch.
4. **A cost story:** national scale on commodity hardware.

Point at these at the close so nobody leaves wondering what they got.

---

## Appendix A — How scoring works (backup; open only on demand)

You will likely be asked "how do you score a network?" This is a strength —
scoring is done and measured. Have a crisp 30-second answer ready. Do not lead
with the deep version; open it only when they ask.

### The 30-second answer (memorize this)

> "The score has two parts. **Adequacy**: is every member within the access
> radius of a provider of their specialty — pass/fail coverage. **Access**: how
> close is the nearest provider — a graded distance. We weight the two, usually
> 70/30, and the optimizer maximizes that weighted score."

### The two scores, precisely

| Score | Question it answers | How it is computed |
|---|---|---|
| **Adequacy** | Is the member covered at all? | Per cell (county × specialty): a member counts as covered if some in-roster provider of that specialty is within the cell radius. Score = mean coverage % over cells. |
| **Access** | How close is coverage? | Per cell: grade each member `100 × max(0, 1 − d/r)`, where d = distance to the nearest roster provider of that specialty and r = the radius. Score = mean over cells. |
| **Weighted** | The objective | `w_adequacy × adequacy + w_access × access`. Stored networks use 0.7 / 0.3. Adequacy takes the remainder after any other metric weights. |

Adequacy is the pass/fail bit. Access is the graded distance. One engine pass
feeds both.

### Connect it to what they already know

Network adequacy is a real payer and CMS concept. You are not inventing scoring.
You are making it (a) explicit, (b) fast enough to search over — 1.5–4.5 ms per
candidate — and (c) computed at the roster level across networks. Say exactly
that. It defuses "is this just re-inventing adequacy."

### Deep-dive artifact (already built — no new slides needed)

The app has a **Documentation → Scoring Engine** tab that walks scoring end to
end: the provider and member journeys, the radius and cell structure, the bitset
masks, the score arithmetic, and the cost and hardware budget — all tied to one
real network. Deep link `/#docs/scoring`. Open it live if they want depth. This
is your ready-made backup.

---

## Appendix B — External validation (CMS + Cigna)

Two primary sources back the reframe. Use them if a manager asks "is this how
networks really work."

- **CMS, "What You Should Know About Provider Networks" (Feb 2026):** "A provider
  network is a list of doctors, other health care providers, and hospitals that a
  plan contracts with... Insurance companies may have different networks for
  different plans."
- **Cigna newsroom, "How health insurers build networks with providers" (Oct
  2025):** "Being 'in-network' means a provider has a contract with the insurer."
  Insurers "negotiate these contracts every few years."

**What this supports:** a network is an arrangement of already-contracted
providers, and one insurer runs different networks for different plans off that
contracted base. **What it does not support:** "networks are invisible to
providers." Providers sign participation agreements and negotiate rates. Do not
claim that.