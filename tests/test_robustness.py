"""Robustness / fail-open regression tests (SPEC §13 last bullet, SPEC §3).

Every hook must swallow malformed payloads: ``usage=None``, garbage
``started_at``, unknown models, wrong types, empty strings, or a broken ledger.
Nothing in this module may let an exception escape into the agent loop.
"""

import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402

MODEL = "deepseek-v4.1-flash"

HOOK_NAMES = (
    "pre_llm_call",
    "post_api_request",
    "post_auxiliary_call",
    "transform_llm_output",
    "on_session_end",
)


class HookPayloadRobustnessTests(harness.PluginTestCase):
    def setUp(self):
        super().setUp()
        self.plugin, self.ctx = self.make_registered_plugin(
            clock=lambda: harness.utc_at(2026, 10, 18, 12, 0))

    def call_all_hooks(self, **payload):
        """Every hook must return normally for the given payload."""

        for hook in HOOK_NAMES:
            callbacks = self.ctx.hooks.get(hook, [])
            self.assertTrue(callbacks, f"{hook} not registered")
            for callback in callbacks:
                try:
                    callback(**payload)
                except Exception as exc:  # noqa: BLE001
                    self.fail(f"hook {hook} raised {exc!r} for payload {payload!r}")

    def test_usage_none_does_not_raise(self):
        self.call_all_hooks(**harness.post_api_payload(usage=None))

    def test_usage_garbage_types_do_not_raise(self):
        for usage in (None, {}, 0, "", [], "garbage", object(),
                      {"prompt_tokens": "abc"},
                      {"prompt_tokens": None, "completion_tokens": []},
                      {"prompt_tokens_details": "not-a-dict"},
                      {"completion_tokens_details": None},
                      {"input_tokens": {"nested": 1}},
                      {"total_tokens": float("nan")}):
            self.ctx.invoke_hook("post_api_request", usage=usage)
            self.ctx.invoke_hook("post_auxiliary_call", usage=usage)

    def test_garbage_started_at_does_not_raise(self):
        usage = harness.deepseek_usage(hit=1, miss=2, completion=3)
        for value in ("not-a-date", "", "2026-13-45T99:99:99", "   ",
                      object(), [], {}, float("inf"), 1e300):
            self.ctx.invoke_hook("post_api_request", usage=usage, started_at=value)
            self.ctx.invoke_hook("post_api_request", usage=usage, ended_at=value)

    def test_unknown_model_does_not_raise(self):
        usage = harness.deepseek_usage(hit=1, miss=2, completion=3)
        for model in ("totally-unknown", "", "bailian/unknown:tag", None, 123):
            self.ctx.invoke_hook("post_api_request", usage=usage, model=model)
        # Unknown model must be recorded without a cost (unpriced).
        summary = self.plugin.ledger.all_summary()
        self.assertGreater(summary["requests"], 0)
        self.assertGreater(summary["unpriced_requests"], 0)

    def test_unknown_model_footer_does_not_crash(self):
        self.ctx.invoke_hook("pre_llm_call", session_id="s-unknown", turn_id="t")
        self.ctx.invoke_hook("post_api_request", session_id="s-unknown", turn_id="t",
                             api_request_id="u-1", model="mystery-model",
                             usage=harness.deepseek_usage(hit=1, miss=2, completion=3),
                             started_at="2026-10-18T03:00:00+00:00")
        text = self.ctx.invoke_hook_values(
            "transform_llm_output",
            **harness.transform_payload(session_id="s-unknown"))[0]
        self.assertIn("未配置价格", text)

    def test_missing_required_kwargs_do_not_raise(self):
        for hook in HOOK_NAMES:
            for callback in self.ctx.hooks[hook]:
                callback()  # no arguments at all

    def test_empty_strings_everywhere(self):
        self.call_all_hooks(
            session_id="", turn_id="", api_request_id="", model="", provider="",
            usage=harness.deepseek_usage(hit=1, miss=1, completion=1),
            started_at="", ended_at="",
        )

    def test_wrong_keyword_types(self):
        self.ctx.invoke_hook("post_api_request", session_id=None, turn_id=None,
                             api_request_id=None, model=None, provider=None,
                             usage={"prompt_tokens": 5, "completion_tokens": 5})
        self.ctx.invoke_hook("pre_llm_call", session_id=None, turn_id=None)
        self.ctx.invoke_hook("transform_llm_output", response_text=None,
                             session_id=None)

    def test_transform_with_none_response_text(self):
        self.ctx.invoke_hook("pre_llm_call", session_id="s", turn_id="t")
        self.ctx.invoke_hook("post_api_request", session_id="s", turn_id="t",
                             api_request_id="r", usage=harness.deepseek_usage(
                                 hit=1, miss=1, completion=1),
                             started_at="2026-10-18T03:00:00+00:00")
        results = self.ctx.invoke_hook_values("transform_llm_output",
                                              response_text=None, session_id="s")
        self.assertTrue(results)
        self.assertIsInstance(results[0], str)

    def test_extra_unknown_kwargs_ignored(self):
        self.ctx.invoke_hook("post_api_request", session_id="s", turn_id="t",
                             api_request_id="xk", usage=harness.deepseek_usage(
                                 hit=1, miss=1, completion=1),
                             started_at="2026-10-18T03:00:00+00:00",
                             totally_unknown_field={"a": 1}, another=object())

    def test_broken_ledger_does_not_break_hooks(self):
        class BrokenLedger:
            def __getattr__(self, name):
                def boom(*args, **kwargs):
                    raise RuntimeError("ledger exploded")

                return boom

        plugin, ctx = self.make_registered_plugin()
        plugin._ledger = BrokenLedger()
        ctx.invoke_hook("pre_llm_call", session_id="s", turn_id="t")
        ctx.invoke_hook("post_api_request", session_id="s", turn_id="t",
                        api_request_id="r", usage=harness.deepseek_usage(
                            hit=1, miss=1, completion=1),
                        started_at="2026-10-18T03:00:00+00:00")
        ctx.invoke_hook("transform_llm_output", session_id="s")
        ctx.invoke_hook("on_session_end", session_id="s")

    def test_clock_returning_garbage_does_not_break(self):
        def bad_clock():
            raise RuntimeError("clock exploded")

        plugin, ctx = self.make_registered_plugin(clock=bad_clock)
        ctx.invoke_hook("pre_llm_call", session_id="s", turn_id="t")
        ctx.invoke_hook("post_api_request", session_id="s", turn_id="t",
                        api_request_id="r", usage=harness.deepseek_usage(
                            hit=1, miss=1, completion=1))  # no started_at

    def test_clock_returning_naive_datetime(self):
        plugin, ctx = self.make_registered_plugin(
            clock=lambda: datetime(2026, 10, 18, 4, 0, 0))
        ctx.invoke_hook("pre_llm_call", session_id="s", turn_id="t")
        ctx.invoke_hook("post_api_request", session_id="s", turn_id="t",
                        api_request_id="r", usage=harness.deepseek_usage(
                            hit=1, miss=1, completion=1))
        self.assertGreaterEqual(plugin.ledger.count(), 1)

    def test_usage_payload_with_subclass_mapping(self):
        from collections import OrderedDict

        usage = OrderedDict(prompt_tokens=10, completion_tokens=5)
        self.ctx.invoke_hook("post_api_request", usage=usage,
                             session_id="s", turn_id="t", api_request_id="od")

    def test_zero_usage_is_not_recorded(self):
        before = self.plugin.ledger.count()
        self.ctx.invoke_hook("post_api_request", usage=None, session_id="s",
                             turn_id="t", api_request_id="zero")
        self.ctx.invoke_hook("post_api_request", usage={}, session_id="s",
                             turn_id="t", api_request_id="zero2")
        self.assertEqual(self.plugin.ledger.count(), before)


class ConfigRobustnessTests(harness.PluginTestCase):
    def test_build_config_with_broken_get_config(self):
        config_mod = harness.module("config")

        def broken(path, default=None):
            raise RuntimeError("config backend down")

        config = config_mod.build_config(get_config=broken)
        self.assertTrue(config.enabled)
        self.assertEqual(config.currency, "CNY")
        self.assertEqual(config.off_peak_window(), ("22:00", "08:00"))

    def test_config_with_non_mapping_sections(self):
        config_mod = harness.module("config")
        config = config_mod.build_config(
            get_config=lambda path, default=None: "not-a-mapping")
        self.assertEqual(config.footer.get("language"), "zh")
        self.assertEqual(config.pricing.get("timezone"), "Asia/Shanghai")

    def test_config_with_garbage_values(self):
        config_mod = harness.module("config")
        config = config_mod.build_config(overrides={
            "enabled": "false",
            "currency": None,
            "footer": {"language": 123, "style": None, "show_cache": "no"},
            "pricing": {"off_peak_start": "garbage", "off_peak_end": "",
                        "models": {"broken": "not-a-dict"}},
            "scheduler": {"keep_days": "abc", "daily_time": "99:99"},
        })
        self.assertFalse(config.enabled)
        self.assertEqual(config.currency, "CNY")
        self.assertEqual(config.keep_days, 400)
        # A broken model entry must be skipped, not crash the price book.
        self.assertIsNone(config.model_pricing("broken"))

    def test_tier_labels_default_empty(self):
        config = self.make_config()
        self.assertEqual(config.tier_labels(), {})

    def test_tier_labels_override_merges(self):
        config = self.make_config(
            {"pricing": {"tier_labels": {"peak": "忙时", "off_peak": "闲时"}}})
        self.assertEqual(config.tier_labels().get("peak"), "忙时")

    def test_enabled_false_short_circuits_hooks(self):
        plugin, ctx = self.make_registered_plugin({"enabled": False})
        ctx.invoke_hook("pre_llm_call", session_id="s", turn_id="t")
        ctx.invoke_hook("post_api_request", session_id="s", turn_id="t",
                        api_request_id="r", usage=harness.deepseek_usage(
                            hit=1, miss=1, completion=1))
        self.assertEqual(plugin.ledger.count(), 0)

    def test_data_dir_env_override_is_used(self):
        paths = harness.module("paths")
        self.assertEqual(os.path.abspath(str(paths.data_dir())),
                         os.path.abspath(str(self.tmpdir)))
        db = paths.db_path()
        self.assertTrue(str(db).startswith(str(self.tmpdir)))

    def test_strip_footer_from_history_default_true(self):
        config_mod = harness.module("config")
        # Present in DEFAULTS (SPEC §4) and surfaced as a bool property.
        self.assertIn("strip_footer_from_history",
                      config_mod.DEFAULTS["tracking"])
        self.assertIs(config_mod.DEFAULTS["tracking"]["strip_footer_from_history"],
                      True)
        config = config_mod.build_config()
        self.assertIs(config.strip_footer_from_history, True)

    def test_strip_footer_from_history_can_be_disabled(self):
        config = self.make_config(
            {"tracking": {"strip_footer_from_history": False}})
        self.assertIs(config.strip_footer_from_history, False)
        # A truthy string is coerced like every other boolean config value.
        config = self.make_config(
            {"tracking": {"strip_footer_from_history": "off"}})
        self.assertIs(config.strip_footer_from_history, False)

    def test_plugin_never_writes_into_plugin_dir(self):
        # The install directory must stay untouched (SPEC §3).
        plugin, ctx = self.make_registered_plugin()
        ctx.invoke_hook("post_api_request", session_id="s", turn_id="t",
                        api_request_id="r", usage=harness.deepseek_usage(
                            hit=1, miss=1, completion=1))
        self.assertFalse((harness.PLUGIN_DIR / "usage.db").exists())
        self.assertFalse((harness.PLUGIN_DIR / "reports").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
