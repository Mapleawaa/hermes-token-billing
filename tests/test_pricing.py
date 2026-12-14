"""Tests for pricing, usage normalisation and time-tier classification (SPEC §5)."""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402


def pricing():
    return harness.module("pricing")


def tzutil():
    return harness.module("tzutil")


LOCAL = harness.TZ


class UsageShapeTests(unittest.TestCase):
    """``Usage.from_usage`` must understand the three provider payload shapes."""

    @classmethod
    def setUpClass(cls):
        cls.Usage = pricing().Usage

    def test_openai_shape(self):
        usage = self.Usage.from_usage(
            {
                "prompt_tokens": 1234,
                "completion_tokens": 567,
                "total_tokens": 1801,
                "prompt_tokens_details": {"cached_tokens": 1000},
                "completion_tokens_details": {"reasoning_tokens": 123},
            }
        )
        self.assertEqual(usage.input_uncached, 234)
        self.assertEqual(usage.cache_read, 1000)
        self.assertEqual(usage.output, 567)
        self.assertEqual(usage.reasoning, 123)
        self.assertEqual(usage.total, 1801)
        self.assertEqual(usage.summed_total(), 234 + 1000 + 567)

    def test_openai_shape_without_details(self):
        usage = self.Usage.from_usage(
            {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}
        )
        self.assertEqual(usage.input_uncached, 100)
        self.assertEqual(usage.cache_read, 0)
        self.assertEqual(usage.output, 20)
        self.assertEqual(usage.summed_total(), 120)

    def test_anthropic_shape(self):
        usage = self.Usage.from_usage(
            {
                "input_tokens": 500,
                "output_tokens": 80,
                "cache_read_input_tokens": 300,
                "cache_creation_input_tokens": 40,
            }
        )
        self.assertEqual(usage.input_uncached, 500)
        self.assertEqual(usage.cache_read, 300)
        self.assertEqual(usage.cache_write, 40)
        self.assertEqual(usage.output, 80)
        self.assertEqual(usage.summed_total(), 500 + 300 + 40 + 80)

    def test_deepseek_shape(self):
        usage = self.Usage.from_usage(
            {
                "prompt_tokens": 1000,
                "prompt_cache_hit_tokens": 700,
                "prompt_cache_miss_tokens": 300,
                "completion_tokens": 55,
                "total_tokens": 1055,
            }
        )
        self.assertEqual(usage.input_uncached, 300)
        self.assertEqual(usage.cache_read, 700)
        self.assertEqual(usage.output, 55)

    def test_camel_case_and_aliases_tolerated(self):
        usage = self.Usage.from_usage(
            {
                "promptTokens": 10,
                "completionTokens": 5,
                "promptTokensDetails": {"cachedTokens": 4},
                "completionTokensDetails": {"reasoningTokens": 2},
            }
        )
        self.assertEqual(usage.input_uncached, 6)
        self.assertEqual(usage.cache_read, 4)
        self.assertEqual(usage.output, 5)
        self.assertEqual(usage.reasoning, 2)

    def test_missing_and_empty_usage(self):
        for value in (None, {}, 0, "", [], object()):
            usage = self.Usage.from_usage(value)
            self.assertTrue(usage.is_empty(), f"{value!r} should be empty")
            self.assertEqual(usage.summed_total(), 0)
            self.assertEqual(usage.to_dict()["total"], 0)

    def test_negative_and_garbage_numbers_become_zero(self):
        usage = self.Usage.from_usage(
            {
                "prompt_tokens": -5,
                "completion_tokens": "abc",
                "prompt_tokens_details": {"cached_tokens": None},
            }
        )
        self.assertTrue(usage.is_empty())

    def test_reasoning_not_double_counted_in_summed_total(self):
        usage = self.Usage.from_usage(
            {
                "prompt_tokens": 10,
                "completion_tokens": 90,
                "completion_tokens_details": {"reasoning_tokens": 40},
            }
        )
        self.assertEqual(usage.reasoning, 40)
        self.assertEqual(usage.summed_total(), 100)

    def test_dashscope_openai_compat_cached_is_subset_of_prompt(self):
        # DashScope OpenAI-compatible mode: cached_tokens ⊂ prompt_tokens.
        usage = self.Usage.from_usage(
            {
                "prompt_tokens": 2000,
                "completion_tokens": 300,
                "total_tokens": 2300,
                "prompt_tokens_details": {"cached_tokens": 1500},
            }
        )
        self.assertEqual(usage.cache_read, 1500)
        self.assertEqual(usage.input_uncached, 500)
        self.assertEqual(usage.output, 300)
        self.assertEqual(usage.summed_total(), 2300)

    def test_dashscope_native_shape(self):
        # Native DashScope: input_tokens/output_tokens + output_tokens_details.
        usage = self.Usage.from_usage(
            {
                "input_tokens": 800,
                "output_tokens": 120,
                "total_tokens": 920,
                "output_tokens_details": {"reasoning_tokens": 50},
            }
        )
        self.assertEqual(usage.input_uncached, 800)
        self.assertEqual(usage.cache_read, 0)
        self.assertEqual(usage.output, 120)
        self.assertEqual(usage.reasoning, 50)
        # Reasoning is inside output, never added on top.
        self.assertEqual(usage.summed_total(), 920)

    def test_dashscope_native_with_cached_details(self):
        usage = self.Usage.from_usage(
            {
                "input_tokens": 1000,
                "output_tokens": 100,
                "prompt_tokens_details": {"cached_tokens": 600},
            }
        )
        self.assertEqual(usage.cache_read, 600)
        self.assertEqual(usage.input_uncached, 400)
        self.assertEqual(usage.summed_total(), 1100)

    def test_anthropic_cache_fields_outside_input(self):
        usage = self.Usage.from_usage(
            {
                "input_tokens": 200,
                "output_tokens": 50,
                "cache_read_input_tokens": 4000,
                "cache_creation_input_tokens": 700,
            }
        )
        self.assertEqual(usage.input_uncached, 200)
        self.assertEqual(usage.cache_read, 4000)
        self.assertEqual(usage.cache_write, 700)
        self.assertEqual(usage.summed_total(), 4950)

    def test_legacy_top_level_cached_tokens(self):
        usage = self.Usage.from_usage(
            {
                "prompt_tokens": 500,
                "completion_tokens": 100,
                "cached_tokens": 300,
            }
        )
        self.assertEqual(usage.cache_read, 300)
        self.assertEqual(usage.input_uncached, 200)
        self.assertEqual(usage.output, 100)

    def test_hermes_canonical_usage_with_cache_read(self):
        # Hermes' own post_api_request payload is a CanonicalUsage asdict:
        # input_tokens (uncached) + cache_read_tokens + cache_write_tokens and a
        # redundant prompt_tokens that INCLUDES the cache buckets.  The cache
        # keys, not prompt_tokens, decide the shape.
        usage = self.Usage.from_usage(
            {
                "input_tokens": 200,
                "output_tokens": 50,
                "cache_read_tokens": 4000,
                "cache_write_tokens": 0,
                "prompt_tokens": 4200,
                "total_tokens": 4250,
            }
        )
        self.assertEqual(usage.input_uncached, 200)
        self.assertEqual(usage.cache_read, 4000)
        self.assertEqual(usage.cache_write, 0)
        self.assertEqual(usage.output, 50)
        self.assertEqual(usage.summed_total(), 4250)

    def test_hermes_canonical_usage_cache_write_zero_is_not_subset_shape(self):
        # Regression: a cache-miss-only request reports cache_read_tokens: 0 /
        # cache_write_tokens: 0.  Treating those keys as absent would fall back
        # to the OpenAI subset rule and double count (or drop) the input.
        usage = self.Usage.from_usage(
            {
                "input_tokens": 200,
                "output_tokens": 50,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "prompt_tokens": 200,
            }
        )
        self.assertEqual(usage.input_uncached, 200)
        self.assertEqual(usage.cache_read, 0)
        self.assertEqual(usage.cache_write, 0)
        self.assertEqual(usage.summed_total(), 250)

    def test_hermes_canonical_usage_with_cache_write(self):
        usage = self.Usage.from_usage(
            {
                "input_tokens": 200,
                "output_tokens": 50,
                "cache_read_tokens": 0,
                "cache_write_tokens": 500,
                "prompt_tokens": 700,
            }
        )
        self.assertEqual(usage.input_uncached, 200)
        self.assertEqual(usage.cache_read, 0)
        self.assertEqual(usage.cache_write, 500)
        self.assertEqual(usage.summed_total(), 750)

    def test_cache_creation_input_tokens_is_separate_bucket_shape(self):
        usage = self.Usage.from_usage(
            {
                "input_tokens": 100,
                "output_tokens": 10,
                "cache_creation_input_tokens": 250,
                "prompt_tokens": 350,
            }
        )
        self.assertEqual(usage.input_uncached, 100)
        self.assertEqual(usage.cache_write, 250)
        self.assertEqual(usage.summed_total(), 360)

    def test_explicit_cache_creation_nested(self):
        # Anthropic-style explicit cache inside prompt_tokens_details.
        usage = self.Usage.from_usage(
            {
                "prompt_tokens": 1000,
                "completion_tokens": 10,
                "prompt_tokens_details": {
                    "cached_tokens": 100,
                    "cache_creation": {"cache_creation_input_tokens": 250},
                },
            }
        )
        self.assertEqual(usage.cache_write, 250)
        self.assertEqual(usage.cache_read, 100)
        self.assertEqual(usage.input_uncached, 900)

    def test_reasoning_never_added_to_total_any_shape(self):
        shapes = [
            {"prompt_tokens": 10, "completion_tokens": 20,
             "completion_tokens_details": {"reasoning_tokens": 5}},
            {"input_tokens": 10, "output_tokens": 20,
             "output_tokens_details": {"reasoning_tokens": 5}},
            {"prompt_cache_hit_tokens": 3, "prompt_cache_miss_tokens": 7,
             "completion_tokens": 20,
             "completion_tokens_details": {"reasoning_tokens": 5}},
        ]
        for shape in shapes:
            usage = self.Usage.from_usage(shape)
            self.assertEqual(usage.reasoning, 5, shape)
            self.assertEqual(
                usage.summed_total(),
                usage.input_uncached + usage.cache_read + usage.cache_write + usage.output,
                shape,
            )
            # reasoning is a subset of output, so a 5-token reasoning block
            # must not add 5 more tokens anywhere.
            self.assertEqual(
                usage.summed_total(),
                usage.input_uncached + usage.cache_read + usage.cache_write + usage.output,
            )
            self.assertLessEqual(usage.reasoning, usage.output if usage.output else 0, shape)


class TimeTierTests(unittest.TestCase):
    """Off-peak window is 22:00–08:00 Asia/Shanghai."""

    def setUp(self):
        self.mod = pricing()

    def local(self, hour, minute=0, day=18):
        return datetime(2026, 10, day, hour, minute, tzinfo=LOCAL)

    def test_off_peak_start_boundary_2200_is_off_peak(self):
        self.assertTrue(self.mod.is_off_peak(self.local(22, 0)))

    def test_2159_is_peak(self):
        self.assertFalse(self.mod.is_off_peak(self.local(21, 59)))

    def test_midnight_0030_is_off_peak(self):
        self.assertTrue(self.mod.is_off_peak(self.local(0, 30)))

    def test_0759_is_off_peak(self):
        self.assertTrue(self.mod.is_off_peak(self.local(7, 59)))

    def test_0800_boundary_is_peak(self):
        self.assertFalse(self.mod.is_off_peak(self.local(8, 0)))

    def test_midday_is_peak(self):
        self.assertFalse(self.mod.is_off_peak(self.local(12, 0)))

    def test_start_equals_end_is_all_day_off_peak(self):
        for hour in (0, 8, 12, 22):
            self.assertTrue(self.mod.is_off_peak(self.local(hour), "00:00", "00:00"))

    def test_non_crossing_window(self):
        # 09:00-17:00 style window (start < end)
        self.assertTrue(self.mod.is_off_peak(self.local(10, 0), "09:00", "17:00"))
        self.assertFalse(self.mod.is_off_peak(self.local(18, 0), "09:00", "17:00"))
        self.assertFalse(self.mod.is_off_peak(self.local(8, 59), "09:00", "17:00"))

    def test_classify_tier_returns_spec_values(self):
        self.assertEqual(self.mod.classify_tier(self.local(23, 0)), "off_peak")
        self.assertEqual(self.mod.classify_tier(self.local(12, 0)), "peak")
        self.assertEqual(
            self.mod.classify_tier(self.local(12, 0), ("22:00", "08:00")), "peak"
        )


class PriceBookTests(unittest.TestCase):
    def setUp(self):
        config_mod = harness.module("config")
        self.config = config_mod.build_config()

    def test_default_price_book_has_deepseek_flash(self):
        book = self.config.price_book
        entry = book.resolve("deepseek-v4.1-flash")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.key, "deepseek-v4.1-flash")
        self.assertEqual(entry.display_name, "DeepSeek-V4.1-flash")
        self.assertAlmostEqual(entry.peak.input, 2.0)
        self.assertAlmostEqual(entry.off_peak.input, 1.0)
        self.assertAlmostEqual(entry.peak.cache_read, 0.2)
        self.assertAlmostEqual(entry.off_peak.output, 4.0)
        self.assertEqual(entry.unit, 1_000_000)

    def test_resolve_with_provider_prefix(self):
        book = self.config.price_book
        self.assertIsNotNone(book.resolve("bailian/deepseek-v4.1-flash"))
        self.assertIsNotNone(book.resolve("DASHSCOPE/deepseek-v4.1"))

    def test_resolve_match_substring_case_insensitive(self):
        book = self.config.price_book
        self.assertIsNotNone(book.resolve("DeepSeek-V4.1"))
        self.assertIsNotNone(book.resolve("deepseek-v4.1-flash-preview"))

    def test_unknown_model_resolves_to_none_without_default(self):
        book = self.config.price_book
        self.assertIsNone(book.resolve("totally-unknown-model"))
        self.assertIsNone(book.resolve(""))
        self.assertIsNone(book.resolve(None))

    def test_default_model_fallback(self):
        book = pricing().PriceBook(
            self.config.pricing["models"], default_model="deepseek-v4.1-flash"
        )
        entry = book.resolve("unknown-model")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.key, "deepseek-v4.1-flash")

    def test_table_contains_rows(self):
        rows = self.config.price_book.table()
        self.assertTrue(rows)
        first = rows[0]
        for key in ("model", "display_name", "unit", "peak", "off_peak"):
            self.assertIn(key, first)


class CostMathTests(unittest.TestCase):
    def setUp(self):
        self.mod = pricing()
        self.config = harness.module("config").build_config()
        self.entry = self.config.model_pricing("deepseek-v4.1-flash")

    def test_spec_off_peak_example(self):
        # 1234 uncached * ¥1 + 1000 cache * ¥0.1 + 567 output * ¥4, per 1e6 tokens
        usage = self.mod.Usage(
            input_uncached=1234, cache_read=1000, output=567, total=1801
        )
        cost = self.mod.compute_cost(self.entry, "off_peak", usage)
        self.assertIsNotNone(cost)
        self.assertAlmostEqual(cost, 0.003602, places=12)
        # Independent computation, not just a mirrored constant.
        expected = (1234 * 1.0 + 1000 * 0.1 + 567 * 4.0) / 1_000_000
        self.assertAlmostEqual(cost, expected, places=12)

    def test_peak_cost(self):
        usage = self.mod.Usage(input_uncached=1234, cache_read=1000, output=567)
        cost = self.mod.compute_cost(self.entry, "peak", usage)
        expected = (1234 * 2.0 + 1000 * 0.2 + 567 * 8.0) / 1_000_000
        self.assertAlmostEqual(cost, expected, places=12)

    def test_no_pricing_returns_none(self):
        usage = self.mod.Usage(input_uncached=1)
        self.assertIsNone(self.mod.compute_cost(None, "peak", usage))

    def test_cache_write_falls_back_to_input_price(self):
        usage = self.mod.Usage(cache_write=1000)
        cost = self.mod.compute_cost(self.entry, "off_peak", usage)
        self.assertAlmostEqual(cost, 1000 * 1.0 / 1_000_000, places=12)

    def test_explicit_cache_write_price_is_used(self):
        models = {
            "m": {
                "peak": {"input": 2.0, "cache_read": 0.2, "cache_write": 3.0, "output": 8.0},
                "off_peak": {"input": 1.0, "cache_read": 0.1, "cache_write": 2.0,
                             "output": 4.0},
            }
        }
        book = self.mod.PriceBook(models)
        entry = book.resolve("m")
        usage = self.mod.Usage(cache_write=1_000_000)
        self.assertAlmostEqual(
            self.mod.compute_cost(entry, "peak", usage), 3.0, places=12
        )

    def test_zero_usage_costs_zero(self):
        usage = self.mod.Usage()
        self.assertAlmostEqual(self.mod.compute_cost(self.entry, "peak", usage), 0.0)

    def test_breakdown_sums_to_total(self):
        usage = self.mod.Usage(
            input_uncached=1234, cache_read=1000, cache_write=10, output=567
        )
        breakdown = self.mod.compute_breakdown(self.entry, "off_peak", usage)
        total = self.mod.compute_cost(self.entry, "off_peak", usage)
        self.assertAlmostEqual(sum(breakdown.values()), total, places=12)
        for key in ("input", "cache_read", "cache_write", "output"):
            self.assertIn(key, breakdown)


class TimestampTests(unittest.TestCase):
    def setUp(self):
        self.mod = tzutil()

    def test_iso_with_z(self):
        parsed = self.mod.parse_ts("2026-10-18T04:30:00Z")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.tzinfo, timezone.utc)
        self.assertEqual(parsed.hour, 4)

    def test_iso_with_offset(self):
        parsed = self.mod.parse_ts("2026-10-18T12:30:00+08:00")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.astimezone(LOCAL).hour, 12)

    def test_naive_datetime_assumed_utc(self):
        parsed = self.mod.parse_ts(datetime(2026, 10, 18, 1, 2, 3))
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.tzinfo, timezone.utc)

    def test_epoch_seconds(self):
        parsed = self.mod.parse_ts(1_700_000_000)
        self.assertIsNotNone(parsed)
        self.assertEqual(int(parsed.timestamp()), 1_700_000_000)

    def test_garbage_returns_none(self):
        for value in ("not-a-date", "", None, "2026-13-45T99:99:99", object()):
            self.assertIsNone(self.mod.parse_ts(value))

    def test_resolve_tz_default_and_fallback(self):
        self.mod.resolve_tz(None)
        self.mod.resolve_tz("Asia/Shanghai")
        # Unknown zone must degrade, not raise.
        self.mod.resolve_tz("Mars/Olympus_Mons")


class RoundTripHelpersTests(unittest.TestCase):
    def test_usage_to_dict_keys(self):
        usage = pricing().Usage(input_uncached=1, cache_read=2, cache_write=3,
                                output=4, reasoning=5, total=10)
        data = usage.to_dict()
        for key in ("input_uncached", "cache_read", "cache_write", "output",
                    "reasoning", "total"):
            self.assertIn(key, data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
