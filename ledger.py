"""SQLite usage ledger and period aggregation.

One row per provider request.  All writes go through a lock because Hermes may
call hooks from the agent thread, a gateway worker, and the reporting scheduler
at the same time; the connection itself is created with
``check_same_thread=False`` and ``busy_timeout`` so short lock contention from a
second process (``hermes token-billing report``) is survivable.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from . import pricing as pricing_mod
from . import tzutil

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS usage_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts_utc TEXT NOT NULL,
  day TEXT NOT NULL,
  month TEXT NOT NULL,
  session_id TEXT,
  turn_id TEXT,
  api_request_id TEXT,
  model TEXT,
  provider TEXT,
  tier TEXT,
  source TEXT,
  aux_task TEXT,
  input_uncached INTEGER DEFAULT 0,
  cache_read INTEGER DEFAULT 0,
  cache_write INTEGER DEFAULT 0,
  output INTEGER DEFAULT 0,
  reasoning INTEGER DEFAULT 0,
  total INTEGER DEFAULT 0,
  cost_cny REAL,
  pricing_version TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_usage_req ON usage_events(api_request_id)
  WHERE api_request_id IS NOT NULL AND api_request_id <> '';
CREATE INDEX IF NOT EXISTS ix_usage_day ON usage_events(day);
CREATE INDEX IF NOT EXISTS ix_usage_month ON usage_events(month);
CREATE INDEX IF NOT EXISTS ix_usage_session ON usage_events(session_id);
CREATE TABLE IF NOT EXISTS reports (
  period_type TEXT NOT NULL,
  period_key TEXT NOT NULL,
  generated_at TEXT NOT NULL,
  total_cost_cny REAL NOT NULL,
  payload_json TEXT NOT NULL,
  PRIMARY KEY(period_type, period_key)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

_TOKEN_COLUMNS = ("input_uncached", "cache_read", "cache_write", "output", "reasoning", "total")
_SUM_SQL = ", ".join(f"COALESCE(SUM({column}), 0) AS {column}" for column in _TOKEN_COLUMNS)


@dataclass
class UsageEvent:
    ts_utc: str
    day: str
    month: str
    session_id: str = ""
    turn_id: str = ""
    api_request_id: str = ""
    model: str = ""
    provider: str = ""
    tier: str = pricing_mod.TIER_UNKNOWN
    source: str = "main"
    aux_task: str = ""
    input_uncached: int = 0
    cache_read: int = 0
    cache_write: int = 0
    output: int = 0
    reasoning: int = 0
    total: int = 0
    cost_cny: float | None = None
    pricing_version: str = "v1"

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "UsageEvent":
        kwargs: dict[str, Any] = {}
        for f in cls.__dataclass_fields__:  # noqa: SLF001 - dataclass introspection
            if f in data:
                kwargs[f] = data[f]
        return cls(**kwargs)

    def to_dict(self) -> dict:
        return asdict(self)

    def summed_total(self) -> int:
        return self.input_uncached + self.cache_read + self.cache_write + self.output


def _period_has_ended(period_type: str, key: str, moment: datetime, tz=None) -> bool:
    """True when ``key`` is a period that is already over at ``moment``.

    Day keys and month keys are compared in the accounting time zone (the same
    zone that assigns rows to ``day``/``month``), so a snapshot taken at 00:30
    CST for yesterday is correctly considered closed.
    """

    local = moment.astimezone(tz) if tz is not None else moment.astimezone(
        tzutil.resolve_tz(None))
    if period_type == "day":
        return key < tzutil.day_key(local)
    return key < tzutil.month_key(local)


def empty_summary(kind: str = "all", key: str | None = None,                  start: str | None = None, end: str | None = None) -> dict:
    return {
        "period": {"kind": kind, "key": key, "start": start, "end": end},
        "requests": 0,
        "input_uncached": 0,
        "cache_read": 0,
        "cache_write": 0,
        "output": 0,
        "reasoning": 0,
        "total_tokens": 0,
        "cost_cny": 0.0,
        "unpriced_requests": 0,
        "by_model": [],
        "by_tier": [],
        "by_source": [],
        "generated_at": tzutil.iso_utc(datetime.now(timezone.utc)),
    }


class Ledger:
    """Thin, thread-safe wrapper around the usage database."""

    def __init__(self, path: str | Path | None = None, *, dedupe: bool = True):
        if path is None:
            from . import paths

            path = paths.db_path()
        self.path = Path(path)
        self.dedupe = bool(dedupe)
        self._lock = threading.RLock()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            logger.warning("cannot create ledger directory %s", self.path.parent, exc_info=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA busy_timeout=5000")
                self._conn.execute("PRAGMA synchronous=NORMAL")
                # A gateway holds this connection open for weeks and commits once
                # per provider request. The default 1000-page autocheckpoint lets
                # the -wal sidecar grow to ~4 MiB; 256 pages (~1 MiB) keeps a
                # long-lived deployment tidy at no meaningful I/O cost.
                self._conn.execute("PRAGMA wal_autocheckpoint=256")
                self._conn.executescript(SCHEMA_SQL)
                self._conn.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
                    (SCHEMA_VERSION,),
                )
                self._conn.commit()
            except sqlite3.Error:
                logger.warning("ledger initialisation failed", exc_info=True)

    # -- lifecycle ---------------------------------------------------------
    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                logger.debug("ledger close failed", exc_info=True)

    def __enter__(self) -> "Ledger":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- writes ------------------------------------------------------------
    def record(self, event: UsageEvent) -> bool:
        """Insert one usage row. Returns True when a new row was written."""

        values = (
            event.ts_utc, event.day, event.month, event.session_id or None,
            event.turn_id or None, event.api_request_id or None, event.model or None,
            event.provider or None, event.tier or pricing_mod.TIER_UNKNOWN,
            event.source or "main", event.aux_task or None,
            int(event.input_uncached), int(event.cache_read), int(event.cache_write),
            int(event.output), int(event.reasoning), int(event.total),
            event.cost_cny, event.pricing_version,
        )
        dedupe = self.dedupe and bool(event.api_request_id)
        statement = (
            "INSERT OR IGNORE INTO usage_events ("
            "ts_utc, day, month, session_id, turn_id, api_request_id, model, provider,"
            " tier, source, aux_task, input_uncached, cache_read, cache_write, output,"
            " reasoning, total, cost_cny, pricing_version"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            if dedupe
            else "INSERT INTO usage_events ("
            "ts_utc, day, month, session_id, turn_id, api_request_id, model, provider,"
            " tier, source, aux_task, input_uncached, cache_read, cache_write, output,"
            " reasoning, total, cost_cny, pricing_version"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        )
        with self._lock:
            try:
                cursor = self._conn.execute(statement, values)
                self._conn.commit()
                return cursor.rowcount > 0
            except sqlite3.Error:
                logger.warning("failed to record usage event", exc_info=True)
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                return False

    def count(self) -> int:
        with self._lock:
            try:
                row = self._conn.execute("SELECT COUNT(*) AS n FROM usage_events").fetchone()
                return int(row["n"]) if row else 0
            except sqlite3.Error:
                logger.warning("count failed", exc_info=True)
                return 0

    def earliest_day(self) -> str | None:
        with self._lock:
            try:
                row = self._conn.execute("SELECT MIN(day) AS d FROM usage_events").fetchone()
                return row["d"] if row and row["d"] else None
            except sqlite3.Error:
                return None

    # -- aggregation -------------------------------------------------------
    def aggregate(
        self,
        *,
        day: str | None = None,
        month: str | None = None,
        session_id: str | None = None,
        since: str | None = None,
        until: str | None = None,
        kind: str | None = None,
        key: str | None = None,
    ) -> dict:
        where: list[str] = []
        params: list[Any] = []
        if day:
            where.append("day = ?")
            params.append(day)
            kind = kind or "day"
            key = key if key is not None else day
        if month:
            where.append("month = ?")
            params.append(month)
            kind = kind or "month"
            key = key if key is not None else month
        if session_id:
            where.append("session_id = ?")
            params.append(session_id)
            kind = kind or "session"
            key = key if key is not None else session_id
        if since:
            where.append("day >= ?")
            params.append(since)
        if until:
            where.append("day <= ?")
            params.append(until)
        if kind is None:
            kind = "all"
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        summary = empty_summary(kind, key, since, until)
        with self._lock:
            try:
                totals = self._conn.execute(
                    f"SELECT COUNT(*) AS requests, {_SUM_SQL}, "
                    "COALESCE(SUM(cost_cny), 0) AS cost_cny, "
                    "COALESCE(SUM(CASE WHEN cost_cny IS NULL THEN 1 ELSE 0 END), 0) AS unpriced "
                    f"FROM usage_events{clause}",
                    params,
                ).fetchone()
                if totals is not None:
                    summary["requests"] = int(totals["requests"] or 0)
                    for column in _TOKEN_COLUMNS:
                        if column == "total":
                            # ``total`` is the provider-reported figure; the
                            # summary exposes the computed ``total_tokens``.
                            continue
                        summary[column] = int(totals[column] or 0)
                    summary["cost_cny"] = float(totals["cost_cny"] or 0.0)
                    summary["unpriced_requests"] = int(totals["unpriced"] or 0)
                summary["total_tokens"] = sum(int(summary[c] or 0) for c in
                                              ("input_uncached", "cache_read", "cache_write", "output"))
                summary["by_model"] = self._grouped(
                    "COALESCE(model, '')", clause, params, order="cost"
                )
                summary["by_tier"] = self._grouped(
                    "COALESCE(tier, 'unknown')", clause, params, order="tier"
                )
                summary["by_source"] = self._grouped(
                    "COALESCE(source, 'main')", clause, params, order="source"
                )
            except sqlite3.Error:
                logger.warning("aggregate query failed", exc_info=True)
        return summary

    def _grouped(self, expression: str, clause: str, params: list[Any], *, order: str) -> list[dict]:
        rows = self._conn.execute(
            f"SELECT {expression} AS grp, COUNT(*) AS requests, {_SUM_SQL}, "
            "COALESCE(SUM(cost_cny), 0) AS cost_cny, "
            "COALESCE(SUM(CASE WHEN cost_cny IS NULL THEN 1 ELSE 0 END), 0) AS unpriced "
            f"FROM usage_events{clause} GROUP BY grp",
            params,
        ).fetchall()
        items: list[dict] = []
        for row in rows:
            item = {
                "requests": int(row["requests"] or 0),
                "input_uncached": int(row["input_uncached"] or 0),
                "cache_read": int(row["cache_read"] or 0),
                "cache_write": int(row["cache_write"] or 0),
                "output": int(row["output"] or 0),
                "reasoning": int(row["reasoning"] or 0),
                "total_tokens": sum(int(row[c] or 0) for c in
                                    ("input_uncached", "cache_read", "cache_write", "output")),
                "cost_cny": float(row["cost_cny"] or 0.0),
                "unpriced_requests": int(row["unpriced"] or 0),
            }
            item[{"COALESCE(model, '')": "model", "COALESCE(tier, 'unknown')": "tier",
                  "COALESCE(source, 'main')": "source"}.get(expression, "key")] = row["grp"]
            items.append(item)
        if order == "cost":
            items.sort(key=lambda i: (-i["cost_cny"], str(i.get("model", ""))))
        elif order == "tier":
            rank = {pricing_mod.TIER_PEAK: 0, pricing_mod.TIER_OFF_PEAK: 1, pricing_mod.TIER_UNKNOWN: 2}
            items.sort(key=lambda i: (rank.get(str(i.get("tier")), 9), str(i.get("tier"))))
        elif order == "source":
            rank = {"main": 0, "auxiliary": 1}
            items.sort(key=lambda i: (rank.get(str(i.get("source")), 9), str(i.get("source"))))
        return items

    # -- convenience summaries --------------------------------------------
    def day_summary(self, day: str) -> dict:
        return self.aggregate(day=day)

    def month_summary(self, month: str) -> dict:
        return self.aggregate(month=month)

    def session_summary(self, session_id: str) -> dict:
        return self.aggregate(session_id=session_id)

    def range_summary(self, start_day: str, end_day: str) -> dict:
        return self.aggregate(since=start_day, until=end_day, kind="range",
                              key=f"{start_day}..{end_day}")

    def all_summary(self) -> dict:
        return self.aggregate()

    def today_summary(self, now: datetime | None = None, tz=None) -> dict:
        tz = tz or tzutil.resolve_tz(None)
        local = (now or datetime.now(timezone.utc)).astimezone(tz)
        return self.day_summary(tzutil.day_key(local))

    def this_month_summary(self, now: datetime | None = None, tz=None) -> dict:
        tz = tz or tzutil.resolve_tz(None)
        local = (now or datetime.now(timezone.utc)).astimezone(tz)
        return self.month_summary(tzutil.month_key(local))

    # -- period finalisation ----------------------------------------------
    def report_exists(self, period_type: str, key: str) -> bool:
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT 1 FROM reports WHERE period_type = ? AND period_key = ?",
                    (period_type, key),
                ).fetchone()
                return row is not None
            except sqlite3.Error:
                logger.warning("report_exists failed", exc_info=True)
                return False

    def stored_report(self, period_type: str, key: str) -> dict | None:
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT payload_json FROM reports WHERE period_type = ? AND period_key = ?",
                    (period_type, key),
                ).fetchone()
            except sqlite3.Error:
                logger.warning("stored_report failed", exc_info=True)
                return None
        if row is None:
            return None
        try:
            return json.loads(row["payload_json"])
        except (TypeError, ValueError):
            logger.warning("corrupt stored report %s/%s", period_type, key)
            return None

    def finalize_period(self, period_type: str, key: str,
                        now: datetime | None = None, tz=None) -> dict:
        """Freeze a period's numbers idempotently.

        A period that has already ended is written once and never recomputed —
        that is the closed statement the user saw.  A period that is still
        running (today, or the current month) can be snapshotted on demand by
        ``/billing report``, but it stays ``open`` and is refreshed on the next
        call so a mid-period snapshot never masquerades as final.

        The write is ``INSERT ... ON CONFLICT DO UPDATE``; closed rows are
        returned before we reach it, so an upsert can only ever touch an open row.
        A unique primary key makes concurrent callers race-safe.
        """

        if period_type not in ("day", "month"):
            raise ValueError(f"unsupported period_type: {period_type!r}")
        moment = now or datetime.now(timezone.utc)
        ended = _period_has_ended(period_type, key, moment, tz)
        stored = self.stored_report(period_type, key)
        if stored is not None and stored.get("finalized") and ended:
            # A closed period is frozen: re-aggregating it would let a late
            # backfill rewrite a statement the user already saw.  A row that
            # *claims* to be final for a period that has not ended yet (an older
            # build wrote those, or the clock moved backwards) is not trusted —
            # it falls through and is refreshed below.
            return stored
        payload = self.day_summary(key) if period_type == "day" else self.month_summary(key)
        payload["period"]["kind"] = period_type
        payload["period"]["key"] = key
        payload["finalized"] = ended
        payload["open"] = not ended
        payload["generated_at"] = tzutil.iso_utc(moment)
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO reports (period_type, period_key, generated_at,"
                    " total_cost_cny, payload_json) VALUES (?,?,?,?,?)"
                    " ON CONFLICT(period_type, period_key) DO UPDATE SET"
                    " generated_at=excluded.generated_at,"
                    " total_cost_cny=excluded.total_cost_cny,"
                    " payload_json=excluded.payload_json",
                    (period_type, key, payload["generated_at"], float(payload["cost_cny"]),
                     json.dumps(payload, ensure_ascii=False)),
                )
                self._conn.commit()
            except sqlite3.Error:
                logger.warning("finalize_period write failed", exc_info=True)
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
        return self.stored_report(period_type, key) or payload

    def finalize_daily(self, day: str, now: datetime | None = None, tz=None) -> dict:
        return self.finalize_period("day", day, now=now, tz=tz)

    def finalize_monthly(self, month: str, now: datetime | None = None, tz=None) -> dict:
        return self.finalize_period("month", month, now=now, tz=tz)

    def list_reports(self, period_type: str | None = None, limit: int = 50) -> list[dict]:
        sql = "SELECT period_type, period_key, generated_at, total_cost_cny FROM reports"
        params: list[Any] = []
        if period_type:
            sql += " WHERE period_type = ?"
            params.append(period_type)
        sql += " ORDER BY period_key DESC LIMIT ?"
        params.append(int(limit))
        with self._lock:
            try:
                rows = self._conn.execute(sql, params).fetchall()
            except sqlite3.Error:
                logger.warning("list_reports failed", exc_info=True)
                return []
        return [dict(row) for row in rows]

    # -- pending periods ---------------------------------------------------
    def _closed_keys(self, period_type: str) -> set[str]:
        """Period keys whose stored report is a *closed* statement.

        Row existence is not enough: an on-demand snapshot of a still-running
        period is stored with ``finalized=False, open=True`` and must not
        suppress the real rollup when the period later ends.  Corrupt payloads
        are treated as not closed (the period is rolled up again, harmlessly).
        """

        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT period_key, payload_json FROM reports WHERE period_type = ?",
                    (period_type,),
                ).fetchall()
            except sqlite3.Error:
                logger.warning("_closed_keys failed", exc_info=True)
                return set()
        closed: set[str] = set()
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict) and payload.get("finalized"):
                closed.add(row["period_key"])
        return closed

    def pending_days(self, now: datetime, tz, keep_days: int = 0) -> list[str]:
        """Days that already ended, contain data, and are not closed yet.

        Only days with at least one ledger row are returned: finalising empty
        days would create a wall of zero reports for a user who was on holiday.
        The explicit "yesterday" rollup in the scheduler still runs every day, so
        a quiet day is reported once and then left alone.
        """

        local = (now or datetime.now(timezone.utc)).astimezone(tz)
        today = tzutil.day_key(local)
        params: list[Any] = [today]
        sql = "SELECT DISTINCT day FROM usage_events WHERE day < ?"
        if keep_days and keep_days > 0:
            floor = tzutil.shift_day(today, -int(keep_days))
            sql += " AND day >= ?"
            params.append(floor)
        sql += " ORDER BY day"
        with self._lock:
            try:
                rows = self._conn.execute(sql, params).fetchall()
            except sqlite3.Error:
                logger.warning("pending_days failed", exc_info=True)
                return []
        closed = self._closed_keys("day")
        return [row["day"] for row in rows if row["day"] and row["day"] not in closed]

    def pending_months(self, now: datetime, tz) -> list[str]:
        """Months that already ended, contain data, and are not closed yet."""

        local = (now or datetime.now(timezone.utc)).astimezone(tz)
        current = tzutil.month_key(local)
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT DISTINCT month FROM usage_events WHERE month < ? ORDER BY month",
                    (current,),
                ).fetchall()
            except sqlite3.Error:
                logger.warning("pending_months failed", exc_info=True)
                return []
        closed = self._closed_keys("month")
        return [row["month"] for row in rows if row["month"] and row["month"] not in closed]

    def is_closed(self, period_type: str, key: str) -> bool:
        """True when ``key`` has a closed (``finalized=True``) stored report."""

        stored = self.stored_report(period_type, key)
        return bool(stored and stored.get("finalized"))

    # -- maintenance -------------------------------------------------------
    def prune(self, before_day: str) -> int:
        with self._lock:
            try:
                cursor = self._conn.execute(
                    "DELETE FROM usage_events WHERE day < ?", (before_day,)
                )
                self._conn.commit()
                return int(cursor.rowcount or 0)
            except sqlite3.Error:
                logger.warning("prune failed", exc_info=True)
                return 0

    # -- exports -----------------------------------------------------------
    def _query_events(self, summary: Mapping[str, Any]) -> list[sqlite3.Row]:
        period = summary.get("period") or {}
        where: list[str] = []
        params: list[Any] = []
        if period.get("kind") == "day" and period.get("key"):
            where.append("day = ?")
            params.append(period["key"])
        elif period.get("kind") == "month" and period.get("key"):
            where.append("month = ?")
            params.append(period["key"])
        elif period.get("kind") == "session" and period.get("key"):
            where.append("session_id = ?")
            params.append(period["key"])
        else:
            if period.get("start"):
                where.append("day >= ?")
                params.append(period["start"])
            if period.get("end"):
                where.append("day <= ?")
                params.append(period["end"])
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        with self._lock:
            try:
                return self._conn.execute(
                    f"SELECT * FROM usage_events{clause} ORDER BY ts_utc", params
                ).fetchall()
            except sqlite3.Error:
                logger.warning("export query failed", exc_info=True)
                return []

    def export_json(self, summary: Mapping[str, Any] | None = None) -> str:
        summary = summary or self.all_summary()
        rows = [dict(row) for row in self._query_events(summary)]
        return json.dumps({"summary": summary, "events": rows},
                          ensure_ascii=False, indent=2)

    def export_csv(self, summary: Mapping[str, Any] | None = None) -> str:
        import csv
        import io

        summary = summary or self.all_summary()
        rows = self._query_events(summary)
        buffer = io.StringIO()
        columns = ["ts_utc", "day", "month", "session_id", "turn_id", "api_request_id",
                   "model", "provider", "tier", "source", "aux_task", "input_uncached",
                   "cache_read", "cache_write", "output", "reasoning", "total", "cost_cny"]
        writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({column: row[column] for column in columns})
        return buffer.getvalue()
