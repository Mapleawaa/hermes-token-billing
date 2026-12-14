"""Background rollup scheduler.

Hermes is a long-running process (CLI session, gateway, Desktop backend), so the
plugin can roll periods over in-process instead of relying on an external cron.
The scheduler is:

* **idempotent** — every finalisation goes through
  ``Ledger.finalize_period`` which is keyed on ``(period_type, period_key)``;
* **catch-up aware** — a laptop that was asleep for a week finalises the missed
  days on the next tick;
* **cheap** — one wake-up per day boundary (plus one at the month end), not a
  polling loop;
* **crash-safe** — every exception is logged and the loop keeps running.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable, Mapping

from . import reports, tzutil
from .config import Config

logger = logging.getLogger(__name__)

_TICK_SLACK = timedelta(seconds=5)
_MAX_SLEEP_SECONDS = 3600.0


class ReportScheduler:
    """Rolls daily and monthly periods over in a daemon thread."""

    def __init__(
        self,
        ledger,
        config: Config,
        *,
        clock: Callable[[], datetime] | None = None,
        on_report: Callable[[str, str, Mapping], None] | None = None,
        reports_dir=None,
    ):
        self.ledger = ledger
        self.config = config
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.on_report = on_report
        self.reports_dir = reports_dir
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()

    # -- lifecycle ---------------------------------------------------------
    @property
    def running(self) -> bool:
        thread = self._thread
        return bool(thread and thread.is_alive())

    def start(self) -> bool:
        with self._lock:
            if self.running:
                return False
            self._stop.clear()
            thread = threading.Thread(target=self._loop, name="token-billing-scheduler",
                                      daemon=True)
            self._thread = thread
            thread.start()
            logger.info("token-billing scheduler started")
            return True

    def stop(self, timeout: float = 2.0) -> None:
        with self._lock:
            thread = self._thread
            self._thread = None
        self._stop.set()
        if thread and thread.is_alive():
            thread.join(timeout=timeout)

    # -- worker ------------------------------------------------------------
    def _loop(self) -> None:
        # Run once immediately: this is what makes catch-up work after downtime.
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - never kill the loop
                logger.warning("token-billing scheduler tick failed", exc_info=True)
            try:
                wait = self._seconds_until_next(now=self._now())
            except Exception:  # noqa: BLE001
                logger.debug("next_run failed; waiting 1h", exc_info=True)
                wait = _MAX_SLEEP_SECONDS
            if self._stop.wait(wait):
                return

    def _now(self) -> datetime:
        try:
            now = self.clock()
        except Exception:  # noqa: BLE001
            logger.debug("clock failed; using system time", exc_info=True)
            now = datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now

    def _local(self, now: datetime) -> datetime:
        return now.astimezone(self.config.tz)

    def _today_anchor(self, local_now: datetime, clock_str: str) -> datetime:
        anchor_time = tzutil.parse_clock(clock_str, "00:00")
        return datetime.combine(local_now.date(), anchor_time, tzinfo=local_now.tzinfo)

    def _month_end_anchor(self, local_now: datetime, clock_str: str) -> datetime:
        _, last_day = tzutil.month_bounds(local_now.year, local_now.month)
        anchor_time = tzutil.parse_clock(clock_str, "23:59")
        return datetime.combine(tzutil.parse_day(last_day), anchor_time,
                                tzinfo=local_now.tzinfo)

    def next_run(self, now: datetime | None = None) -> datetime:
        """Next local instant at which a rollup may be due (UTC, minute precision)."""

        now = now or self._now()
        local_now = self._local(now)
        candidates: list[datetime] = []
        try:
            today_anchor = self._today_anchor(local_now, self.config.daily_time)
            if today_anchor <= local_now:
                today_anchor += timedelta(days=1)
            candidates.append(today_anchor)
        except (TypeError, ValueError):
            candidates.append(local_now + timedelta(hours=1))
        try:
            month_end = self._month_end_anchor(local_now, self.config.monthly_time)
            if month_end <= local_now:
                nxt = local_now.replace(day=1) + timedelta(days=32)
                month_end = self._month_end_anchor(nxt.replace(day=1),
                                                   self.config.monthly_time)
            candidates.append(month_end)
        except (TypeError, ValueError):
            pass
        upcoming = [candidate for candidate in candidates if candidate > local_now]
        if not upcoming:
            return (local_now + timedelta(hours=1)).astimezone(timezone.utc)
        result = min(upcoming)
        return (result + _TICK_SLACK).astimezone(timezone.utc)

    def _seconds_until_next(self, now: datetime | None = None) -> float:
        target = self.next_run(now)
        seconds = (target - self._now()).total_seconds()
        if seconds <= 0:
            return 1.0
        return min(seconds, _MAX_SLEEP_SECONDS)

    # -- rollups -----------------------------------------------------------
    def tick(self, now: datetime | None = None) -> dict:
        """Finalise every period that is due. Safe to call repeatedly."""

        now = now or self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        local_now = self._local(now)
        finalized: list[dict] = []
        removed = 0

        if not self.config.scheduler_enabled:
            return {"finalized": finalized, "removed": removed}

        try:
            targets = self._due_periods(local_now)
        except Exception:  # noqa: BLE001
            logger.warning("computing due periods failed", exc_info=True)
            targets = []

        for period_type, key in targets:
            try:
                payload = (
                    self.ledger.finalize_daily(key, now=now, tz=self.config.tz)
                    if period_type == "day"
                    else self.ledger.finalize_monthly(key, now=now, tz=self.config.tz)
                )
            except Exception:  # noqa: BLE001
                logger.warning("finalize %s %s failed", period_type, key, exc_info=True)
                continue
            finalized.append({"period_type": period_type, "key": key,
                              "cost_cny": payload.get("cost_cny", 0.0),
                              "total_tokens": payload.get("total_tokens", 0)})
            self._emit(period_type, key, payload)

        try:
            keep_days = self.config.keep_days
            if keep_days > 0:
                cutoff = tzutil.shift_day(tzutil.day_key(local_now), -int(keep_days))
                removed = self.ledger.prune(cutoff)
                if removed:
                    logger.info("pruned %d usage rows older than %s", removed, cutoff)
        except Exception:  # noqa: BLE001
            logger.warning("pruning failed", exc_info=True)

        return {"finalized": finalized, "removed": removed}

    def _due_periods(self, local_now: datetime) -> list[tuple[str, str]]:
        due: list[tuple[str, str]] = []
        daily_anchor = self._today_anchor(local_now, self.config.daily_time)
        daily_due = local_now >= daily_anchor
        yesterday = tzutil.previous_day(local_now)

        if self.config.catch_up:
            try:
                due.extend(("day", day) for day in
                           self.ledger.pending_days(local_now, self.config.tz,
                                                    self.config.keep_days))
            except Exception:  # noqa: BLE001
                logger.debug("pending_days failed", exc_info=True)
            try:
                due.extend(("month", month) for month in
                           self.ledger.pending_months(local_now, self.config.tz))
            except Exception:  # noqa: BLE001
                logger.debug("pending_months failed", exc_info=True)
        # "Roll up yesterday at 00:00" must hold even on a day with no traffic:
        # the report is a zero row, not a missing one.
        if daily_due:
            try:
                # An on-demand snapshot of a still-running day is stored with
                # finalized=False, so only a *closed* row may suppress the rollup.
                if not self.ledger.is_closed("day", yesterday):
                    due.append(("day", yesterday))
            except Exception:  # noqa: BLE001
                logger.debug("is_closed failed", exc_info=True)

        # Finalise the current month once the month-end anchor has passed.
        if tzutil.is_last_day_of_month(local_now):
            try:
                anchor = self._month_end_anchor(local_now, self.config.monthly_time)
                if local_now >= anchor:
                    key = tzutil.month_key(local_now)
                    if ("month", key) not in due and not self.ledger.is_closed("month", key):
                        due.append(("month", key))
            except (TypeError, ValueError):
                pass

        # De-duplicate while preserving order (days first, then months).
        seen: set[tuple[str, str]] = set()
        unique: list[tuple[str, str]] = []
        for item in due:
            if item in seen:
                continue
            seen.add(item)
            unique.append(item)
        return unique

    def _emit(self, period_type: str, key: str, payload: Mapping) -> None:
        if self.reports_dir is not None:
            try:
                path = reports.write(
                    period_type, key, payload, self.reports_dir,
                    timezone_name=str(self.config.get("pricing.timezone", tzutil.DEFAULT_TZ)),
                )
                logger.info("wrote %s report %s", period_type, path)
            except Exception:  # noqa: BLE001
                logger.warning("writing %s report for %s failed", period_type, key,
                               exc_info=True)
        if self.on_report:
            try:
                self.on_report(period_type, key, payload)
            except Exception:  # noqa: BLE001
                logger.warning("on_report callback failed", exc_info=True)
