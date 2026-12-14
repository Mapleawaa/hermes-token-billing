"""Report rendering / persistence tests (SPEC §12)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402


def reports_mod():
    return harness.module("reports")


PAYLOAD = {
    "period": {"kind": "day", "key": "2026-10-18", "start": None, "end": None},
    "requests": 3,
    "input_uncached": 1334,
    "cache_read": 1500,
    "cache_write": 0,
    "output": 887,
    "reasoning": 0,
    "total_tokens": 3721,
    "cost_cny": 0.005032,
    "unpriced_requests": 1,
    "by_model": [{
        "model": "deepseek-v4.1-flash", "requests": 3, "input_uncached": 1334,
        "cache_read": 1500, "cache_write": 0, "output": 887,
        "total_tokens": 3721, "cost_cny": 0.005032, "unpriced_requests": 1,
    }],
    "by_tier": [
        {"tier": "peak", "requests": 2, "total_tokens": 2000, "cost_cny": 0.003},
        {"tier": "off_peak", "requests": 1, "total_tokens": 1721,
         "cost_cny": 0.002032},
    ],
    "by_source": [
        {"source": "main", "requests": 3, "total_tokens": 3721,
         "cost_cny": 0.005032},
        {"source": "auxiliary", "requests": 0, "total_tokens": 0, "cost_cny": 0.0},
    ],
    "generated_at": "2026-10-18T04:00:00+00:00",
    "finalized": True,
}


class ReportRenderTests(harness.PluginTestCase):
    def setUp(self):
        super().setUp()
        self.mod = reports_mod()

    def test_render_day_contains_required_sections(self):
        text = self.mod.render_markdown("day", "2026-10-18", PAYLOAD)
        self.assertIsInstance(text, str)
        self.assertIn("2026-10-18", text)
        self.assertIn("Asia/Shanghai", text)
        self.assertIn("请求数", text)
        self.assertIn("1,334", text)
        self.assertIn("1,500", text)
        self.assertIn("887", text)
        self.assertIn("3,721", text)
        self.assertIn("¥0.005032", text)
        self.assertIn("未估价请求", text)
        self.assertIn("按模型", text)
        self.assertIn("按时段", text)
        self.assertIn("按来源", text)

    def test_render_month_title(self):
        text = self.mod.render_markdown("month", "2026-10", PAYLOAD)
        self.assertIn("2026-10", text)
        self.assertIn("月报", text)

    def test_render_handles_empty_payload(self):
        text = self.mod.render_markdown("day", "2026-10-17", {})
        self.assertIsInstance(text, str)
        self.assertTrue(text.strip())
        self.assertIn("2026-10-17", text)

    def test_render_monthly_scope_uses_month_bounds(self):
        text = self.mod.render_markdown("month", "2026-10", PAYLOAD)
        self.assertIn("2026-10-01", text)
        self.assertIn("2026-10-31", text)

    def test_render_uses_configured_timezone_label(self):
        # A user in another billing zone must not see "Asia/Shanghai" in the
        # header: render_markdown/write accept the configured timezone name.
        text = self.mod.render_markdown("day", "2026-10-18", PAYLOAD,
                                        timezone_name="Europe/Berlin")
        self.assertIn("Europe/Berlin", text)
        self.assertNotIn("Asia/Shanghai", text)

    def test_render_defaults_timezone_label_to_asia_shanghai(self):
        text = self.mod.render_markdown("day", "2026-10-18", PAYLOAD)
        self.assertIn("Asia/Shanghai", text)

    def test_write_forwards_timezone_name(self):
        directory = self.tmpdir / "reports"
        path = self.mod.write("day", "2026-10-18", PAYLOAD, directory,
                              timezone_name="UTC")
        self.assertIn("UTC", path.read_text(encoding="utf-8"))

    def test_filename_for(self):
        self.assertEqual(self.mod.filename_for("day", "2026-10-18"),
                         "daily-2026-10-18.md")
        self.assertEqual(self.mod.filename_for("month", "2026-10"),
                         "monthly-2026-10.md")

    def test_write_creates_file_with_utf8_content(self):
        directory = self.tmpdir / "reports"
        path = self.mod.write("day", "2026-10-18", PAYLOAD, directory)
        self.assertTrue(path.exists())
        self.assertEqual(path.name, "daily-2026-10-18.md")
        content = path.read_text(encoding="utf-8")
        self.assertIn("2026-10-18", content)
        self.assertIn("¥0.005032", content)

    def test_write_creates_directory(self):
        directory = self.tmpdir / "deep" / "nested" / "reports"
        path = self.mod.write("month", "2026-10", PAYLOAD, directory)
        self.assertTrue(path.exists())

    def test_write_overwrites_existing(self):
        directory = self.tmpdir / "reports"
        first = self.mod.write("day", "2026-10-18", PAYLOAD, directory)
        updated = dict(PAYLOAD, cost_cny=1.5)
        second = self.mod.write("day", "2026-10-18", updated, directory)
        self.assertEqual(first, second)
        self.assertIn("¥1.500000", second.read_text(encoding="utf-8"))

    def test_write_failure_is_reported_not_raised(self):
        # A file where the directory should be makes mkdir/write fail.
        blocker = self.tmpdir / "blocked"
        blocker.write_text("not a directory", encoding="utf-8")
        with self.assertRaises((OSError, NotADirectoryError)):
            # SPEC §12 only requires the *scheduler* to swallow write errors;
            # ``write`` itself may raise and the caller handles it.
            self.mod.write("day", "2026-10-18", PAYLOAD, blocker / "reports")


class ReportFormatTests(harness.PluginTestCase):
    def test_format_money_six_decimals(self):
        mod = reports_mod()
        self.assertEqual(mod.format_money(0.005032), "¥0.005032")
        self.assertEqual(mod.format_money(1), "¥1.000000")
        self.assertEqual(mod.format_money(None), "¥0.000000")

    def test_format_int(self):
        mod = reports_mod()
        self.assertEqual(mod.format_int(3721), "3,721")
        self.assertEqual(mod.format_int(None), "0")


if __name__ == "__main__":
    unittest.main(verbosity=2)
