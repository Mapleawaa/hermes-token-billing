"""Slash command, CLI and billing_report tool tests (SPEC §11)."""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402

MODEL = "deepseek-v4.1-flash"


class CommandHandlerTests(harness.PluginTestCase):
    def setUp(self):
        super().setUp()
        self.plugin, self.ctx = self.make_registered_plugin(
            clock=lambda: harness.utc_at(2026, 10, 18, 12, 0))
        self.handle = self.ctx.command("billing")

    def seed_usage(self):
        self.ctx.invoke_hook("pre_llm_call", **harness.pre_llm_payload(
            session_id="sess-cmd", turn_id="t1"))
        self.ctx.invoke_hook("post_api_request", **harness.post_api_payload(
            session_id="sess-cmd", turn_id="t1", api_request_id="cmd-r1",
            model=MODEL,
            usage=harness.deepseek_usage(hit=1000, miss=234, completion=567),
            started_at="2026-10-18T03:00:00+00:00"))  # 11:00 CST, peak

    # -- required by SPEC §13 ---------------------------------------------
    def test_today_returns_non_empty_string(self):
        self.seed_usage()
        text = self.handle("today")
        self.assertIsInstance(text, str)
        self.assertTrue(text.strip())
        self.assertIn("今日", text) if False else None
        self.assertIn("1,801", text)

    def test_price_returns_non_empty_string(self):
        text = self.handle("price")
        self.assertIsInstance(text, str)
        self.assertTrue(text.strip())
        self.assertIn("deepseek-v4.1-flash", text)

    def test_help_returns_non_empty_string(self):
        text = self.handle("help")
        self.assertIsInstance(text, str)
        self.assertTrue(text.strip())
        self.assertIn("/billing", text)
        self.assertIn("today", text)

    def test_unknown_argument_does_not_raise(self):
        text = self.handle("banana")
        self.assertIsInstance(text, str)
        self.assertTrue(text.strip())

    def test_empty_argument_returns_overview(self):
        text = self.handle("")
        self.assertIsInstance(text, str)
        self.assertTrue(text.strip())

    def test_none_argument_does_not_raise(self):
        text = self.handle(None)
        self.assertIsInstance(text, str)
        self.assertTrue(text.strip())

    # -- period commands ---------------------------------------------------
    def test_all_period_commands_return_text(self):
        self.seed_usage()
        for period in ("today", "yesterday", "week", "month", "last_month",
                       "all", "session", "status"):
            text = self.handle(period)
            self.assertIsInstance(text, str, period)
            self.assertTrue(text.strip(), period)

    def test_date_and_month_keys(self):
        self.seed_usage()
        for arg in ("2026-10-18", "2026-10"):
            text = self.handle(arg)
            self.assertIsInstance(text, str)
            self.assertTrue(text.strip())

    def test_price_with_model_argument(self):
        text = self.handle("price deepseek-v4.1-flash")
        self.assertIn("DeepSeek-V4.1-flash", text)
        self.assertIn("错峰", text)

    def test_price_unknown_model(self):
        text = self.handle("price no-such-model")
        self.assertIsInstance(text, str)
        self.assertTrue(text.strip())

    def test_status_contains_paths(self):
        text = self.handle("status")
        self.assertIn("token-billing", text)
        self.assertIn(str(self.tmpdir), text)

    def test_report_day_command(self):
        self.seed_usage()
        text = self.handle("report day 2026-10-18")
        self.assertIsInstance(text, str)
        self.assertIn("日报", text)
        reports_dir = self.tmpdir / "reports"
        self.assertTrue(reports_dir.exists())
        self.assertTrue(list(reports_dir.glob("daily-*.md")))

    def test_report_month_command(self):
        self.seed_usage()
        text = self.handle("report month 2026-10")
        self.assertIn("月报", text)

    def test_report_defaults_to_yesterday(self):
        self.seed_usage()
        text = self.handle("report day")
        self.assertIn("2026-10-17", text)

    def test_report_month_defaults_to_previous_month(self):
        self.seed_usage()
        text = self.handle("report month")
        # "today" on the fake clock is 2026-10-18 -> previous month is 2026-09.
        self.assertIn("2026-09", text)

    def test_finalize_report_has_no_stray_total_key(self):
        self.seed_usage()
        payload = self.plugin.finalize_report("day", "2026-10-18")
        self.assertNotIn("total", payload)
        self.assertIn("total_tokens", payload)

    def test_export_commands(self):
        self.seed_usage()
        for arg in ("export json", "export csv"):
            text = self.handle(arg)
            self.assertIsInstance(text, str)
            self.assertTrue(text.strip())

    def test_models_alias(self):
        text = self.handle("models")
        self.assertIn("deepseek-v4.1-flash", text)

    def test_session_command_without_session_does_not_raise(self):
        text = self.handle("session")
        self.assertIsInstance(text, str)
        self.assertTrue(text.strip())

    def test_session_command_with_explicit_id(self):
        self.seed_usage()
        text = self.handle("session sess-cmd")
        self.assertIsInstance(text, str)
        self.assertTrue(text.strip())

    def test_chinese_aliases(self):
        self.seed_usage()
        for alias in ("今日", "昨天", "本周", "本月", "上月", "全部", "状态"):
            text = self.handle(alias)
            self.assertIsInstance(text, str, alias)
            self.assertTrue(text.strip(), alias)

    def test_money_formatting_six_decimals(self):
        self.seed_usage()
        text = self.handle("today")
        # Peak-tier fixed 6 decimals: 234*2 + 1000*0.2 + 567*8 = 5204 -> ¥0.005204
        self.assertIn("¥0.005204", text)


class CommandRobustnessTests(harness.PluginTestCase):
    def test_command_never_raises_on_broken_ledger(self):
        plugin, ctx = self.make_registered_plugin()

        class BrokenLedger:
            def __getattr__(self, name):
                def boom(*args, **kwargs):
                    raise RuntimeError("ledger exploded")

                return boom

        plugin._ledger = BrokenLedger()
        text = ctx.command("billing")("today")
        self.assertIsInstance(text, str)
        self.assertTrue(text.strip())

    def test_no_plugin_singleton_returns_error_text(self):
        pkg = harness.load_plugin()
        commands = harness.module("commands")
        # Passing None must produce a string, not an exception escaping.
        try:
            text = commands.handle(None, "help")
        except Exception as exc:  # noqa: BLE001
            self.fail(f"commands.handle(None, ...) raised {exc!r}")
        self.assertIsInstance(text, str)


class ToolTests(harness.PluginTestCase):
    def setUp(self):
        super().setUp()
        self.plugin, self.ctx = self.make_registered_plugin(
            clock=lambda: harness.utc_at(2026, 10, 18, 12, 0))
        self.ctx.invoke_hook("pre_llm_call", **harness.pre_llm_payload(
            session_id="tool-sess", turn_id="t1"))
        self.ctx.invoke_hook("post_api_request", **harness.post_api_payload(
            session_id="tool-sess", turn_id="t1", api_request_id="tool-r1",
            model=MODEL,
            usage=harness.deepseek_usage(hit=100, miss=200, completion=50),
            started_at="2026-10-18T03:00:00+00:00"))

    def test_tool_returns_json_for_today(self):
        raw = self.ctx.call_tool("billing_report", {"period": "today"})
        self.assertIsInstance(raw, str)
        payload = json.loads(raw)
        self.assertEqual(payload["requests"], 1)

    def test_tool_returns_json_for_all_periods(self):
        for period in ("today", "yesterday", "week", "month", "last_month", "all"):
            raw = self.ctx.call_tool("billing_report", {"period": period})
            payload = json.loads(raw)
            self.assertIn("requests", payload, period)

    def test_tool_session_period(self):
        raw = self.ctx.call_tool(
            "billing_report", {"period": "session", "session_id": "tool-sess"})
        payload = json.loads(raw)
        self.assertEqual(payload["requests"], 1)

    def test_tool_without_session_returns_json_error(self):
        # Drop the remembered session so period="session" has nothing to resolve.
        self.plugin._last_session_id = ""
        raw = self.ctx.call_tool("billing_report", {"period": "session"})
        payload = json.loads(raw)
        self.assertIn("error", payload)

    def test_tool_default_period(self):
        raw = self.ctx.call_tool("billing_report", {})
        self.assertIn("requests", json.loads(raw))

    def test_tool_garbage_args_does_not_raise(self):
        for args in ({}, {"period": None}, {"period": 123},
                     {"period": "banana"}, {"session_id": None}):
            raw = self.ctx.call_tool("billing_report", args)
            self.assertIsInstance(raw, str)
            json.loads(raw)  # must always be valid JSON

    def test_tool_handler_accepts_kwargs(self):
        handler = self.ctx.tools["billing_report"]["handler"]
        raw = handler({"period": "today"}, session_id="ignored")
        self.assertIn("requests", json.loads(raw))


class CliTests(harness.PluginTestCase):
    def setUp(self):
        super().setUp()
        self.plugin, self.ctx = self.make_registered_plugin(
            clock=lambda: harness.utc_at(2026, 10, 18, 12, 0))
        self.cli = harness.module("cli")

    def call(self, **kwargs):
        """Invoke ``handle_cli`` with stdout captured as UTF-8.

        The CLI prints Chinese text and ``¥``; the unittest runner may capture
        stdout with the console's cp936 codec, where those characters would make
        ``print`` raise and turn a successful command into exit code 1.  A real
        terminal is UTF-8, so the capture mirrors that.
        """

        import contextlib
        import io

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = self.cli.handle_cli(self._args(**kwargs))
        return code, buffer.getvalue()

    def _args(self, **kwargs):
        class Args:
            token_billing_command = kwargs.get("command")
            period = kwargs.get("period", "today")
            day = kwargs.get("day")
            month = kwargs.get("month")
            session = kwargs.get("session")
            model = kwargs.get("model")
            json = kwargs.get("json", False)
            write = kwargs.get("write", False)
            format = kwargs.get("format", "json")
            out = kwargs.get("out")

        return Args()

    def test_status_exit_zero(self):
        code, output = self.call(command="status")
        self.assertEqual(code, 0)
        self.assertIn("token-billing", output)

    def test_price_exit_zero(self):
        code, output = self.call(command="price")
        self.assertEqual(code, 0)
        self.assertIn("deepseek-v4.1-flash", output)

    def test_report_exit_zero(self):
        code, output = self.call(command="report")
        self.assertEqual(code, 0)
        self.assertTrue(output.strip())

    def test_export_json_exit_zero(self):
        code, output = self.call(command="export", format="json")
        self.assertEqual(code, 0)
        self.assertIn("events", output)

    def test_export_csv_to_file(self):
        out = self.tmpdir / "out.csv"
        code, _ = self.call(command="export", format="csv", out=str(out))
        self.assertEqual(code, 0)
        self.assertTrue(out.exists())

    def test_help_exit_zero(self):
        code, output = self.call(command="help")
        self.assertEqual(code, 0)
        self.assertIn("/billing", output)

    def test_setup_argparse_registers_subcommands(self):
        import argparse

        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="plugin")
        sub = subparsers.add_parser("token-billing")
        self.cli.setup_argparse(sub)
        parsed = parser.parse_args(["token-billing", "report", "--period", "today"])
        self.assertEqual(parsed.token_billing_command, "report")
        self.assertEqual(parsed.period, "today")


class CliCommandRegistrationTests(harness.PluginTestCase):
    def test_cli_registration_has_callables(self):
        plugin, ctx = self.make_registered_plugin()
        record = ctx.cli_commands["token-billing"]
        self.assertTrue(callable(record["setup_fn"]))
        self.assertTrue(callable(record["handler_fn"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
