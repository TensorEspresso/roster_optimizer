"""Vocabulary guards for the Networks view.

Two things the owner asked for on 2026-12-02, encoded so they cannot drift back:

1. There is no suite-wide objective function. Every network carries its own
   adequacy / access weights, so the suite summary must not display a single
   objective pair as if it applied to all networks.
2. "Members" means the people a network has to reach. Entities contracted into
   a network are never called members -- the old `Members (1)` button sat next to
   a score table whose `Members` column meant 10,231 people, in the same panel.
"""

import re

from roster_optimizer.web_app import HTML

FORBIDDEN = {
    "an entity-count button labelled Members": r">\s*Members\s*\(\$\{",
    "a suite-wide objective stat": r"objective\s*·\s*adequacy / access",
    "a bare Members column header in the score table": r"<th>Members</th>",
    "a bare Entities column header in the score table": r"<th>Entities</th>",
    "staleness blamed on 'membership'": r"membership changed",
}

REQUIRED = [
    r"Entities in network: \$\{n\.entity_count \|\| 0\}",      # the header chip
    r"Members \(people\)",                                     # the score table
    r"Entities in network</th>",                               # the score table
    r"Objective \$\{adeq\} / \$\{acc\}",                       # per card (header chip)
    r"suite weight ×\$\{n\.suite_weight\}",                     # header, not "weight"
    r"members \(people\)",                                     # scope line
]


def test_no_ambiguous_wording_in_the_markup():
    for label, pat in FORBIDDEN.items():
        hit = re.search(pat, HTML)
        assert hit is None, f"the markup contains {label}: {hit.group(0)!r}"


def test_the_distinct_terms_are_present():
    for pat in REQUIRED:
        assert re.search(pat, HTML), f"expected wording missing: {pat}"
