"""In-memory per-turn accumulation.

The footer has to summarise *the whole turn*: one user message can trigger
several provider requests (a tool-calling loop), and each of them reports its
own usage.  ``TurnTracker`` keeps one bucket per session, reset by
``pre_llm_call``.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Iterable

from . import pricing as pricing_mod

logger = logging.getLogger(__name__)

_BREAKDOWN_KEYS = ("input", "cache_read", "cache_write", "output")


@dataclass
class TurnBucket:
    session_id: str = ""
    turn_id: str = ""
    usage: pricing_mod.Usage = field(default_factory=pricing_mod.Usage)
    cost_cny: float = 0.0
    priced: bool = False
    tiers: set[str] = field(default_factory=set)
    models: set[str] = field(default_factory=set)
    requests: int = 0
    unpriced_requests: int = 0
    started_at: str = ""
    cost_breakdown: dict[str, float] = field(
        default_factory=lambda: {key: 0.0 for key in _BREAKDOWN_KEYS}
    )

    def add_usage(self, usage: pricing_mod.Usage) -> None:
        self.usage = self.usage + usage

    def add_breakdown(self, breakdown: dict[str, float] | None) -> None:
        if not breakdown:
            return
        for key in _BREAKDOWN_KEYS:
            try:
                self.cost_breakdown[key] += float(breakdown.get(key) or 0.0)
            except (TypeError, ValueError):
                continue

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "usage": self.usage.to_dict(),
            "cost_cny": round(self.cost_cny, 9),
            "priced": self.priced,
            "tiers": sorted(self.tiers),
            "models": sorted(self.models),
            "requests": self.requests,
            "unpriced_requests": self.unpriced_requests,
            "started_at": self.started_at,
            "cost_breakdown": {k: round(v, 9) for k, v in self.cost_breakdown.items()},
        }


class TurnTracker:
    """Per-session current-turn bucket.

    ``pre_llm_call`` opens a fresh bucket for each user turn and the footer reads
    it inside the same turn (``transform_llm_output`` runs before
    ``on_session_end`` on every documented surface), so a session end simply
    drops the bucket.  Keeping finished buckets around would risk showing the
    previous turn's numbers on a turn that recorded no usage at all.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._buckets: dict[str, TurnBucket] = {}
        self._turns: dict[str, str] = {}

    def start_turn(self, session_id: str, turn_id: str = "") -> TurnBucket:
        session_key = str(session_id or "")
        bucket = TurnBucket(session_id=session_key, turn_id=str(turn_id or ""))
        with self._lock:
            self._buckets[session_key] = bucket
            if turn_id:
                self._turns[session_key] = str(turn_id)
        return bucket

    def note_session(self, session_id: str, turn_id: str = "") -> None:
        session_key = str(session_id or "")
        if not session_key:
            return
        with self._lock:
            if turn_id:
                self._turns[session_key] = str(turn_id)
            self._buckets.setdefault(session_key, TurnBucket(session_id=session_key,
                                                             turn_id=str(turn_id or "")))

    def current(self, session_id: str) -> TurnBucket | None:
        """Live (still-accumulating) bucket for the session, or ``None``."""

        with self._lock:
            return self._buckets.get(str(session_id or ""))

    # Backwards-compatible alias: older call sites used ``recent()``.
    def recent(self, session_id: str) -> TurnBucket | None:
        return self.current(session_id)

    def add(
        self,
        session_id: str,
        turn_id: str,
        model: str,
        usage: pricing_mod.Usage,
        cost: float | None,
        tier: str,
        priced: bool | None = None,
        breakdown: dict[str, float] | None = None,
        started_at: str | None = None,
    ) -> TurnBucket:
        """Accumulate one provider request into the session's current turn."""

        session_key = str(session_id or "")
        with self._lock:
            bucket = self._buckets.get(session_key)
            if bucket is None:
                bucket = TurnBucket(session_id=session_key, turn_id=str(turn_id or ""))
                self._buckets[session_key] = bucket
            if turn_id and not bucket.turn_id:
                bucket.turn_id = str(turn_id)
            if not bucket.started_at:
                bucket.started_at = str(started_at or "")
            bucket.requests += 1
            bucket.add_usage(usage)
            if cost is None:
                bucket.unpriced_requests += 1
            else:
                bucket.cost_cny += float(cost)
                bucket.add_breakdown(breakdown)
            if priced is None:
                priced = cost is not None
            if priced:
                bucket.priced = True
            if model:
                bucket.models.add(str(model))
            if tier:
                bucket.tiers.add(str(tier))
            return bucket

    def finish(self, session_id: str) -> None:
        """Drop a session's bucket.

        ``transform_llm_output`` renders the footer before turn finalisation, so
        by the time a session ends the footer has already been produced.
        """

        session_key = str(session_id or "")
        with self._lock:
            self._buckets.pop(session_key, None)
            self._turns.pop(session_key, None)

    def sessions(self) -> Iterable[str]:
        with self._lock:
            return list(self._buckets.keys())

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._turns.clear()
