"""Run-local stage telemetry for ONE raw-index operation (packet 1478).

``enrichment.index_one`` creates an :class:`IndexTelemetry`, binds it with :func:`bound` for the
duration of the call, and the indexing code charges its phases through :func:`current`. Nothing is
stored on a shared index instance; with no collector bound every hook is a no-op.

A stage SWITCH, not nested timers: each switch reads the clock once and charges the time since the
previous switch to the stage that was current. Every instant between the start and finish readings
therefore lands in exactly one stage. Stage definitions: evidence/1478-artifact-indexing-stage-timings.md.

Overlap (packet 1478 incremental publication): the stages partition the MAIN (build) thread's wall time
only. The writer thread's elapsed time is reported separately as ``writer_s`` and is never added to
``stage_s``; ``writer_s.overlapped`` is the writer busy time during which the main thread was not waiting
for it (``writer_handoff``/``writer_drain``). The writer keeps its own stats object and never touches this
collector. Definitions: evidence/1478-incremental-index-plan.md and the result evidence.

Optional publication diagnostics (off unless the run was created with ``publication_detail=True``): a
second switch nested INSIDE the ``publication`` stage partitions it into exclusive fine buckets. It
shares the broad switch's clock readings at the publication boundaries, so the fine buckets sum to the
broad publication time and add nothing to the overall stages. Definitions:
evidence/1478-publication-diagnostics.md.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Optional

STAGES = ("setup", "source_load", "text_preparation", "embedding_requests", "writer_handoff",
          "writer_drain", "lock_wait_capture", "lock_wait_initial", "withdrawal", "lock_wait_final",
          "publication", "other")
_WAIT_STAGES = ("writer_handoff", "writer_drain")
FINE = ("final_ids_read", "planning_reads", "deletion_reads", "deletions", "marker_upserts", "tx_commit",
        "after_commit", "remainder")
PUB_COUNTS = ("old_ids", "new_ids", "data_batches", "cleanup_batches", "peak_retained_batches")
WRITER = ("busy", "lock_wait", "cleanup", "batch_writes", "overlapped")


def _intersection(a: list, b: list) -> float:
    """Total length of the intersection of two lists of (start, end) intervals."""
    total = 0.0
    for s1, e1 in a:
        for s2, e2 in b:
            total += max(0.0, min(e1, e2) - max(s1, s2))
    return total


def _apportion_ms(exact_ms: dict, budget: int) -> dict:
    """Whole milliseconds that sum to ``budget``: floors, then largest remainders; an excess (float ulps
    only) is taken back from the largest values."""
    ms = {k: int(v) for k, v in exact_ms.items()}
    short = budget - sum(ms.values())
    order = sorted(ms, key=lambda k: exact_ms[k] - ms[k], reverse=True)
    while short > 0:
        for k in order[:short]:
            ms[k] += 1
        short = budget - sum(ms.values())
    for k in sorted(ms, key=lambda k: ms[k], reverse=True):
        if short >= 0:
            break
        take = min(ms[k], -short)
        ms[k] -= take
        short += take
    return ms


class IndexTelemetry:
    def __init__(self, clock: Callable[[], float], start: float, *, publication_detail: bool = False):
        self._clock = clock
        self.clock = clock
        self._t = start
        self._waits: list = []          # main-thread intervals spent waiting for the writer
        self._writer = dict.fromkeys(WRITER, 0.0)
        self._stage = "setup"
        self._acc = dict.fromkeys(STAGES, 0.0)
        self._detail = bool(publication_detail)
        self._fine = "remainder"
        self._fine_t = start
        self._fine_acc = dict.fromkeys(FINE, 0.0) if self._detail else None
        self._pub_counts = dict.fromkeys(PUB_COUNTS, 0) if self._detail else None
        self.chunks = 0
        self.provider_batches = 0
        self.embedding_input_chars = 0
        self.published = False

    def switch(self, stage: str) -> str:
        """Make ``stage`` current; return the stage that was current."""
        now = self._clock()
        self._acc[self._stage] += now - self._t
        if self._stage in _WAIT_STAGES:
            self._waits.append((self._t, now))
        self._t = now
        if self._detail and (self._stage == "publication") != (stage == "publication"):
            if self._stage == "publication":
                self._fine_acc[self._fine] += now - self._fine_t
            self._fine, self._fine_t = "remainder", now
        prev, self._stage = self._stage, stage
        return prev

    def fine(self, bucket: str) -> None:
        """Make ``bucket`` the current fine bucket — only while the broad stage is ``publication`` and
        this run has publication detail on; otherwise a no-op that reads no clock."""
        if not self._detail or self._stage != "publication":
            return
        now = self._clock()
        self._fine_acc[self._fine] += now - self._fine_t
        self._fine, self._fine_t = bucket, now

    def publication_counts(self, **counts: int) -> None:
        if self._detail:
            for k, v in counts.items():
                self._pub_counts[k] += v

    def provider_batch(self, docs: list) -> None:
        self.provider_batches += 1
        self.chunks += len(docs)
        self.embedding_input_chars += sum(len(d) for d in docs)

    def mark_published(self) -> None:
        self.published = True

    def writer(self, ws) -> None:
        """Merge a joined writer's stats (main thread only, after the join)."""
        busy = sum(e - s for s, e in ws.busy)
        self._writer["busy"] += busy
        self._writer["lock_wait"] += ws.lock_wait
        self._writer["cleanup"] += ws.cleanup
        self._writer["batch_writes"] += ws.batch_writes
        self._writer["overlapped"] += max(0.0, busy - _intersection(ws.busy, self._waits))
        self._waits = []
        self.publication_counts(data_batches=ws.data_batches, cleanup_batches=ws.cleanup_batches)
        if self._detail:
            self._pub_counts["peak_retained_batches"] = max(self._pub_counts["peak_retained_batches"],
                                                            ws.peak_retained_batches)

    def finish(self, end: float) -> None:
        self._acc[self._stage] += end - self._t
        self._t = end
        if self._detail and self._stage == "publication":
            self._fine_acc[self._fine] += end - self._fine_t
            self._fine_t = end

    def stats(self, duration: float) -> dict:
        """The JOR ``indexing_stats`` dict. The unrounded stages sum to ``duration`` (same clock, same
        start/end readings). For storage they are apportioned in whole milliseconds by largest
        remainder against the integer budget of the ALREADY-ROUNDED ``duration_s``, so
        ``round(sum(stage_s), 3) == duration_s``. If that budget is not reachable by adding at most one
        millisecond per stage (only a caller passing a duration other than the measured one), stages
        are rounded independently and no reconciliation is invented."""
        duration_s = round(duration, 3)
        total_ms = round(duration_s * 1000)
        exact = {k: max(v, 0.0) * 1000 for k, v in self._acc.items()}
        ms = {k: int(v) for k, v in exact.items()}
        short = total_ms - sum(ms.values())
        if 0 <= short <= len(STAGES):
            for k in sorted(STAGES, key=lambda k: exact[k] - ms[k], reverse=True)[:short]:
                ms[k] += 1
        else:
            ms = {k: round(v) for k, v in exact.items()}
        out = {"duration_s": duration_s,
               "stage_s": {k: ms[k] / 1000 for k in STAGES},
               "chunks": self.chunks,
               "provider_batches": self.provider_batches,
               "embedding_input_chars": self.embedding_input_chars,
               "writer_s": {k: round(max(v, 0.0), 3) for k, v in self._writer.items()}}
        if self._detail:
            fine_ms = _apportion_ms({k: max(v, 0.0) * 1000 for k, v in self._fine_acc.items()},
                                    ms["publication"])
            out["publication_diagnostics"] = {"fine_s": {k: fine_ms[k] / 1000 for k in FINE},
                                              **self._pub_counts}
        return out


class _Null:
    published = False
    clock = staticmethod(__import__("time").monotonic)

    def writer(self, ws) -> None:
        pass

    def switch(self, stage: str) -> str:
        return stage

    def provider_batch(self, docs: list) -> None:
        pass

    def mark_published(self) -> None:
        pass

    def fine(self, bucket: str) -> None:
        pass

    def publication_counts(self, **counts: int) -> None:
        pass


_NULL = _Null()
_CURRENT: ContextVar[Optional[IndexTelemetry]] = ContextVar("corpusfm_index_telemetry", default=None)


def current():
    """The collector bound to this context, or a no-op stand-in."""
    return _CURRENT.get() or _NULL


@contextmanager
def bound(telemetry: IndexTelemetry):
    token = _CURRENT.set(telemetry)
    try:
        yield telemetry
    finally:
        _CURRENT.reset(token)
