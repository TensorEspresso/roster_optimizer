# Demo Agenda — 30 minutes

Live demo, built in front of the room. `data/roster_real.db`.

![One tile at a time — or one shared stock?](/assets/agenda-opener)

*Tiles measure one network at a time. This app optimizes the whole roster — every network, its own objective, one joint decision.*

## The goal

> QES tiles answer “is this network adequate?” This app answers “what should the payer contract next — once — so all their networks get better?”

## Agenda

| Time | Step | Do |
|---|---|---|
| 0:00–0:03 | **1. The problem** | Open on the figure above, then **Roster** → **Networks**. Tiles are silos: what you do in one network doesn't exist in another, so no joint decision is possible. |
| 0:03–0:08 | **2. Set it up** | **Healthcare Universe** → Add two systems live (exact records below). Then **Optimization → per-network → Michigan Commercial → Run** and show the proposed scores. Starting point: 2 commercial contracts; two Michigan networks, empty — Commercial 70/30, Medicare adequacy-only. |
| 0:08–0:10 | **3. Kick it off** | **Optimization → Suite**, defaults, **Run**. One search over all networks, in the background. Proposal only — nothing writes yet. |
| 0:10–0:18 | **4. While it runs** | **Data Layer**, then scoring + search in plain terms, then **Hardware Stack** for 1 minute. |
| 0:18–0:26 | **5. Results** | Objective before → after, moves **in order**. Highlight any extension (commercial → Medicare at half price). Then **Apply** and show it works: Networks, membership written, scores stored. |
| 0:26–0:30 | **6. Q&A** | Pure Q&A. |

## Notes

- **Opening line:** “QES tiles are great at telling me whether one network is adequate. But a tile is a silo — what I do in the Commercial tile doesn't exist in the Medicare tile. So when a payer asks ‘should I contract this health system, and for which lines of business?’, there's nowhere to answer that jointly.”
- **Step 2 adds (exact records, not name matches):** Regent's of the University of Michigan — id `2092` (Organization-1003878539), 1,315 providers; Corewell Health Medical Group West — id `43511` (Organization-1235188673), 705 providers. Add tags both `commercial`.
- **Step 4, in one breath each:** Data — public CMS NPD + QHP (264,731 entities, 2,166,060 members); LoBs are a model construct. Scoring — adequacy is pass/fail inside the radius, access is graded by distance; steepest ascent, best improving move first; reach counts, county filing doesn't. Hardware — MacBook, native C++ engine, SQLite. One minute, then stop.
- **Honest limits:** costs (0.01 / 0.005) are placeholders; public data only, no claims, rates, or capacity.
- **If it's still running at 0:18:** re-show the Commercial plan from step 2 and keep the joint story verbal. If it finishes early, skip ahead to step 5.
- **Before the demo:** rehearse on a copy of the DB (time the suite run there), verify the live starting state on the morning — 2 networks, 2 roster entities, 0 memberships.
