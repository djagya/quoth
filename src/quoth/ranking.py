"""Bounded source diversity, without inferring relevance or source authority."""
from collections import Counter


def diversify(ranked, source_ids, limit, per_source=2):
    """Defer a source's third and later chunks; backfill if sources run out.

    Keep dense order within both tiers. This does not collapse adjacent chunks,
    merge excerpts, or label any source canonical. Input is a bounded pool.
    """
    counts = Counter()
    selected, deferred = [], []
    for item in ranked:
        source = source_ids[item[0]]
        counts[source] += 1
        (selected if counts[source] <= per_source else deferred).append(item)
    return (selected + deferred)[:limit]
