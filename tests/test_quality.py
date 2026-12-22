"""Synthetic source-diversity counterexamples."""
from quoth.ranking import diversify


def test_diversity_preserves_order_and_backfills():
    ranks = [(i, 1 - i / 10) for i in range(1, 7)]
    sources = {1: 'a', 2: 'a', 3: 'a', 4: 'b', 5: 'b', 6: 'a'}
    assert diversify(ranks, sources, 4) == [ranks[i] for i in (0, 1, 3, 4)]
    assert diversify(ranks, sources, 6) == [ranks[i] for i in (0, 1, 3, 4, 2, 5)]
    assert diversify(ranks, sources, 1) == ranks[:1]


def test_diversity_can_lose_decisive_third_excerpt():
    # A source cap is NOT semantic deduplication. This is why it stays opt-in.
    ranked = [(1, .9), (2, .8), (3, .7), (4, .6)]
    chosen = diversify(ranked, {1: 'lease', 2: 'lease', 3: 'lease', 4: 'other'}, 3)
    assert 3 not in {cid for cid, _ in chosen}  # decisive appendix correction
    assert 3 in {cid for cid, _ in ranked[:3]}
