"""End-to-end plugin tests through a FakeCtx (SPEC §10/§13)."""

import json
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402

MODEL = "deepseek-v4.1-flash"
SESSION = "sess-e2e"
TURN = "turn-e2e"


def fixed_clock(local_dt):
    """Clock callable returning an aware UTC datetime for a local wall clock."""

    utc_dt = local_dt.astimezone(timezone.utc)

    def clock():
        return utc_dt

    return clock


class RegistrationTests(harness.PluginTestCase):
    def test_register_exposes_hooks_commands_cli_and_tool(self):
        plugin, ctx = self.make_registered_plugin()
        names = ctx.hook_names()
        for hook in ("pre_llm_call", "post_api_request", "post_auxiliary_call",
                     "transform_llm_output", "on_session_end"):
            self.assertIn(hook, names, f"missing hook {hook}")
        self.assertIn("billing", ctx.commands)
        self.assertIn("token-billing", ctx.cli_commands)
        self.assertIn("billing_report", ctx.tools)
        self.assertEqual(ctx.tools["billing_report"]["toolset"], "token_billing")
        self.assertIsNotNone(ctx.tools["billing_report"]["schema"])
        self.assertEqual(ctx.errors, [])

    def test_register_hooks_stay_within_plugin_contract(self):
        plugin, ctx = self.make_registered_plugin()
        # The plugin must not register unexpected hooks (fail-open only).
        self.assertLessEqual(len(ctx.hooks), 6)
        for callbacks in ctx.hooks.values():
            self.assertEqual(len(callbacks), 1)

    def test_tool_schema_is_valid_json_schema(self):
        plugin, ctx = self.make_registered_plugin()
        schema = ctx.tools["billing_report"]["schema"]
        self.assertIsInstance(schema, dict)
        params = schema.get("parameters") or schema.get("input_schema") or schema
        self.assertEqual(params.get("type"), "object")
        self.assertIn("properties", params)
        period = params["properties"].get("period", {})
        for value in ("session", "today", "yesterday", "week", "month",
                      "last_month", "all"):
            self.assertIn(value, period.get("enum", []))

    def test_register_twice_does_not_raise(self):
        plugin, ctx = self.make_registered_plugin()
        plugin.register(ctx)  # idempotent-ish: must not raise

    def test_register_with_broken_ctx_still_returns(self):
        pkg = harness.load_plugin()

        class BrokenCtx:
            def get_config(self, path, default=None):
                raise RuntimeError("boom")

            def register_hook(self, *args, **kwargs):
                raise RuntimeError("boom")

            def register_command(self, *args, **kwargs):
                raise RuntimeError("boom")

            def register_cli_command(self, *args, **kwargs):
                raise RuntimeError("boom")

            def register_tool(self, *args, **kwargs):
                raise RuntimeError("boom")

        old_env = os.environ.get(harness.ENV_DATA_DIR)
        os.environ[harness.ENV_DATA_DIR] = str(self.tmpdir)
        try:
            pkg.register(BrokenCtx())  # must not raise
            singleton = pkg.get_plugin()
            if singleton is not None:
                self._plugins.append(singleton)
                ledger = getattr(singleton, "_ledger", None)
                if ledger is not None:
                    self._ledgers.append(ledger)
        finally:
            if old_env is None:
                os.environ.pop(harness.ENV_DATA_DIR, None)
            else:
                os.environ[harness.ENV_DATA_DIR] = old_env


class TurnFlowTests(harness.PluginTestCase):
    """One user turn = 3 provider requests (tool loop) + 1 auxiliary call."""

    def _run_turn(self, overrides=None, clock=None):
        plugin, ctx = self.make_registered_plugin(overrides, clock=clock)
        ctx.invoke_hook("pre_llm_call", **harness.pre_llm_payload(
            session_id=SESSION, turn_id=TURN, model=MODEL))
        # 1st request: cache-hit heavy first call.
        ctx.invoke_hook("post_api_request", **harness.post_api_payload(
            session_id=SESSION, turn_id=TURN, api_request_id="req-1",
            model=MODEL, usage=harness.deepseek_usage(hit=1000, miss=234,
                                                      completion=200),
            started_at="2026-10-18T15:00:00+00:00",  # 23:00 CST, off-peak
        ))
        # 2nd request: tool-call round.
        ctx.invoke_hook("post_api_request", **harness.post_api_payload(
            session_id=SESSION, turn_id=TURN, api_request_id="req-2",
            model=MODEL, usage=harness.deepseek_usage(hit=0, miss=800,
                                                      completion=120),
            started_at="2026-10-18T15:00:05+00:00",
        ))
        # 3rd request: final answer.
        ctx.invoke_hook("post_api_request", **harness.post_api_payload(
            session_id=SESSION, turn_id=TURN, api_request_id="req-3",
            model=MODEL, usage=harness.deepseek_usage(hit=500, miss=300,
                                                      completion=567),
            started_at="2026-10-18T15:00:10+00:00",
        ))
        # Auxiliary (title generation) — ledger only, never in the footer.
        ctx.invoke_hook("post_auxiliary_call", **harness.aux_payload(
            session_id=SESSION, api_request_id="aux-1", model=MODEL,
            usage=harness.deepseek_usage(hit=0, miss=120, completion=12),
            started_at="2026-10-18T15:00:12+00:00",
        ))
        return plugin, ctx

    def test_transform_contains_turn_totals_and_cost(self):
        plugin, ctx = self._run_turn()
        results = ctx.invoke_hook_values(
            "transform_llm_output",
            **harness.transform_payload(response_text="今天天气不错。", session_id=SESSION),
        )
        self.assertEqual(len(results), 1)
        text = results[0]
        self.assertIsInstance(text, str)
        self.assertIn("今天天气不错。", text)
        # Turn totals: input 234+800+300=1334, cache 1000+0+500=1500,
        # output 200+120+567=887 -> 3721 tokens.
        self.assertIn("1,334", text)
        self.assertIn("1,500", text)
        self.assertIn("887", text)
        self.assertIn("3,721", text)
        # Cost (off-peak): (1334*1 + 1500*0.1 + 887*4)/1e6 = 5032/1e6 = ¥0.005032
        self.assertIn("¥0.005032", text)
        self.assertIn("错峰", text)
        self.assertIn("DeepSeek-V4.1-flash", text)
        self.assertIn("———", text)

    def test_footer_excludes_auxiliary_usage(self):
        plugin, ctx = self._run_turn()
        text = ctx.invoke_hook_values(
            "transform_llm_output", **harness.transform_payload(session_id=SESSION)
        )[0]
        # Aux would add 120 input / 12 output; must not appear in the turn total.
        self.assertIn("3,721", text)
        self.assertNotIn("3,853", text)

    def test_ledger_contains_all_four_requests(self):
        plugin, ctx = self._run_turn()
        ledger = plugin.test_ledger
        self.assertEqual(ledger.count(), 4)
        summary = ledger.session_summary(SESSION)
        self.assertEqual(summary["requests"], 4)
        sources = {item["source"]: item["requests"] for item in summary["by_source"]}
        self.assertEqual(sources.get("main"), 3)
        self.assertEqual(sources.get("auxiliary"), 1)

    def test_transform_twice_does_not_duplicate_footer(self):
        plugin, ctx = self._run_turn()
        once = ctx.invoke_hook_values(
            "transform_llm_output", **harness.transform_payload(session_id=SESSION)
        )[0]
        twice = ctx.invoke_hook_values(
            "transform_llm_output", **harness.transform_payload(response_text=once,
                                                               session_id=SESSION)
        )[0]
        self.assertEqual(once, twice)
        self.assertEqual(twice.count("———"), 1)
        self.assertEqual(twice.count("📊"), 1)
        # Calling transform must not re-accumulate the turn.
        self.assertEqual(plugin.tracker.current(SESSION).requests, 3)

    def test_transform_with_no_turn_returns_none(self):
        plugin, ctx = self._run_turn()
        results = ctx.invoke_hook_values(
            "transform_llm_output", **harness.transform_payload(session_id="other-session")
        )
        self.assertEqual(results, [])

    def test_footer_disabled_returns_none(self):
        plugin, ctx = self._run_turn({"footer": {"enabled": False}})
        results = ctx.invoke_hook_values(
            "transform_llm_output", **harness.transform_payload(session_id=SESSION)
        )
        self.assertEqual(results, [])

    def test_plugin_disabled_records_nothing(self):
        plugin, ctx = self._run_turn({"enabled": False})
        self.assertEqual(plugin.test_ledger.count(), 0)
        self.assertEqual(
            ctx.invoke_hook_values("transform_llm_output",
                                   **harness.transform_payload(session_id=SESSION)),
            [],
        )

    def test_session_end_clears_turn(self):
        plugin, ctx = self._run_turn()
        ctx.invoke_hook("on_session_end", session_id=SESSION)
        self.assertIsNone(plugin.tracker.current(SESSION))
        self.assertEqual(
            ctx.invoke_hook_values("transform_llm_output",
                                   **harness.transform_payload(session_id=SESSION)),
            [],
        )

    def test_new_turn_resets_footer_totals(self):
        plugin, ctx = self._run_turn()
        ctx.invoke_hook("pre_llm_call", **harness.pre_llm_payload(
            session_id=SESSION, turn_id="turn-2", model=MODEL))
        ctx.invoke_hook("post_api_request", **harness.post_api_payload(
            session_id=SESSION, turn_id="turn-2", api_request_id="req-4",
            model=MODEL, usage=harness.deepseek_usage(hit=0, miss=100,
                                                      completion=10),
            started_at="2026-10-18T15:05:00+00:00",
        ))
        text = ctx.invoke_hook_values(
            "transform_llm_output",
            **harness.transform_payload(response_text="second", session_id=SESSION),
        )[0]
        self.assertIn("100", text)
        self.assertIn("110", text)  # 100 + 10, not the old turn's 3721
        self.assertNotIn("3,721", text)

    def test_footer_includes_session_total(self):
        plugin, ctx = self._run_turn()
        text = ctx.invoke_hook_values(
            "transform_llm_output", **harness.transform_payload(session_id=SESSION)
        )[0]
        # session_summary_in_footer=True -> 4th line with 4 requests.
        self.assertIn("会话累计", text)
        self.assertIn("4", text)

    def test_session_summary_disabled_omits_line(self):
        plugin, ctx = self._run_turn(
            {"tracking": {"session_summary_in_footer": False}})
        text = ctx.invoke_hook_values(
            "transform_llm_output", **harness.transform_payload(session_id=SESSION)
        )[0]
        self.assertNotIn("会话累计", text)


class AuxiliaryCallTests(harness.PluginTestCase):
    def test_hermes_canonical_usage_payload_is_booked_correctly(self):
        # Hermes' own post_api_request payload is a CanonicalUsage asdict with
        # cache buckets beside input_tokens and a redundant prompt_tokens total.
        # The booked row must split the buckets, not treat prompt as uncached.
        plugin, ctx = self.make_registered_plugin(
            clock=fixed_clock(harness.at(2026, 10, 18, 23, 0)))
        usage = {
            "input_tokens": 200,
            "output_tokens": 50,
            "cache_read_tokens": 4000,
            "cache_write_tokens": 0,
            "prompt_tokens": 4200,
            "total_tokens": 4250,
        }
        ctx.invoke_hook("post_api_request", **harness.post_api_payload(
            session_id="canon", turn_id="t", api_request_id="canon-1",
            usage=usage, started_at="2026-10-18T15:00:00+00:00"))
        events = json.loads(plugin.test_ledger.export_json(
            plugin.test_ledger.all_summary()))["events"]
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["input_uncached"], 200)
        self.assertEqual(event["cache_read"], 4000)
        self.assertEqual(event["cache_write"], 0)
        self.assertEqual(event["output"], 50)
        # Off-peak: (200*1 + 4000*0.1 + 50*4)/1e6 = 800/1e6
        self.assertAlmostEqual(event["cost_cny"], 0.0008, places=12)
        bucket = plugin.tracker.current("canon")
        self.assertEqual(bucket.usage.input_uncached, 200)

    def test_canonical_cache_write_booked_at_input_price(self):
        plugin, ctx = self.make_registered_plugin(
            clock=fixed_clock(harness.at(2026, 10, 18, 23, 0)))
        ctx.invoke_hook("post_api_request", **harness.post_api_payload(
            session_id="canon", turn_id="t", api_request_id="canon-w",
            usage={
                "input_tokens": 100,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 500,
                "prompt_tokens": 600,
            },
            started_at="2026-10-18T15:00:00+00:00"))
        event = json.loads(plugin.test_ledger.export_json(
            plugin.test_ledger.all_summary()))["events"][0]
        self.assertEqual(event["cache_write"], 500)
        self.assertEqual(event["input_uncached"], 100)
        # cache_write has no explicit price in the default book -> input rate ¥1.
        self.assertAlmostEqual(event["cost_cny"], (100 + 500) / 1e6, places=12)

    def test_auxiliary_records_only_ledger(self):
        plugin, ctx = self.make_registered_plugin()
        ctx.invoke_hook("post_auxiliary_call", **harness.aux_payload(
            usage=harness.deepseek_usage(hit=0, miss=100, completion=10),
        ))
        self.assertEqual(plugin.test_ledger.count(), 1)
        events = json.loads(plugin.test_ledger.export_json(
            plugin.test_ledger.all_summary()))["events"]
        self.assertEqual(events[0]["source"], "auxiliary")
        self.assertEqual(events[0]["aux_task"], "title_generation")

    def test_auxiliary_skipped_when_disabled(self):
        plugin, ctx = self.make_registered_plugin(
            {"tracking": {"include_auxiliary": False}})
        ctx.invoke_hook("post_auxiliary_call", **harness.aux_payload(
            usage=harness.deepseek_usage(hit=0, miss=100, completion=10)))
        self.assertEqual(plugin.test_ledger.count(), 0)

    def test_auxiliary_skipped_on_error(self):
        plugin, ctx = self.make_registered_plugin()
        ctx.invoke_hook("post_auxiliary_call", **harness.aux_payload(
            usage=harness.deepseek_usage(hit=1, miss=1, completion=1),
            error="boom"))
        self.assertEqual(plugin.test_ledger.count(), 0)

    def test_auxiliary_skipped_when_streaming(self):
        plugin, ctx = self.make_registered_plugin()
        ctx.invoke_hook("post_auxiliary_call", **harness.aux_payload(
            usage=harness.deepseek_usage(hit=1, miss=1, completion=1),
            streaming=True))
        self.assertEqual(plugin.test_ledger.count(), 0)

    def test_auxiliary_skipped_when_usage_empty(self):
        plugin, ctx = self.make_registered_plugin()
        ctx.invoke_hook("post_auxiliary_call", **harness.aux_payload(usage=None))
        plugin.test_ledger  # touch
        self.assertEqual(plugin.ledger.count(), 0)


class DedupeTests(harness.PluginTestCase):
    def test_duplicate_api_request_id_counted_once(self):
        plugin, ctx = self.make_registered_plugin()
        ctx.invoke_hook("pre_llm_call", **harness.pre_llm_payload(
            session_id="s", turn_id="t"))
        for _ in range(3):
            ctx.invoke_hook("post_api_request", **harness.post_api_payload(
                session_id="s", turn_id="t", api_request_id="dup-1",
                usage=harness.deepseek_usage(hit=0, miss=100, completion=10),
                started_at="2026-10-18T15:00:00+00:00"))
        self.assertEqual(plugin.test_ledger.count(), 1)
        bucket = plugin.tracker.current("s")
        self.assertEqual(bucket.requests, 1)
        self.assertEqual(bucket.usage.input_uncached, 100)


class SessionReportTests(harness.PluginTestCase):
    def test_session_report_contains_current_turn(self):
        plugin, ctx = self.make_registered_plugin()
        ctx.invoke_hook("pre_llm_call", **harness.pre_llm_payload(
            session_id="s", turn_id="t"))
        ctx.invoke_hook("post_api_request", **harness.post_api_payload(
            session_id="s", turn_id="t", api_request_id="r1",
            usage=harness.deepseek_usage(hit=0, miss=10, completion=1),
            started_at="2026-10-18T15:00:00+00:00"))
        report = plugin.session_report("s")
        self.assertEqual(report["requests"], 1)
        self.assertIn("current_turn", report)
        self.assertEqual(report["current_turn"]["requests"], 1)

    def test_period_report_kinds(self):
        plugin, ctx = self.make_registered_plugin(
            clock=fixed_clock(harness.at(2026, 10, 18, 12, 0)))
        ctx.invoke_hook("post_api_request", **harness.post_api_payload(
            session_id="s", api_request_id="r1",
            usage=harness.deepseek_usage(hit=0, miss=10, completion=1),
            started_at="2026-10-18T03:00:00+00:00"))
        for period in ("today", "yesterday", "week", "month", "last_month", "all",
                       "2026-10-18", "2026-10"):
            report = plugin.period_report(period)
            self.assertIsInstance(report, dict)
            self.assertIn("requests", report)
        self.assertEqual(plugin.period_report("today")["requests"], 1)
        self.assertEqual(plugin.period_report("all")["requests"], 1)

    def test_status_shape(self):
        plugin, ctx = self.make_registered_plugin()
        info = plugin.status()
        for key in ("enabled", "footer_enabled", "currency", "timezone",
                    "off_peak_window", "data_dir", "db_path", "ledger_rows"):
            self.assertIn(key, info)
        self.assertEqual(info["currency"], "CNY")
        self.assertEqual(info["timezone"], "Asia/Shanghai")


class FinalizeReportTests(harness.PluginTestCase):
    def test_finalize_day_defaults_to_yesterday(self):
        plugin, ctx = self.make_registered_plugin(
            clock=fixed_clock(harness.at(2026, 10, 18, 12, 0)))
        ctx.invoke_hook("post_api_request", **harness.post_api_payload(
            session_id="s", api_request_id="r1",
            usage=harness.deepseek_usage(hit=0, miss=10, completion=1),
            started_at="2026-10-17T03:00:00+00:00"))  # yesterday 11:00 CST
        payload = plugin.finalize_report("day")
        self.assertEqual(payload["period"]["key"], "2026-10-17")
        self.assertEqual(payload["requests"], 1)
        self.assertTrue(payload.get("report_path"))
        self.assertTrue(os.path.exists(payload["report_path"]))

    def test_finalize_month_defaults_to_previous_month(self):
        plugin, ctx = self.make_registered_plugin(
            clock=fixed_clock(harness.at(2026, 10, 18, 12, 0)))
        payload = plugin.finalize_report("month")
        self.assertEqual(payload["period"]["key"], "2026-09")

    def test_finalize_explicit_key(self):
        plugin, ctx = self.make_registered_plugin(
            clock=fixed_clock(harness.at(2026, 10, 18, 12, 0)))
        ctx.invoke_hook("post_api_request", **harness.post_api_payload(
            session_id="s", api_request_id="r1",
            usage=harness.deepseek_usage(hit=0, miss=10, completion=1),
            started_at="2026-10-10T03:00:00+00:00"))
        payload = plugin.finalize_report("day", "2026-10-10")
        self.assertEqual(payload["period"]["key"], "2026-10-10")
        self.assertEqual(payload["requests"], 1)
        # An ended day is a closed statement.
        self.assertIs(payload["finalized"], True)
        self.assertIs(payload["open"], False)

    def test_finalize_running_month_is_open_and_refreshes(self):
        # Production bug: `hermes token-billing report --month 2026-10` on Oct 19
        # froze the running month at that snapshot; later requests never appeared.
        plugin, ctx = self.make_registered_plugin(
            clock=fixed_clock(harness.at(2026, 10, 19, 12, 0)))
        ctx.invoke_hook("post_api_request", **harness.post_api_payload(
            session_id="s", turn_id="t", api_request_id="m1",
            usage=harness.deepseek_usage(hit=0, miss=100, completion=10),
            started_at="2026-10-05T03:00:00+00:00"))
        first = plugin.finalize_report("month", "2026-10")
        self.assertEqual(first["period"]["key"], "2026-10")
        self.assertIs(first["finalized"], False)
        self.assertIs(first["open"], True)
        self.assertEqual(first["requests"], 1)
        self.assertTrue(first["report_path"])
        self.assertTrue(os.path.exists(first["report_path"]))

        # Another request later in the month must show up on the next report.
        ctx.invoke_hook("post_api_request", **harness.post_api_payload(
            session_id="s", turn_id="t", api_request_id="m2",
            usage=harness.deepseek_usage(hit=0, miss=200, completion=20),
            started_at="2026-10-19T03:00:00+00:00"))
        second = plugin.finalize_report("month", "2026-10")
        self.assertIs(second["open"], True)
        self.assertEqual(second["requests"], 2)
        self.assertGreater(second["cost_cny"], first["cost_cny"])

    def test_finalize_running_day_is_open_then_closed(self):
        plugin, ctx = self.make_registered_plugin(
            clock=fixed_clock(harness.at(2026, 10, 18, 12, 0)))
        ctx.invoke_hook("post_api_request", **harness.post_api_payload(
            session_id="s", api_request_id="d1",
            usage=harness.deepseek_usage(hit=0, miss=100, completion=10),
            started_at="2026-10-18T03:00:00+00:00"))
        today = plugin.finalize_report("day", "2026-10-18")
        self.assertIs(today["open"], True)
        self.assertIs(today["finalized"], False)
        # Yesterday (default) is closed.
        yesterday = plugin.finalize_report("day")
        self.assertIs(yesterday["finalized"], True)
        self.assertIs(yesterday["open"], False)

    def test_report_header_uses_configured_timezone(self):
        plugin, ctx = self.make_registered_plugin(
            clock=fixed_clock(harness.at(2026, 10, 18, 12, 0)),
            config_overrides={"pricing": {"timezone": "Europe/Berlin"}})
        payload = plugin.finalize_report("day", "2026-10-17")
        path = payload["report_path"]
        self.assertTrue(path)
        content = self.read_text(path)
        self.assertIn("Europe/Berlin", content)
        self.assertNotIn("Asia/Shanghai", content)


if __name__ == "__main__":
    unittest.main(verbosity=2)
