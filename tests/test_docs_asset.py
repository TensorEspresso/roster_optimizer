"""Gates on the docs page: lean, and one example only.

The Scoring Engine tab used to carry a real-network fixture snapshot (network 7
"Test MI Comm") plus the geo coordinate asset. Both are gone: the toy network is
the single example on the tab, and Part B numbers name their measured scope.
"""

from roster_optimizer.web_app import HTML


def test_page_carries_one_example():
    assert "Test MI Comm" not in HTML
    assert "const N7" not in HTML
    assert "/assets/geo-figure" not in HTML


def test_page_size_tripwire():
    # 152,837 bytes with the geo literal inlined; ~121,000 without. The six
    # native toy SVG builders add ~19 KB. The one-example assertions above are
    # the real guard; this number is the tripwire.
    assert len(HTML) < 150_000, f"page grew to {len(HTML)} bytes"
