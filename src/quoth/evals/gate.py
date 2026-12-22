"""The nightly gate's view of one frozen snapshot (see docs/EVAL.md).

`SnapshotScorer` puts an in-process sidecar over the snapshot, and `eval.suite` scores the
suite's sets through it (`run_suite_on_snapshot`); the gate's rules (tolerances, lost gold,
excused items, gold drift) stay in `nightly.py` and `gold_drift.py`.
"""
from __future__ import annotations

from pathlib import Path

from .run import InProcessTarget

# The gate waits for every evidence call: a slow row must never score as a miss. The
# nightly deadline (runtime_budget) still bounds the whole run.
GATE_EVIDENCE_BUDGET = 900.0
CODE_FILES = ("evals/gate.py", "evals/run.py", "evals/metrics.py", "evals/format.py", "sidecar.py",
              "evidence_service.py", "dated.py", "serving_cache.py", "gold_drift.py", "retrieval.py",
              "when.py")


class SnapshotScorer:
    """The harness's in-process sidecar over one frozen snapshot (`target`).

    An empty in-memory ledger stands in for claims (the gate scores the vault store only);
    `embedder` is the caller's loaded model, shared by every snapshot of a run.
    """

    def __init__(self, db: Path, *, embedder=None, model: str = "bge-m3",
                 evidence_budget: float = GATE_EVIDENCE_BUDGET):
        self.target = InProcessTarget.build(db=db, ledger=":memory:", model=model, embedder=embedder,
                                            evidence_budget=evidence_budget)
        try:
            self.target.prepare()
        except BaseException:
            self.target.close()
            raise

    def close(self) -> None:
        future = getattr(self.target.app, "_evidence_future", None)
        if future is not None and not future.done():
            # Interrupted mid-row (the nightly deadline): closing the snapshot would wait for
            # the in-flight evidence call under its lease; leave that connection to the GC.
            self.target.app.close()
            return
        self.target.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
