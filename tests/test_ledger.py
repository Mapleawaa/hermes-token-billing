"""Ledger tests: record / dedupe / aggregation / finalize / export (SPEC §6)."""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402


def ledger_mod():
    return harness.module("ledger")


_TOKEN_SUMMARY_COLUMNS = (
    "input_uncached", "cache_read", "cache_write", "output", "reasoning",
    "total_tokens",
)


def make_event(**overrides):
    UsageEvent = ledger_mod().UsageEvent
    data = {
        "ts_utc": "2026-10-18T04:00:00+00:00",
        "day": "2026-10-18",
        "month": "2026-10",
        "session_id": "sess-1",
        "turn_id": "turn-1",
        "api_request_id": "req-1",
        "model": "deepseek-v4.1-flash",
        "provider": "bailian",
        "tier": "off_peak",
        "source": "main",
        "input_uncached": 100,
        "cache_read": 10,
        "cache_write": 0,
        "output": 20,
        "reasoning": 0,
        "total": 130,
        "cost_cny": 0.0002,
        "pricing_version": "v1",
    }
    data.update(overrides)
    return UsageEvent(**data)


class LedgerTests(harness.PluginTestCase):
    def setUp(self):
        super().setUp()
        self.mod = ledger_mod()
        self.db = self.tmpdir / "usage.db"
        self.ledger = self.mod.Ledger(str(self.db))
        self.addCleanup(self.ledger.close)

    # -- schema ------------------------------------------------------------
    def _schema_names(self, kind):
        # NOTE: sqlite3's connection context manager does *not* close the
        # connection, and Windows refuses to delete an open database file, so
        # the connection is closed explicitly here.
        conn = sqlite3.connect(self.db)
        try:
            return {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type=?", (kind,))}
        finally:
            conn.close()

    def test_creates_database_and_tables(self):
        self.assertTrue(self.db.exists())
        tables = self._schema_names("table")
        for table in ("usage_events", "reports", "meta"):
            self.assertIn(table, tables)

    def test_schema_version_recorded(self):
        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(str(row[0]), "1")

    def test_parent_directory_created(self):
        nested = self.tmpdir / "a" / "b" / "usage.db"
        ledger = self.mod.Ledger(str(nested))
        self.addCleanup(ledger.close)
        self.assertTrue(nested.exists())

    def test_unique_index_on_api_request_id(self):
        self.assertIn("ux_usage_req", self._schema_names("index"))

    # -- record / dedupe ---------------------------------------------------
    def test_record_returns_true_for_new_row(self):
        self.assertTrue(self.ledger.record(make_event()))
        self.assertEqual(self.ledger.count(), 1)

    def test_record_dedupes_by_api_request_id(self):
        self.assertTrue(self.ledger.record(make_event(api_request_id="same")))
        self.assertFalse(self.ledger.record(make_event(api_request_id="same")))
        self.assertEqual(self.ledger.count(), 1)

    def test_empty_api_request_id_is_not_deduped(self):
        self.assertTrue(self.ledger.record(make_event(api_request_id="")))
        self.assertTrue(self.ledger.record(make_event(api_request_id="")))
        self.assertEqual(self.ledger.count(), 2)

    def test_dedupe_disabled_still_inserts_distinct_requests(self):
        plain = self.mod.Ledger(str(self.tmpdir / "plain.db"), dedupe=False)
        self.addCleanup(plain.close)
        self.assertTrue(plain.record(make_event(api_request_id="a")))
        self.assertTrue(plain.record(make_event(api_request_id="b")))
        self.assertEqual(plain.count(), 2)

    def test_dedupe_disabled_duplicate_id_is_swallowed_not_raised(self):
        # SPEC §6 mandates the UNIQUE index on api_request_id, so a duplicate id
        # can never be stored; with dedupe=False the implementation falls back to
        # a plain INSERT whose IntegrityError must be logged and reported as
        # "not recorded", never propagated to the caller.
        plain = self.mod.Ledger(str(self.tmpdir / "plain.db"), dedupe=False)
        self.addCleanup(plain.close)
        self.assertTrue(plain.record(make_event(api_request_id="same")))
        self.assertFalse(plain.record(make_event(api_request_id="same")))
        self.assertEqual(plain.count(), 1)

    def test_record_swallows_bad_data(self):
        # A non-existent required column value type must not raise.
        event = make_event()
        event.day = None  # NOT NULL violation
        self.assertFalse(self.ledger.record(event))
        self.assertEqual(self.ledger.count(), 0)

    # -- aggregation -------------------------------------------------------
    def test_day_summary(self):
        self.ledger.record(make_event(api_request_id="a"))
        self.ledger.record(make_event(api_request_id="b", cost_cny=0.0003,
                                      input_uncached=50))
        summary = self.ledger.day_summary("2026-10-18")
        self.assertEqual(summary["requests"], 2)
        self.assertEqual(summary["input_uncached"], 150)
        self.assertEqual(summary["cache_read"], 20)
        self.assertEqual(summary["output"], 40)
        self.assertEqual(summary["total_tokens"], 150 + 20 + 40)
        self.assertAlmostEqual(summary["cost_cny"], 0.0005)
        self.assertEqual(summary["period"]["kind"], "day")
        self.assertEqual(summary["period"]["key"], "2026-10-18")

    def test_month_summary(self):
        self.ledger.record(make_event(api_request_id="a", day="2026-10-01"))
        self.ledger.record(make_event(api_request_id="b", day="2026-10-31"))
        self.ledger.record(make_event(api_request_id="c", day="2026-11-01",
                                      month="2026-11"))
        self.assertEqual(self.ledger.month_summary("2026-10")["requests"], 2)
        self.assertEqual(self.ledger.month_summary("2026-11")["requests"], 1)

    def test_session_summary(self):
        self.ledger.record(make_event(api_request_id="a", session_id="s1"))
        self.ledger.record(make_event(api_request_id="b", session_id="s2"))
        summary = self.ledger.session_summary("s1")
        self.assertEqual(summary["requests"], 1)
        self.assertEqual(summary["period"]["kind"], "session")
        self.assertEqual(summary["period"]["key"], "s1")

    def test_range_summary(self):
        for day in ("2026-10-01", "2026-10-15", "2026-11-01"):
            self.ledger.record(make_event(api_request_id=f"r-{day}", day=day))
        summary = self.ledger.range_summary("2026-10-01", "2026-10-31")
        self.assertEqual(summary["requests"], 2)
        self.assertEqual(summary["period"]["kind"], "range")

    def test_all_summary(self):
        self.ledger.record(make_event(api_request_id="a"))
        self.ledger.record(make_event(api_request_id="b"))
        self.assertEqual(self.ledger.all_summary()["requests"], 2)

    def test_today_summary_uses_tz(self):
        now = harness.utc_at(2026, 10, 18, 12, 0)  # 2026-10-18 12:00 CST
        self.ledger.record(make_event(api_request_id="today", day="2026-10-18"))
        self.ledger.record(make_event(api_request_id="yday", day="2026-10-17"))
        summary = self.ledger.today_summary(now, harness.TZ)
        self.assertEqual(summary["requests"], 1)

    def test_this_month_summary(self):
        now = harness.utc_at(2026, 10, 18, 12, 0)
        self.ledger.record(make_event(api_request_id="a", month="2026-10"))
        self.ledger.record(make_event(api_request_id="b", month="2026-09"))
        self.assertEqual(
            self.ledger.this_month_summary(now, harness.TZ)["requests"], 1)

    def test_by_model_sorted_by_cost_desc(self):
        self.ledger.record(make_event(api_request_id="a", model="cheap", cost_cny=0.01))
        self.ledger.record(make_event(api_request_id="b", model="pricey", cost_cny=1.0))
        self.ledger.record(make_event(api_request_id="c", model="pricey", cost_cny=1.0))
        by_model = self.ledger.day_summary("2026-10-18")["by_model"]
        self.assertEqual(by_model[0]["model"], "pricey")
        self.assertEqual(by_model[0]["requests"], 2)
        self.assertEqual(by_model[1]["model"], "cheap")

    def test_by_tier_fixed_order(self):
        self.ledger.record(make_event(api_request_id="a", tier="off_peak"))
        self.ledger.record(make_event(api_request_id="b", tier="peak"))
        self.ledger.record(make_event(api_request_id="c", tier="unknown"))
        tiers = [item["tier"] for item in self.ledger.day_summary("2026-10-18")["by_tier"]]
        self.assertEqual(tiers, ["peak", "off_peak", "unknown"])

    def test_by_source_fixed_order(self):
        self.ledger.record(make_event(api_request_id="a", source="auxiliary"))
        self.ledger.record(make_event(api_request_id="b", source="main"))
        sources = [item["source"]
                   for item in self.ledger.day_summary("2026-10-18")["by_source"]]
        self.assertEqual(sources, ["main", "auxiliary"])

    def test_unpriced_requests_counted_without_cost(self):
        self.ledger.record(make_event(api_request_id="a", cost_cny=None))
        self.ledger.record(make_event(api_request_id="b", cost_cny=0.5))
        summary = self.ledger.day_summary("2026-10-18")
        self.assertEqual(summary["unpriced_requests"], 1)
        self.assertAlmostEqual(summary["cost_cny"], 0.5)

    def test_total_tokens_ignores_reasoning_and_uses_sum(self):
        self.ledger.record(make_event(
            api_request_id="a", input_uncached=10, cache_read=5, cache_write=2,
            output=7, reasoning=4, total=999))
        summary = self.ledger.day_summary("2026-10-18")
        self.assertEqual(summary["total_tokens"], 10 + 5 + 2 + 7)
        self.assertEqual(summary["reasoning"], 4)

    def test_empty_summary_shape(self):
        summary = self.ledger.day_summary("1999-01-01")
        self.assertEqual(summary["requests"], 0)
        self.assertEqual(summary["cost_cny"], 0.0)
        self.assertEqual(summary["by_model"], [])

    def test_aggregate_has_no_stray_total_key(self):
        # The provider-reported ``total`` column must not leak into the summary;
        # only the computed ``total_tokens`` is exposed (SPEC §6).
        self.ledger.record(make_event(api_request_id="a", total=999))
        summary = self.ledger.day_summary("2026-10-18")
        self.assertNotIn("total", summary)
        self.assertIn("total_tokens", summary)
        self.assertEqual(summary["total_tokens"], 100 + 10 + 20)
        for column in _TOKEN_SUMMARY_COLUMNS:
            self.assertIn(column, summary)
            self.assertIn(column, summary["by_model"][0])
        self.assertNotIn("total", summary["by_model"][0])
        self.assertNotIn("total", summary["by_tier"][0])
        self.assertNotIn("total", summary["by_source"][0])

    def test_flat_summary_keys_are_exactly_the_contract(self):
        self.ledger.record(make_event(api_request_id="a"))
        summary = self.ledger.day_summary("2026-10-18")
        allowed = {
            "period", "requests", "input_uncached", "cache_read", "cache_write",
            "output", "reasoning", "total_tokens", "cost_cny",
            "unpriced_requests", "by_model", "by_tier", "by_source",
            "generated_at",
        }
        self.assertEqual(set(summary), allowed)

    # -- finalize ----------------------------------------------------------
    def test_finalize_daily_is_idempotent(self):
        self.ledger.record(make_event(api_request_id="a"))
        # An explicit ``now`` keeps the period closed regardless of the wall
        # clock (a period that already ended is the frozen case).
        now = harness.utc_at(2026, 10, 19, 12, 0)
        first = self.ledger.finalize_daily("2026-10-18", now=now, tz=harness.TZ)
        self.assertEqual(first["requests"], 1)
        self.assertTrue(first["finalized"])
        self.assertFalse(first["open"])
        self.assertTrue(self.ledger.report_exists("day", "2026-10-18"))
        # Mutate the ledger after finalisation: the frozen payload must not change.
        self.ledger.record(make_event(api_request_id="b", cost_cny=10.0))
        second = self.ledger.finalize_daily("2026-10-18", now=now, tz=harness.TZ)
        self.assertEqual(second["requests"], 1)
        self.assertAlmostEqual(second["cost_cny"], first["cost_cny"])

    def test_finalize_monthly(self):
        self.ledger.record(make_event(api_request_id="a"))
        payload = self.ledger.finalize_monthly("2026-10", now=harness.utc_at(2026, 11, 5),
                                               tz=harness.TZ)
        self.assertEqual(payload["period"]["kind"], "month")
        self.assertEqual(payload["period"]["key"], "2026-10")
        self.assertTrue(payload["finalized"])
        self.assertTrue(self.ledger.report_exists("month", "2026-10"))

    def test_finalize_rejects_bad_period_type(self):
        with self.assertRaises(ValueError):
            self.ledger.finalize_period("week", "2026-W42")

    def test_finalize_period_stored_payload_roundtrip(self):
        self.ledger.record(make_event(api_request_id="a"))
        payload = self.ledger.finalize_period("day", "2026-10-18",
                                              now=harness.utc_at(2026, 10, 19, 12, 0),
                                              tz=harness.TZ)
        stored = self.ledger.stored_report("day", "2026-10-18")
        self.assertIsNotNone(stored)
        self.assertEqual(stored["requests"], payload["requests"])
        self.assertTrue(stored.get("finalized"))
        self.assertFalse(stored.get("open"))

    def test_report_exists_for_unknown_key(self):
        self.assertFalse(self.ledger.report_exists("day", "1999-01-01"))

    # -- running vs ended periods -----------------------------------------
    # Production bug: `hermes token-billing report --month 2026-10` on Oct 19
    # stored the running month as finalized=True and froze it at that snapshot;
    # later requests never appeared in the report.  A running period must stay
    # ``open`` and be refreshed, while an ended one stays frozen.
    def test_running_month_is_open_and_refreshes(self):
        now = harness.utc_at(2026, 10, 19, 12, 0)  # mid-month
        self.ledger.record(make_event(api_request_id="m1", day="2026-10-05",
                                      month="2026-10", cost_cny=0.001))
        first = self.ledger.finalize_monthly("2026-10", now=now, tz=harness.TZ)
        self.assertIs(first["finalized"], False)
        self.assertIs(first["open"], True)
        self.assertEqual(first["requests"], 1)
        self.assertAlmostEqual(first["cost_cny"], 0.001)

        # A later request must show up in the refreshed snapshot.
        self.ledger.record(make_event(api_request_id="m2", day="2026-10-19",
                                      month="2026-10", cost_cny=0.002))
        second = self.ledger.finalize_monthly("2026-10", now=now, tz=harness.TZ)
        self.assertIs(second["finalized"], False)
        self.assertIs(second["open"], True)
        self.assertEqual(second["requests"], 2)
        self.assertAlmostEqual(second["cost_cny"], 0.003)
        # The stored row was refreshed too, not just the return value.
        stored = self.ledger.stored_report("month", "2026-10")
        self.assertEqual(stored["requests"], 2)
        self.assertIs(stored["open"], True)

    def test_ended_month_is_frozen(self):
        self.ledger.record(make_event(api_request_id="m1", day="2026-10-05",
                                      month="2026-10", cost_cny=0.001))
        now = harness.utc_at(2026, 11, 5, 12, 0)  # following month
        first = self.ledger.finalize_monthly("2026-10", now=now, tz=harness.TZ)
        self.assertIs(first["finalized"], True)
        self.assertIs(first["open"], False)
        self.assertEqual(first["requests"], 1)
        # A late backfill must NOT rewrite the closed statement.
        self.ledger.record(make_event(api_request_id="late", day="2026-10-30",
                                      month="2026-10", cost_cny=99.0))
        second = self.ledger.finalize_monthly("2026-10", now=now, tz=harness.TZ)
        self.assertEqual(second["requests"], 1)
        self.assertAlmostEqual(second["cost_cny"], 0.001)
        self.assertIs(second["finalized"], True)

    def test_running_day_is_open_and_refreshes(self):
        now = harness.utc_at(2026, 10, 18, 12, 0)  # same day
        self.ledger.record(make_event(api_request_id="d1", cost_cny=0.001))
        first = self.ledger.finalize_daily("2026-10-18", now=now, tz=harness.TZ)
        self.assertIs(first["finalized"], False)
        self.assertIs(first["open"], True)
        self.assertEqual(first["requests"], 1)

        self.ledger.record(make_event(api_request_id="d2", cost_cny=0.002))
        second = self.ledger.finalize_daily("2026-10-18", now=now, tz=harness.TZ)
        self.assertEqual(second["requests"], 2)
        self.assertAlmostEqual(second["cost_cny"], 0.003)
        self.assertIs(second["open"], True)

    def test_ended_day_is_frozen(self):
        self.ledger.record(make_event(api_request_id="d1", cost_cny=0.001))
        now = harness.utc_at(2026, 10, 19, 12, 0)  # next day
        first = self.ledger.finalize_daily("2026-10-18", now=now, tz=harness.TZ)
        self.assertIs(first["finalized"], True)
        self.assertIs(first["open"], False)
        self.ledger.record(make_event(api_request_id="d2", cost_cny=99.0))
        second = self.ledger.finalize_daily("2026-10-18", now=now, tz=harness.TZ)
        self.assertEqual(second["requests"], 1)
        self.assertAlmostEqual(second["cost_cny"], 0.001)

    def test_ended_judged_in_configured_zone_not_utc(self):
        # 2026-10-19T00:30 Asia/Shanghai is still 2026-10-18T16:30 UTC.  The day
        # key 2026-10-18 has already ended in the billing zone even though it is
        # still "today" in UTC, so the snapshot must come back finalized.
        from zoneinfo import ZoneInfo

        berlin = ZoneInfo("Europe/Berlin")
        # 2026-10-19 00:30 Berlin == 2026-10-18 22:30 UTC: the UTC day is still
        # the 18th, while Berlin has already rolled over to the 19th.
        now = datetime(2026, 10, 19, 0, 30, tzinfo=berlin).astimezone(timezone.utc)
        self.assertEqual(now.astimezone(timezone.utc).strftime("%Y-%m-%d"),
                         "2026-10-18")
        self.ledger.record(make_event(api_request_id="z1", cost_cny=0.001))
        payload = self.ledger.finalize_daily("2026-10-18", now=now, tz=berlin)
        self.assertIs(payload["finalized"], True)
        self.assertIs(payload["open"], False)

        # The inverse: the same instant in the Shanghai zone is already the 19th
        # 06:30, so the 18th is likewise closed.
        payload_cst = self.ledger.finalize_daily("2026-10-18", now=now,
                                                 tz=harness.TZ)
        self.assertIs(payload_cst["finalized"], True)

    def test_ended_judged_in_zone_for_months(self):
        from zoneinfo import ZoneInfo

        berlin = ZoneInfo("Europe/Berlin")
        # 2026-11-01 00:30 Berlin == 2026-10-31 23:30 UTC: October is over in
        # Berlin but not in UTC.
        now = datetime(2026, 11, 1, 0, 30, tzinfo=berlin).astimezone(timezone.utc)
        self.assertEqual(now.astimezone(timezone.utc).strftime("%Y-%m"), "2026-10")
        self.ledger.record(make_event(api_request_id="z2", day="2026-10-05",
                                      month="2026-10", cost_cny=0.001))
        payload = self.ledger.finalize_monthly("2026-10", now=now, tz=berlin)
        self.assertIs(payload["finalized"], True)
        self.assertIs(payload["open"], False)

    def test_default_tz_is_asia_shanghai_when_not_given(self):
        # Omitting tz must behave like the plugin's default zone, not UTC.
        self.ledger.record(make_event(api_request_id="t1", cost_cny=0.001))
        # 2026-10-19 07:00 CST == 2026-10-18 23:00 UTC -> the 18th has ended in
        # CST but the UTC day is still the 18th.
        now = harness.utc_at(2026, 10, 19, 7, 0)
        self.assertEqual(now.astimezone(timezone.utc).strftime("%Y-%m-%d"),
                         "2026-10-18")
        payload = self.ledger.finalize_daily("2026-10-18", now=now)
        self.assertIs(payload["finalized"], True)

    def test_stale_final_row_for_running_period_self_heals(self):
        # An older build (or a backwards clock change) may have stored a running
        # period as finalized=True.  That claim must not be trusted: the next
        # finalize refreshes it to open and picks up the new numbers.
        now = harness.utc_at(2026, 10, 19, 12, 0)
        self.ledger.record(make_event(api_request_id="s1", day="2026-10-05",
                                      month="2026-10", cost_cny=0.001))
        stale = {
            "period": {"kind": "month", "key": "2026-10", "start": None,
                       "end": None},
            "requests": 1,
            "cost_cny": 0.001,
            "finalized": True,
            "generated_at": "2026-10-19T00:00:00+00:00",
        }
        self.ledger.connection.execute(
            "INSERT OR REPLACE INTO reports (period_type, period_key, generated_at,"
            " total_cost_cny, payload_json) VALUES (?,?,?,?,?)",
            ("month", "2026-10", stale["generated_at"], 0.001,
             json.dumps(stale, ensure_ascii=False)),
        )
        self.ledger.connection.commit()

        self.ledger.record(make_event(api_request_id="s2", day="2026-10-19",
                                      month="2026-10", cost_cny=0.002))
        payload = self.ledger.finalize_monthly("2026-10", now=now, tz=harness.TZ)
        self.assertIs(payload["finalized"], False)
        self.assertIs(payload["open"], True)
        self.assertEqual(payload["requests"], 2)
        self.assertAlmostEqual(payload["cost_cny"], 0.003)

    def test_stale_final_row_for_running_day_self_heals(self):
        now = harness.utc_at(2026, 10, 18, 12, 0)
        self.ledger.record(make_event(api_request_id="s1", cost_cny=0.001))
        stale = {"period": {"kind": "day", "key": "2026-10-18"},
                 "requests": 1, "cost_cny": 0.001, "finalized": True}
        self.ledger.connection.execute(
            "INSERT OR REPLACE INTO reports (period_type, period_key, generated_at,"
            " total_cost_cny, payload_json) VALUES (?,?,?,?,?)",
            ("day", "2026-10-18", "2026-10-18T00:00:00+00:00", 0.001,
             json.dumps(stale, ensure_ascii=False)),
        )
        self.ledger.connection.commit()
        payload = self.ledger.finalize_daily("2026-10-18", now=now, tz=harness.TZ)
        self.assertIs(payload["finalized"], False)
        self.assertIs(payload["open"], True)

    def test_open_report_row_is_replaced_not_duplicated(self):
        now = harness.utc_at(2026, 10, 19, 12, 0)
        self.ledger.record(make_event(api_request_id="o1", month="2026-10",
                                      day="2026-10-05", cost_cny=0.001))
        self.ledger.finalize_monthly("2026-10", now=now, tz=harness.TZ)
        self.ledger.record(make_event(api_request_id="o2", month="2026-10",
                                      day="2026-10-19", cost_cny=0.002))
        self.ledger.finalize_monthly("2026-10", now=now, tz=harness.TZ)
        reports = [r for r in self.ledger.list_reports(period_type="month")
                   if r["period_key"] == "2026-10"]
        self.assertEqual(len(reports), 1)
        self.assertAlmostEqual(reports[0]["total_cost_cny"], 0.003)

    def test_open_day_row_is_still_pending_after_the_day_ends(self):
        # An ``open`` snapshot (written by /billing report day while the day was
        # still running) is NOT a closed statement: once the day ends it must be
        # reported as pending so the rollup can close it.  Otherwise a midday
        # snapshot silently freezes the day at its midday numbers.
        self.ledger.record(make_event(api_request_id="p1", cost_cny=0.001))
        noon = harness.utc_at(2026, 10, 18, 12, 0)
        snapshot = self.ledger.finalize_daily("2026-10-18", now=noon, tz=harness.TZ)
        self.assertIs(snapshot["open"], True)
        next_day = harness.utc_at(2026, 10, 19, 0, 30)
        self.ledger.record(make_event(api_request_id="p2", cost_cny=0.002))
        self.assertEqual(self.ledger.pending_days(next_day, harness.TZ),
                         ["2026-10-18"])

    def test_open_snapshot_is_not_closed(self):
        # ``is_closed`` is the primitive the scheduler uses to decide whether the
        # daily rollup may be skipped; an open snapshot must not count.
        now = harness.utc_at(2026, 10, 18, 12, 0)
        self.ledger.record(make_event(api_request_id="c1", cost_cny=0.001))
        self.assertFalse(self.ledger.is_closed("day", "2026-10-18"))
        self.ledger.finalize_daily("2026-10-18", now=now, tz=harness.TZ)
        self.assertFalse(self.ledger.is_closed("day", "2026-10-18"))
        # ...but an ended period that got finalized is closed.
        self.ledger.finalize_daily("2026-10-18",
                                   now=harness.utc_at(2026, 10, 19, 12, 0),
                                   tz=harness.TZ)
        self.assertTrue(self.ledger.is_closed("day", "2026-10-18"))
        self.assertFalse(self.ledger.is_closed("day", "1999-01-01"))

    def test_corrupt_stored_payload_does_not_count_as_closed(self):
        # A corrupt payload must never silently freeze a period: it is treated as
        # not closed so the next rollup rewrites it.
        self.ledger.record(make_event(api_request_id="x1", cost_cny=0.001))
        now = harness.utc_at(2026, 10, 19, 12, 0)
        self.ledger.connection.execute(
            "INSERT OR REPLACE INTO reports (period_type, period_key, generated_at,"
            " total_cost_cny, payload_json) VALUES (?,?,?,?,?)",
            ("day", "2026-10-18", now.isoformat(), 0.001, "{not valid json"),
        )
        self.ledger.connection.commit()
        self.assertEqual(self.ledger.pending_days(now, harness.TZ), ["2026-10-18"])
        payload = self.ledger.finalize_daily("2026-10-18", now=now, tz=harness.TZ)
        self.assertIs(payload["finalized"], True)
        self.assertEqual(payload["requests"], 1)

    def test_finalized_false_payload_does_not_suppress_pending(self):
        # An open row written by hand (finalized=False) must behave the same way.
        self.ledger.record(make_event(api_request_id="y1", cost_cny=0.001))
        now = harness.utc_at(2026, 10, 18, 12, 0)
        open_payload = {"period": {"kind": "day", "key": "2026-10-18"},
                        "requests": 1, "cost_cny": 0.001,
                        "finalized": False, "open": True}
        self.ledger.connection.execute(
            "INSERT OR REPLACE INTO reports (period_type, period_key, generated_at,"
            " total_cost_cny, payload_json) VALUES (?,?,?,?,?)",
            ("day", "2026-10-18", now.isoformat(), 0.001,
             json.dumps(open_payload, ensure_ascii=False)),
        )
        self.ledger.connection.commit()
        next_day = harness.utc_at(2026, 10, 19, 0, 30)
        self.assertEqual(self.ledger.pending_days(next_day, harness.TZ),
                         ["2026-10-18"])

    def test_open_month_row_is_still_pending_after_the_month_ends(self):
        self.ledger.record(make_event(api_request_id="p1", day="2026-10-05",
                                      month="2026-10", cost_cny=0.001))
        mid_month = harness.utc_at(2026, 10, 19, 12, 0)
        snapshot = self.ledger.finalize_monthly("2026-10", now=mid_month,
                                                tz=harness.TZ)
        self.assertIs(snapshot["open"], True)
        next_month = harness.utc_at(2026, 11, 1, 0, 30)
        self.assertEqual(self.ledger.pending_months(next_month, harness.TZ),
                         ["2026-10"])

    # -- pending -----------------------------------------------------------
    def test_pending_days_only_returns_days_with_data(self):
        self.ledger.record(make_event(api_request_id="a", day="2026-10-15"))
        self.ledger.record(make_event(api_request_id="b", day="2026-10-16"))
        now = harness.utc_at(2026, 10, 18, 12, 0)
        pending = self.ledger.pending_days(now, harness.TZ)
        self.assertEqual(pending, ["2026-10-15", "2026-10-16"])

    def test_pending_days_excludes_finalized(self):
        self.ledger.record(make_event(api_request_id="a", day="2026-10-15"))
        self.ledger.record(make_event(api_request_id="b", day="2026-10-16"))
        self.ledger.finalize_daily("2026-10-15",
                                   now=harness.utc_at(2026, 10, 18, 12, 0),
                                   tz=harness.TZ)
        now = harness.utc_at(2026, 10, 18, 12, 0)
        self.assertEqual(self.ledger.pending_days(now, harness.TZ), ["2026-10-16"])

    def test_pending_days_excludes_today(self):
        self.ledger.record(make_event(api_request_id="a", day="2026-10-18"))
        now = harness.utc_at(2026, 10, 18, 12, 0)
        self.assertEqual(self.ledger.pending_days(now, harness.TZ), [])

    def test_pending_days_empty_without_data(self):
        now = harness.utc_at(2026, 10, 18, 12, 0)
        self.assertEqual(self.ledger.pending_days(now, harness.TZ), [])

    def test_pending_days_keep_days_limit(self):
        self.ledger.record(make_event(api_request_id="a", day="2026-01-01"))
        self.ledger.record(make_event(api_request_id="b", day="2026-10-16"))
        now = harness.utc_at(2026, 10, 18, 12, 0)
        pending = self.ledger.pending_days(now, harness.TZ, keep_days=5)
        self.assertNotIn("2026-01-01", pending)
        self.assertIn("2026-10-16", pending)

    def test_pending_months_only_with_data(self):
        self.ledger.record(make_event(api_request_id="a", day="2026-08-15",
                                      month="2026-08"))
        self.ledger.record(make_event(api_request_id="b", day="2026-10-01",
                                      month="2026-10"))
        now = harness.utc_at(2026, 10, 18, 12, 0)
        self.assertEqual(self.ledger.pending_months(now, harness.TZ), ["2026-08"])

    def test_pending_months_excludes_finalized(self):
        self.ledger.record(make_event(api_request_id="a", day="2026-08-15",
                                      month="2026-08"))
        self.ledger.finalize_monthly("2026-08")
        now = harness.utc_at(2026, 10, 18, 12, 0)
        self.assertEqual(self.ledger.pending_months(now, harness.TZ), [])

    # -- maintenance / export ---------------------------------------------
    def test_prune(self):
        self.ledger.record(make_event(api_request_id="old", day="2026-01-01"))
        self.ledger.record(make_event(api_request_id="new", day="2026-10-18"))
        removed = self.ledger.prune("2026-06-01")
        self.assertEqual(removed, 1)
        self.assertEqual(self.ledger.count(), 1)

    def test_export_json(self):
        self.ledger.record(make_event(api_request_id="a"))
        text = self.ledger.export_json(self.ledger.all_summary())
        payload = json.loads(text)
        self.assertIn("summary", payload)
        self.assertEqual(len(payload["events"]), 1)
        self.assertEqual(payload["events"][0]["api_request_id"], "a")

    def test_export_csv(self):
        self.ledger.record(make_event(api_request_id="a"))
        text = self.ledger.export_csv(self.ledger.all_summary())
        lines = text.strip().splitlines()
        self.assertIn("api_request_id", lines[0])
        self.assertEqual(len(lines), 2)

    def test_export_empty_still_valid(self):
        payload = json.loads(self.ledger.export_json(self.ledger.day_summary("1999-01-01")))
        self.assertEqual(payload["events"], [])
        csv_text = self.ledger.export_csv(self.ledger.day_summary("1999-01-01"))
        self.assertEqual(len(csv_text.strip().splitlines()), 1)

    # -- lifecycle ---------------------------------------------------------
    def test_close_is_idempotent_and_reopen_keeps_data(self):
        self.ledger.record(make_event(api_request_id="a"))
        self.ledger.close()
        self.ledger.close()
        reopened = self.mod.Ledger(str(self.db))
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.count(), 1)

    def test_usage_event_roundtrip(self):
        event = make_event()
        data = event.to_dict()
        clone = self.mod.UsageEvent.from_dict(data)
        self.assertEqual(clone.api_request_id, event.api_request_id)
        self.assertEqual(clone.summed_total(), event.summed_total())

    def test_list_reports(self):
        self.ledger.record(make_event(api_request_id="a"))
        self.ledger.finalize_daily("2026-10-18",
                                   now=harness.utc_at(2026, 10, 19, 12, 0),
                                   tz=harness.TZ)
        reports = self.ledger.list_reports()
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["period_key"], "2026-10-18")


if __name__ == "__main__":
    unittest.main(verbosity=2)
