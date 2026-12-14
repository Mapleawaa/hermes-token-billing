"""Scheduler tests: day/month rollover, catch-up, idempotency, next_run (SPEC §9)."""

import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402


def ledger_mod():
    return harness.module("ledger")


def scheduler_mod():
    return harness.module("scheduler")


def make_ledger_and_config(testcase, overrides=None):
    ledger = ledger_mod().Ledger(str(testcase.tmpdir / "usage.db"))
    testcase.addCleanup(ledger.close)
    config = harness.make_config(overrides)
    return ledger, config


def record_day(ledger, day, month=None, request_id=None, cost=0.001,
               input_uncached=100, tier="off_peak"):
    """Insert a UsageEvent-shaped row for a given local day."""

    UsageEvent = ledger_mod().UsageEvent
    month = month or day[:7]
    event = UsageEvent(
        ts_utc=f"{day}T04:00:00+00:00",
        day=day,
        month=month,
        session_id="s",
        turn_id="t",
        api_request_id=request_id or f"req-{day}-{input_uncached}-{cost}",
        model="deepseek-v4.1-flash",
        provider="bailian",
        tier=tier,
        source="main",
        input_uncached=input_uncached,
        output=10,
        total=input_uncached + 10,
        cost_cny=cost,
    )
    assert ledger.record(event)


class SchedulerTickTests(harness.PluginTestCase):
    def make_scheduler(self, overrides=None, reports_dir=None):
        ledger, config = make_ledger_and_config(self, overrides)
        mod = scheduler_mod()
        scheduler = mod.ReportScheduler(
            ledger, config, reports_dir=reports_dir
        )
        self.addCleanup(scheduler.stop)
        return scheduler, ledger, config

    def finalized_keys(self, result, period_type="day"):
        return [item["key"] for item in result["finalized"]
                if item["period_type"] == period_type]

    def test_day_rollover_finalizes_yesterday(self):
        scheduler, ledger, _ = self.make_scheduler()
        record_day(ledger, "2026-10-17", request_id="a")
        now = harness.utc_at(2026, 10, 18, 0, 30)  # just after midnight
        result = scheduler.tick(now)
        self.assertIn("2026-10-17", self.finalized_keys(result))
        self.assertTrue(ledger.report_exists("day", "2026-10-17"))

    def test_quiet_day_still_gets_zero_daily_report(self):
        # User requirement "每天零点统计上一天": even with no traffic, yesterday
        # is finalized (a zero row), while pending_days stays empty.
        scheduler, ledger, _ = self.make_scheduler()
        now = harness.utc_at(2026, 10, 18, 0, 30)
        result = scheduler.tick(now)
        self.assertIn("2026-10-17", self.finalized_keys(result))
        stored = ledger.stored_report("day", "2026-10-17")
        self.assertIsNotNone(stored)
        self.assertEqual(stored["requests"], 0)
        self.assertEqual(ledger.pending_days(now, harness.TZ), [])

    def test_midday_open_snapshot_is_closed_at_rollover(self):
        # `/billing report day` during the day stores an OPEN snapshot.  The
        # 00:00 rollover must still close that day with the full numbers;
        # otherwise the snapshot silently freezes the day at its midday value.
        scheduler, ledger, _ = self.make_scheduler()
        record_day(ledger, "2026-10-18", request_id="noon", cost=0.001)
        noon = harness.utc_at(2026, 10, 18, 12, 0)
        snapshot = ledger.finalize_daily("2026-10-18", now=noon, tz=harness.TZ)
        self.assertIs(snapshot["open"], True)
        self.assertEqual(snapshot["requests"], 1)

        record_day(ledger, "2026-10-18", request_id="evening", cost=0.002)
        result = scheduler.tick(harness.utc_at(2026, 10, 19, 0, 30))
        self.assertIn("2026-10-18", self.finalized_keys(result))
        stored = ledger.stored_report("day", "2026-10-18")
        self.assertIs(stored["finalized"], True)
        self.assertIs(stored["open"], False)
        self.assertEqual(stored["requests"], 2)
        self.assertAlmostEqual(stored["cost_cny"], 0.003)

    def test_midmonth_open_snapshot_is_closed_at_month_switch(self):
        scheduler, ledger, _ = self.make_scheduler()
        record_day(ledger, "2026-10-05", request_id="a", cost=0.001)
        snapshot = ledger.finalize_monthly(
            "2026-10", now=harness.utc_at(2026, 10, 19, 12, 0), tz=harness.TZ)
        self.assertIs(snapshot["open"], True)
        record_day(ledger, "2026-10-31", request_id="b", cost=0.002)
        result = scheduler.tick(harness.utc_at(2026, 11, 1, 0, 30))
        self.assertIn("2026-10", self.finalized_keys(result, "month"))
        stored = ledger.stored_report("month", "2026-10")
        self.assertIs(stored["finalized"], True)
        self.assertEqual(stored["requests"], 2)

    def test_pending_days_skips_days_without_data(self):
        scheduler, ledger, _ = self.make_scheduler()
        record_day(ledger, "2026-10-10", request_id="a")
        record_day(ledger, "2026-10-16", request_id="b")
        now = harness.utc_at(2026, 10, 18, 12, 0)
        # 10-17 has no rows -> pending_days excludes it, but the scheduler's
        # explicit "yesterday" rollup still finalizes it.
        self.assertEqual(ledger.pending_days(now, harness.TZ),
                         ["2026-10-10", "2026-10-16"])
        result = scheduler.tick(now)
        keys = self.finalized_keys(result)
        for day in ("2026-10-10", "2026-10-16", "2026-10-17"):
            self.assertIn(day, keys)
        self.assertNotIn("2026-10-15", keys)

    def test_repeated_tick_is_idempotent(self):
        scheduler, ledger, _ = self.make_scheduler()
        record_day(ledger, "2026-10-17", request_id="a")
        now = harness.utc_at(2026, 10, 18, 0, 30)
        first = scheduler.tick(now)
        self.assertTrue(first["finalized"])
        second = scheduler.tick(now)
        self.assertEqual(second["finalized"], [])
        self.assertEqual(ledger.count(), 1)
        # And the stored payload did not change.
        stored = ledger.stored_report("day", "2026-10-17")
        self.assertEqual(stored["requests"], 1)

    def test_tick_does_not_finalize_today(self):
        scheduler, ledger, _ = self.make_scheduler()
        record_day(ledger, "2026-10-18", request_id="a")
        now = harness.utc_at(2026, 10, 18, 12, 0)
        scheduler.tick(now)
        self.assertFalse(ledger.report_exists("day", "2026-10-18"))

    def test_month_end_finalizes_current_month(self):
        scheduler, ledger, _ = self.make_scheduler()
        record_day(ledger, "2026-10-31", request_id="a")
        now = harness.utc_at(2026, 10, 31, 23, 59, 30)
        result = scheduler.tick(now)
        self.assertIn("2026-10", self.finalized_keys(result, "month"))
        self.assertTrue(ledger.report_exists("month", "2026-10"))

    def test_month_end_before_monthly_time_does_not_finalize_month(self):
        scheduler, ledger, _ = self.make_scheduler()
        record_day(ledger, "2026-10-31", request_id="a")
        now = harness.utc_at(2026, 10, 31, 23, 0)
        result = scheduler.tick(now)
        self.assertEqual(self.finalized_keys(result, "month"), [])
        self.assertFalse(ledger.report_exists("month", "2026-10"))

    def test_month_end_anchor_snapshots_open_then_switch_closes(self):
        # At 23:59:30 on the last day the month has not *ended* yet, so the
        # month-end anchor writes an OPEN snapshot (finalized=False) that already
        # contains the month's numbers; the month switch then closes it.
        scheduler, ledger, _ = self.make_scheduler()
        record_day(ledger, "2026-10-05", request_id="a", cost=0.001)
        snapshot = ledger.finalize_monthly(
            "2026-10", now=harness.utc_at(2026, 10, 19, 12, 0), tz=harness.TZ)
        self.assertIs(snapshot["open"], True)
        record_day(ledger, "2026-10-31", request_id="b", cost=0.002)
        result = scheduler.tick(harness.utc_at(2026, 10, 31, 23, 59, 30))
        self.assertIn("2026-10", self.finalized_keys(result, "month"))
        stored = ledger.stored_report("month", "2026-10")
        self.assertIs(stored["finalized"], False)
        self.assertIs(stored["open"], True)
        self.assertEqual(stored["requests"], 2)

        # One tick after the month switch closes it with the same numbers.
        closed = scheduler.tick(harness.utc_at(2026, 11, 1, 0, 30))
        self.assertIn("2026-10", self.finalized_keys(closed, "month"))
        stored = ledger.stored_report("month", "2026-10")
        self.assertIs(stored["finalized"], True)
        self.assertIs(stored["open"], False)
        self.assertEqual(stored["requests"], 2)

    def test_month_end_does_not_rewrite_a_closed_month(self):
        # A month that is already closed is never recomputed by a later tick.
        scheduler, ledger, _ = self.make_scheduler()
        record_day(ledger, "2026-09-05", request_id="a", cost=0.001)
        ledger.finalize_monthly("2026-09",
                                now=harness.utc_at(2026, 10, 5, 12, 0),
                                tz=harness.TZ)
        self.assertTrue(ledger.is_closed("month", "2026-09"))
        result = scheduler.tick(harness.utc_at(2026, 10, 31, 23, 59, 40))
        self.assertNotIn("2026-09", self.finalized_keys(result, "month"))
        self.assertNotIn("2026-09", ledger.pending_months(
            harness.utc_at(2026, 10, 31, 23, 59, 40), harness.TZ))

    def test_catch_up_false_rolls_up_open_yesterday_snapshot(self):
        scheduler, ledger, _ = self.make_scheduler({"scheduler": {"catch_up": False}})
        record_day(ledger, "2026-10-17", request_id="a", cost=0.001)
        snapshot = ledger.finalize_daily(
            "2026-10-17", now=harness.utc_at(2026, 10, 17, 12, 0), tz=harness.TZ)
        self.assertIs(snapshot["open"], True)
        result = scheduler.tick(harness.utc_at(2026, 10, 18, 12, 0))
        self.assertIn("2026-10-17", self.finalized_keys(result))
        self.assertIs(ledger.stored_report("day", "2026-10-17")["finalized"], True)

    def test_month_switch_finalizes_previous_month(self):
        scheduler, ledger, _ = self.make_scheduler()
        record_day(ledger, "2026-10-15", request_id="a")
        now = harness.utc_at(2026, 11, 1, 0, 30)
        result = scheduler.tick(now)
        self.assertIn("2026-10", self.finalized_keys(result, "month"))
        self.assertTrue(ledger.report_exists("month", "2026-10"))

    def test_catch_up_multiple_days(self):
        scheduler, ledger, _ = self.make_scheduler({"scheduler": {"catch_up": True}})
        for day in ("2026-10-10", "2026-10-11", "2026-10-12"):
            record_day(ledger, day, request_id=f"r-{day}")
        now = harness.utc_at(2026, 10, 18, 12, 0)
        result = scheduler.tick(now)
        keys = self.finalized_keys(result)
        for day in ("2026-10-10", "2026-10-11", "2026-10-12"):
            self.assertIn(day, keys)
        self.assertEqual(ledger.pending_days(now, harness.TZ), [])

    def test_catch_up_false_only_yesterday(self):
        scheduler, ledger, _ = self.make_scheduler({"scheduler": {"catch_up": False}})
        record_day(ledger, "2026-10-10", request_id="old")
        record_day(ledger, "2026-10-17", request_id="yday")
        now = harness.utc_at(2026, 10, 18, 12, 0)
        result = scheduler.tick(now)
        keys = self.finalized_keys(result)
        self.assertIn("2026-10-17", keys)
        self.assertNotIn("2026-10-10", keys)

    def test_catch_up_false_before_daily_anchor(self):
        scheduler, ledger, _ = self.make_scheduler({"scheduler": {"catch_up": False}})
        record_day(ledger, "2026-10-16", request_id="a")
        # daily_time is 00:00: at any time on 10-17 the anchor has passed, so
        # this test uses a custom daily_time to exercise "before the anchor".
        scheduler.config = harness.make_config({
            "scheduler": {"catch_up": False, "daily_time": "23:00"}})
        now = harness.utc_at(2026, 10, 17, 12, 0)
        result = scheduler.tick(now)
        self.assertNotIn("2026-10-16", self.finalized_keys(result))

    def test_on_report_callback(self):
        calls = []
        ledger, config = make_ledger_and_config(self)
        scheduler = scheduler_mod().ReportScheduler(
            ledger, config, on_report=lambda *a: calls.append(a)
        )
        self.addCleanup(scheduler.stop)
        record_day(ledger, "2026-10-17", request_id="a")
        scheduler.tick(harness.utc_at(2026, 10, 18, 12, 0))
        self.assertTrue(calls)
        period_type, key, payload = calls[0]
        self.assertEqual(period_type, "day")
        self.assertEqual(key, "2026-10-17")
        self.assertIn("cost_cny", payload)

    def test_on_report_failure_does_not_break_tick(self):
        def boom(*args):
            raise RuntimeError("callback exploded")

        ledger, config = make_ledger_and_config(self)
        scheduler = scheduler_mod().ReportScheduler(ledger, config, on_report=boom)
        self.addCleanup(scheduler.stop)
        record_day(ledger, "2026-10-17", request_id="a")
        result = scheduler.tick(harness.utc_at(2026, 10, 18, 12, 0))
        self.assertIn("2026-10-17", self.finalized_keys(result))

    def test_reports_written_to_directory(self):
        reports_dir = self.tmpdir / "reports"
        scheduler, ledger, _ = self.make_scheduler(reports_dir=reports_dir)
        record_day(ledger, "2026-10-17", request_id="a")
        scheduler.tick(harness.utc_at(2026, 10, 18, 12, 0))
        files = list(reports_dir.iterdir())
        self.assertTrue(files)
        self.assertIn("daily-2026-10-17.md", [f.name for f in files])

    def test_keep_days_prunes_old_rows(self):
        scheduler, ledger, _ = self.make_scheduler(
            {"scheduler": {"keep_days": 10, "catch_up": True}})
        record_day(ledger, "2026-01-01", request_id="ancient")
        record_day(ledger, "2026-10-16", request_id="recent")
        result = scheduler.tick(harness.utc_at(2026, 10, 18, 12, 0))
        self.assertEqual(result["removed"], 1)
        self.assertEqual(ledger.count(), 1)

    def test_keep_days_zero_prunes_nothing(self):
        scheduler, ledger, _ = self.make_scheduler(
            {"scheduler": {"keep_days": 0}})
        record_day(ledger, "2020-01-01", request_id="ancient")
        result = scheduler.tick(harness.utc_at(2026, 10, 18, 12, 0))
        self.assertEqual(result["removed"], 0)
        self.assertGreaterEqual(ledger.count(), 1)

    def test_scheduler_disabled_does_nothing(self):
        scheduler, ledger, _ = self.make_scheduler(
            {"scheduler": {"enabled": False}})
        record_day(ledger, "2026-10-17", request_id="a")
        result = scheduler.tick(harness.utc_at(2026, 10, 18, 12, 0))
        self.assertEqual(result, {"finalized": [], "removed": 0})
        self.assertEqual(ledger.count(), 1)

    def test_tick_result_shape(self):
        scheduler, ledger, _ = self.make_scheduler()
        record_day(ledger, "2026-10-17", request_id="a")
        result = scheduler.tick(harness.utc_at(2026, 10, 18, 12, 0))
        self.assertIn("finalized", result)
        self.assertIn("removed", result)
        item = result["finalized"][0]
        for key in ("period_type", "key", "cost_cny", "total_tokens"):
            self.assertIn(key, item)


class SchedulerNextRunTests(harness.PluginTestCase):
    def make_scheduler(self, overrides=None):
        ledger, config = make_ledger_and_config(self, overrides)
        scheduler = scheduler_mod().ReportScheduler(ledger, config)
        self.addCleanup(scheduler.stop)
        return scheduler

    def local_of(self, value):
        return value.astimezone(harness.TZ)

    def test_next_run_before_midnight_is_midnight(self):
        scheduler = self.make_scheduler()
        now = harness.utc_at(2026, 10, 18, 23, 0)
        nxt = scheduler.next_run(now)
        self.assertIsNotNone(nxt.tzinfo)
        local = self.local_of(nxt)
        self.assertEqual(local.date().isoformat(), "2026-10-19")
        self.assertEqual((local.hour, local.minute), (0, 0))
        self.assertLessEqual(local.second, 5)

    def test_next_run_right_after_midnight_is_tomorrow(self):
        scheduler = self.make_scheduler()
        now = harness.utc_at(2026, 10, 18, 0, 30)
        nxt = self.local_of(scheduler.next_run(now))
        self.assertEqual(nxt.date().isoformat(), "2026-10-19")

    def test_next_run_at_month_end_is_monthly_anchor(self):
        scheduler = self.make_scheduler()
        now = harness.utc_at(2026, 10, 31, 22, 0)
        nxt = self.local_of(scheduler.next_run(now))
        self.assertEqual(nxt.date().isoformat(), "2026-10-31")
        self.assertEqual((nxt.hour, nxt.minute), (23, 59))

    def test_next_run_mid_month_is_next_midnight(self):
        scheduler = self.make_scheduler()
        now = harness.utc_at(2026, 10, 15, 12, 0)
        nxt = self.local_of(scheduler.next_run(now))
        self.assertEqual(nxt.date().isoformat(), "2026-10-16")

    def test_next_run_never_in_the_past(self):
        scheduler = self.make_scheduler()
        for hour in (0, 6, 12, 18, 23):
            now = harness.utc_at(2026, 10, 18, hour, 0)
            self.assertGreater(scheduler.next_run(now), now)


class SchedulerThreadTests(harness.PluginTestCase):
    def test_start_stop_lifecycle(self):
        ledger, config = make_ledger_and_config(self)
        scheduler = scheduler_mod().ReportScheduler(
            ledger, config, clock=lambda: harness.utc_at(2026, 10, 18, 12, 0)
        )
        self.assertFalse(scheduler.running)
        self.assertTrue(scheduler.start())
        self.assertTrue(scheduler.running)
        # start() is idempotent.
        self.assertFalse(scheduler.start())
        scheduler.stop()
        self.assertFalse(scheduler.running)
        scheduler.stop()  # idempotent

    def test_thread_survives_tick_errors(self):
        ledger, config = make_ledger_and_config(self)

        class ExplodingLedger:
            def pending_days(self, *args, **kwargs):
                raise RuntimeError("boom")

            def pending_months(self, *args, **kwargs):
                raise RuntimeError("boom")

            def report_exists(self, *args, **kwargs):
                raise RuntimeError("boom")

            def prune(self, *args, **kwargs):
                raise RuntimeError("boom")

            def finalize_daily(self, *args, **kwargs):
                raise RuntimeError("boom")

            def finalize_monthly(self, *args, **kwargs):
                raise RuntimeError("boom")

        scheduler = scheduler_mod().ReportScheduler(
            ExplodingLedger(), config, clock=lambda: harness.utc_at(2026, 10, 18, 12, 0)
        )
        # A failing tick must be swallowed, not raised.
        result = scheduler.tick(harness.utc_at(2026, 10, 18, 12, 0))
        self.assertEqual(result["finalized"], [])
        scheduler.start()
        self.addCleanup(scheduler.stop)
        threading.Event().wait(0.05)
        self.assertTrue(scheduler.running)


if __name__ == "__main__":
    unittest.main(verbosity=2)
