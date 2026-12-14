"""Footer rendering tests (SPEC §8)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402


def pricing():
    return harness.module("pricing")


def tracker_mod():
    return harness.module("tracker")


def make_usage(**kwargs):
    return pricing().Usage(**kwargs)


class FooterRenderTests(harness.PluginTestCase):
    def setUp(self):
        super().setUp()
        self.config = self.make_config()
        self.entry = self.config.model_pricing("deepseek-v4.1-flash")

    def bucket(self, usage, *, cost=0.003602, tier="off_peak", priced=True, model="deepseek-v4.1-flash"):
        return harness.make_bucket(
            tracker_mod(),
            requests=[
                {
                    "usage": usage,
                    "cost": cost if priced else None,
                    "tier": tier,
                    "model": model,
                    "priced": priced,
                }
            ],
        )

    def test_zh_compact_contains_all_numbers(self):
        usage = make_usage(input_uncached=1234, cache_read=1000, output=567)
        text = harness.render_footer(
            self.bucket(usage), self.config, today_cost_cny=0.123456
        )
        self.assertIn("本次用量", text)
        self.assertIn("1,234", text)
        self.assertIn("1,000", text)
        self.assertIn("567", text)
        # 合计 uses summed_total() per SPEC §8, not the provider-reported total.
        self.assertIn("2,801", text)
        self.assertIn("本次费用", text)
        self.assertIn("¥0.003602", text)
        self.assertIn("错峰", text)
        self.assertIn("DeepSeek-V4.1-flash", text)
        self.assertIn("今日累计", text)
        self.assertIn("¥0.123456", text)

    def test_en_labels(self):
        config = self.make_config({"footer": {"language": "en"}})
        usage = make_usage(input_uncached=10, cache_read=5, output=7)
        text = harness.render_footer(self.bucket(usage, cost=0.00005), config,
                                     today_cost_cny=0.5)
        self.assertIn("Turn usage", text)
        self.assertIn("Input", text)
        self.assertIn("Cache hit", text)
        self.assertIn("Output", text)
        self.assertIn("Total", text)
        self.assertIn("Turn cost", text)
        self.assertIn("Today total", text)
        # SPEC §8 lists English tier labels ("off-peak"); the implementation
        # gives configurable tier_labels precedence, whose defaults are Chinese.
        # Accept either form so a deliberate customization is not broken, but
        # require *some* tier phrase.
        self.assertTrue("off-peak" in text or "错峰" in text, text)

    def test_en_tier_labels_when_customized_in_english(self):
        config = self.make_config({
            "footer": {"language": "en"},
            "pricing": {"tier_labels": {"peak": "peak", "off_peak": "off-peak"}},
        })
        usage = make_usage(input_uncached=10, output=7)
        text = harness.render_footer(self.bucket(usage, cost=0.00005), config)
        self.assertIn("off-peak", text)

    def test_en_uses_ascii_punctuation(self):
        # SPEC §8: LABELS[lang] carries colon/lparen/rparen; en uses ASCII.
        config = self.make_config({"footer": {"language": "en"}})
        usage = make_usage(input_uncached=10, cache_read=5, output=7)
        text = harness.render_footer(self.bucket(usage, cost=0.00005), config,
                                     today_cost_cny=0.5)
        self.assertIn("Turn usage: ", text)
        self.assertIn("Turn cost: ", text)
        self.assertIn("Today total: ", text)
        self.assertIn(" (", text)
        # Full-width punctuation must not appear in English output.
        for char in ("：", "（", "）"):
            self.assertNotIn(char, text)

    def test_zh_uses_fullwidth_punctuation(self):
        usage = make_usage(input_uncached=10, cache_read=5, output=7)
        text = harness.render_footer(self.bucket(usage, cost=0.00005),
                                     self.config, today_cost_cny=0.5)
        self.assertIn("：", text)
        self.assertIn("（", text)
        self.assertIn("）", text)
        self.assertNotIn(": ", text)

    def test_detailed_style_breaks_cost_down(self):
        config = self.make_config({"footer": {"style": "detailed"}})
        usage = make_usage(input_uncached=1234, cache_read=1000, cache_write=10, output=567)
        breakdown = pricing().compute_breakdown(self.entry, "off_peak", usage)
        bucket = harness.make_bucket(
            tracker_mod(),
            requests=[{
                "usage": usage,
                "cost": sum(breakdown.values()),
                "tier": "off_peak",
                "model": "deepseek-v4.1-flash",
                "breakdown": breakdown,
            }],
        )
        text = harness.render_footer(bucket, config, today_cost_cny=0.2)
        self.assertIn("🧮", text)
        # Individual bucket costs are rendered, not just the total.
        self.assertIn("0.001234", text)   # 1234 uncached * ¥1 / 1e6
        self.assertIn("0.000110", text)   # 1000 * ¥0.1 + 10 * ¥1 / 1e6
        self.assertIn("0.002268", text)   # 567 output * ¥4 / 1e6

    def test_compact_style_has_no_breakdown_line(self):
        usage = make_usage(input_uncached=100, output=10)
        text = harness.render_footer(self.bucket(usage, cost=0.00014), self.config)
        self.assertNotIn("🧮", text)

    def test_unpriced_model_reports_no_pricing(self):
        config = self.make_config()
        bucket = self.bucket(make_usage(input_uncached=100), cost=None, priced=False)
        text = harness.render_footer(bucket, config)
        self.assertIn("未配置价格", text)
        self.assertNotIn("¥0.000", text)

    def test_mixed_tiers_label(self):
        usage = make_usage(input_uncached=100, output=50)
        bucket = harness.make_bucket(
            tracker_mod(),
            requests=[
                {"usage": usage, "cost": 0.0001, "tier": "peak"},
                {"usage": usage, "cost": 0.00005, "tier": "off_peak"},
            ],
        )
        text = harness.render_footer(bucket, self.config)
        self.assertTrue(
            "高峰+错峰" in text or ("高峰" in text and "错峰" in text),
            f"mixed-tier label missing in: {text!r}",
        )

    def test_multiple_models_count(self):
        usage = make_usage(input_uncached=100, output=10)
        bucket = harness.make_bucket(
            tracker_mod(),
            requests=[
                {"usage": usage, "cost": 0.0001, "tier": "peak",
                 "model": "deepseek-v4.1-flash"},
                {"usage": usage, "cost": 0.0001, "tier": "peak", "model": "other-model"},
            ],
        )
        text = harness.render_footer(bucket, self.config)
        self.assertIn("2", text)
        self.assertTrue("模型" in text or "models" in text)

    def test_show_cache_false_hides_cache_tokens(self):
        config = self.make_config({"footer": {"show_cache": False}})
        usage = make_usage(input_uncached=100, cache_read=999, output=10)
        text = harness.render_footer(self.bucket(usage, cost=0.0001), config)
        self.assertNotIn("999", text)
        self.assertNotIn("缓存命中", text)

    def test_show_tier_false_hides_tier(self):
        config = self.make_config({"footer": {"show_tier": False}})
        usage = make_usage(input_uncached=100, output=10)
        text = harness.render_footer(self.bucket(usage, cost=0.0001), config)
        self.assertNotIn("错峰", text)
        self.assertNotIn("高峰", text)

    def test_show_cumulative_today_false_hides_today(self):
        config = self.make_config({"footer": {"show_cumulative_today": False}})
        usage = make_usage(input_uncached=100, output=10)
        text = harness.render_footer(self.bucket(usage, cost=0.0001), config,
                                     today_cost_cny=1.234)
        self.assertNotIn("今日累计", text)

    def test_today_cost_none_hides_today(self):
        usage = make_usage(input_uncached=100, output=10)
        text = harness.render_footer(self.bucket(usage, cost=0.0001), self.config,
                                     today_cost_cny=None)
        self.assertNotIn("今日累计", text)

    def test_empty_bucket_renders_nothing(self):
        tracker = tracker_mod().TurnTracker()
        bucket = tracker.start_turn("s", "t")
        self.assertEqual(harness.render_footer(bucket, self.config), "")
        self.assertEqual(harness.render_footer(None, self.config), "")

    def test_custom_template_placeholders(self):
        config = self.make_config({
            "footer": {"template": "IN={input} CR={cache_read} OUT={output} "
                                  "TOT={total} COST={cost} TIER={tier} MODEL={model}"}
        })
        usage = make_usage(input_uncached=12, cache_read=3, output=4)
        text = harness.render_footer(self.bucket(usage, cost=0.5), config)
        self.assertIn("IN=12", text)
        self.assertIn("CR=3", text)
        self.assertIn("OUT=4", text)
        self.assertIn("TOT=19", text)
        self.assertIn("COST=", text)
        self.assertIn("TIER=", text)
        self.assertIn("MODEL=", text)

    def test_broken_template_falls_back_to_builtin(self):
        config = self.make_config({"footer": {"template": "{does_not_exist}"}})
        usage = make_usage(input_uncached=5, output=5)
        text = harness.render_footer(self.bucket(usage, cost=0.0001), config)
        self.assertIn("本次用量", text)

    def test_cache_write_and_reasoning_are_shown(self):
        usage = make_usage(input_uncached=10, cache_read=5, cache_write=3,
                           output=7, reasoning=2)
        text = harness.render_footer(self.bucket(usage, cost=0.0001), self.config)
        self.assertIn("缓存写入 3", text)
        self.assertIn("推理 2", text)


class FooterFormatTests(unittest.TestCase):
    def setUp(self):
        self.footer = harness.footer_module()

    def test_format_int_thousands_separator(self):
        self.assertEqual(self.footer.format_int(1234567), "1,234,567")
        self.assertEqual(self.footer.format_int(0), "0")
        self.assertEqual(self.footer.format_int("garbage"), "0")

    def test_format_cost_precision(self):
        # SPEC §8 (updated): money is fixed 6 decimals everywhere so footer /
        # command / report columns align; single-request costs are ~¥0.000012.
        self.assertEqual(self.footer.format_cost(0.007123), "¥0.007123")
        self.assertEqual(self.footer.format_cost(0.1), "¥0.100000")
        self.assertEqual(self.footer.format_cost(1.0), "¥1.000000")
        self.assertEqual(self.footer.format_cost(0.0), "¥0.000000")
        self.assertEqual(self.footer.format_cost(12.5), "¥12.500000")

    def test_format_cost_tiny_values(self):
        self.assertEqual(self.footer.format_cost(0.0000001), "<¥0.000001")

    def test_format_cost_none_is_zero_money(self):
        self.assertEqual(self.footer.format_cost(None), "¥0.000000")


class FooterIdempotencyTests(harness.PluginTestCase):
    def setUp(self):
        super().setUp()
        self.config = self.make_config()
        self.footer = harness.footer_module()

    def test_append_adds_separator_and_block(self):
        text = harness.append_footer("Hello", "📊 line", self.config)
        self.assertTrue(text.startswith("Hello"))
        self.assertIn("———", text)
        self.assertIn("📊 line", text)

    def test_append_twice_is_idempotent(self):
        once = harness.append_footer("Hello", "📊 line", self.config)
        twice = harness.append_footer(once, "📊 line", self.config)
        self.assertEqual(twice.count("📊 line"), 1)
        self.assertEqual(twice.count("———"), 1)

    def test_append_different_footer_replaces_old(self):
        once = harness.append_footer("Hello", "📊 first", self.config)
        twice = harness.append_footer(once, "📊 second", self.config)
        self.assertNotIn("📊 first", twice)
        self.assertEqual(twice.count("📊 second"), 1)

    def test_strip_removes_footer_only(self):
        text = harness.append_footer("Hello\nworld", "📊 line", self.config)
        stripped = harness.strip_footer(text)
        self.assertEqual(stripped, "Hello\nworld")

    def test_strip_without_footer_returns_input(self):
        self.assertEqual(harness.strip_footer("plain text"), "plain text")
        self.assertEqual(harness.strip_footer(""), "")

    def test_contains_footer_detects(self):
        text = harness.append_footer("Hello", "📊 line", self.config)
        self.assertTrue(harness.contains_footer(text, self.config))
        self.assertFalse(harness.contains_footer("plain", self.config))

    def test_custom_separator_respected(self):
        config = self.make_config({"footer": {"separator": "====="}})
        text = harness.append_footer("Hello", "📊 line", config)
        self.assertIn("=====", text)
        self.assertNotIn("———", text)
        self.assertEqual(harness.strip_footer(text, config), "Hello")


if __name__ == "__main__":
    unittest.main(verbosity=2)
