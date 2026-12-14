"""TurnTracker accumulation / reset tests (SPEC §7)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402


def tracker_mod():
    return harness.module("tracker")


def usage(**kwargs):
    return harness.module("pricing").Usage(**kwargs)


class TurnTrackerTests(harness.PluginTestCase):
    def setUp(self):
        super().setUp()
        self.mod = tracker_mod()
        self.tracker = self.mod.TurnTracker()

    def test_empty_tracker_has_no_current(self):
        self.assertIsNone(self.tracker.current("missing"))

    def test_start_turn_creates_empty_bucket(self):
        bucket = self.tracker.start_turn("s1", "t1")
        self.assertEqual(bucket.session_id, "s1")
        self.assertEqual(bucket.turn_id, "t1")
        self.assertEqual(bucket.requests, 0)
        self.assertFalse(bucket.priced)
        self.assertEqual(bucket.usage.summed_total(), 0)
        self.assertIs(self.tracker.current("s1"), bucket)

    def test_add_accumulates_tokens_and_cost(self):
        self.tracker.start_turn("s1", "t1")
        self.tracker.add("s1", "t1", "deepseek-v4.1-flash",
                         usage(input_uncached=100, cache_read=50, output=10),
                         0.5, "off_peak", True)
        self.tracker.add("s1", "t1", "deepseek-v4.1-flash",
                         usage(input_uncached=200, output=20), 0.25, "off_peak", True)
        bucket = self.tracker.current("s1")
        self.assertEqual(bucket.requests, 2)
        self.assertEqual(bucket.usage.input_uncached, 300)
        self.assertEqual(bucket.usage.cache_read, 50)
        self.assertEqual(bucket.usage.output, 30)
        self.assertAlmostEqual(bucket.cost_cny, 0.75)
        self.assertTrue(bucket.priced)
        self.assertEqual(bucket.unpriced_requests, 0)

    def test_add_tracks_tiers_models_and_started_at(self):
        self.tracker.start_turn("s1", "t1")
        self.tracker.add("s1", "t1", "model-a", usage(input_uncached=1), 0.1,
                         "peak", True, started_at="2026-10-18T04:00:00+00:00")
        self.tracker.add("s1", "t1", "model-b", usage(input_uncached=1), 0.1,
                         "off_peak", True, started_at="2026-10-18T05:00:00+00:00")
        bucket = self.tracker.current("s1")
        self.assertEqual(bucket.tiers, {"peak", "off_peak"})
        self.assertEqual(bucket.models, {"model-a", "model-b"})
        # started_at is the *first* add's timestamp, not the last.
        self.assertEqual(bucket.started_at, "2026-10-18T04:00:00+00:00")

    def test_unpriced_add_counts_unpriced(self):
        self.tracker.start_turn("s1", "t1")
        self.tracker.add("s1", "t1", "unknown", usage(input_uncached=5), None,
                         "peak", False)
        bucket = self.tracker.current("s1")
        self.assertEqual(bucket.unpriced_requests, 1)
        self.assertAlmostEqual(bucket.cost_cny, 0.0)
        self.assertFalse(bucket.priced)

    def test_mixed_priced_and_unpriced(self):
        self.tracker.start_turn("s1", "t1")
        self.tracker.add("s1", "t1", "model-a", usage(input_uncached=5), 0.01,
                         "peak", True)
        self.tracker.add("s1", "t1", "unknown", usage(input_uncached=5), None,
                         "peak", False)
        bucket = self.tracker.current("s1")
        self.assertTrue(bucket.priced)
        self.assertEqual(bucket.unpriced_requests, 1)
        self.assertAlmostEqual(bucket.cost_cny, 0.01)

    def test_breakdown_accumulates(self):
        self.tracker.start_turn("s1", "t1")
        self.tracker.add("s1", "t1", "m", usage(input_uncached=1), 0.1, "peak", True,
                         breakdown={"input": 0.02, "cache_read": 0.01,
                                    "cache_write": 0.0, "output": 0.07})
        self.tracker.add("s1", "t1", "m", usage(input_uncached=1), 0.1, "peak", True,
                         breakdown={"input": 0.03, "cache_read": 0.0,
                                    "cache_write": 0.0, "output": 0.07})
        bucket = self.tracker.current("s1")
        self.assertAlmostEqual(bucket.cost_breakdown["input"], 0.05)
        self.assertAlmostEqual(bucket.cost_breakdown["cache_read"], 0.01)
        self.assertAlmostEqual(bucket.cost_breakdown["output"], 0.14)
        self.assertIn("cache_write", bucket.cost_breakdown)

    def test_start_turn_resets_previous_bucket(self):
        self.tracker.start_turn("s1", "t1")
        self.tracker.add("s1", "t1", "m", usage(input_uncached=100), 1.0, "peak", True)
        self.tracker.start_turn("s1", "t2")
        bucket = self.tracker.current("s1")
        self.assertEqual(bucket.turn_id, "t2")
        self.assertEqual(bucket.requests, 0)
        self.assertEqual(bucket.usage.summed_total(), 0)
        self.assertAlmostEqual(bucket.cost_cny, 0.0)

    def test_add_without_start_turn_autocreates_bucket(self):
        # oneshot / post_api_request before pre_llm_call
        self.tracker.add("oneshot", "t9", "m", usage(input_uncached=3), 0.01,
                         "peak", True)
        bucket = self.tracker.current("oneshot")
        self.assertIsNotNone(bucket)
        self.assertEqual(bucket.turn_id, "t9")
        self.assertEqual(bucket.requests, 1)

    def test_add_without_any_turn_id(self):
        self.tracker.add("s2", "", "m", usage(input_uncached=3), 0.01, "peak", True)
        bucket = self.tracker.current("s2")
        self.assertIsNotNone(bucket)
        self.assertEqual(bucket.turn_id, "")
        self.assertEqual(bucket.requests, 1)

    def test_add_fills_turn_id_when_bucket_created_by_start_with_blank(self):
        self.tracker.start_turn("s3", "")
        self.tracker.add("s3", "real-turn", "m", usage(input_uncached=1), 0.01,
                         "peak", True)
        self.assertEqual(self.tracker.current("s3").turn_id, "real-turn")

    def test_sessions_are_independent(self):
        self.tracker.start_turn("a", "t1")
        self.tracker.start_turn("b", "t1")
        self.tracker.add("a", "t1", "m", usage(input_uncached=10), 0.1, "peak", True)
        self.assertEqual(self.tracker.current("a").requests, 1)
        self.assertEqual(self.tracker.current("b").requests, 0)
        self.assertIsNot(self.tracker.current("a"), self.tracker.current("b"))

    def test_finish_removes_bucket(self):
        self.tracker.start_turn("s1", "t1")
        self.tracker.add("s1", "t1", "m", usage(input_uncached=1), 0.1, "peak", True)
        self.tracker.finish("s1")
        self.assertIsNone(self.tracker.current("s1"))

    def test_finish_unknown_session_is_noop(self):
        self.tracker.finish("never-seen")
        self.assertIsNone(self.tracker.current("never-seen"))

    def test_note_session_records_mapping(self):
        self.tracker.note_session("s1", "turn-7")
        bucket = self.tracker.current("s1")
        self.assertIsNotNone(bucket)
        self.assertEqual(bucket.turn_id, "turn-7")
        self.assertEqual(bucket.requests, 0)

    def test_bucket_to_dict_shape(self):
        self.tracker.start_turn("s1", "t1")
        self.tracker.add("s1", "t1", "m", usage(input_uncached=1), 0.1, "peak", True,
                         breakdown={"input": 0.1})
        data = self.tracker.current("s1").to_dict()
        for key in ("session_id", "turn_id", "usage", "cost_cny", "priced", "tiers",
                    "models", "requests", "unpriced_requests", "started_at"):
            self.assertIn(key, data)
        self.assertIn("cost_breakdown", data)


class TrackerThreadSafetySmokeTest(harness.PluginTestCase):
    """Concurrent adds must not lose updates (hooks may run on worker threads)."""

    def test_concurrent_adds(self):
        import threading

        tracker = tracker_mod().TurnTracker()
        tracker.start_turn("s", "t")
        Usage = harness.module("pricing").Usage

        def worker():
            for _ in range(50):
                tracker.add("s", "t", "m", Usage(input_uncached=1), 0.001,
                            "peak", True)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        bucket = tracker.current("s")
        self.assertEqual(bucket.requests, 400)
        self.assertEqual(bucket.usage.input_uncached, 400)


class TrackerWithPluginTests(harness.PluginTestCase):
    """``post_api_request`` -> tracker integration belongs to the plugin tests,
    but a direct add sequence must match the footer rendering contract."""

    def test_plugin_add_builds_breakdown_for_detailed_footer(self):
        plugin = self.make_plugin({"footer": {"style": "detailed"}})
        plugin.tracker.start_turn("s", "t")
        plugin.on_post_api_request(
            **harness.post_api_payload(
                session_id="s",
                turn_id="t",
                usage=harness.deepseek_usage(hit=1000, miss=234, completion=567),
                started_at="2026-10-18T15:00:00+00:00",  # 23:00 CST -> off peak
            )
        )
        bucket = plugin.tracker.current("s")
        self.assertEqual(bucket.requests, 1)
        self.assertAlmostEqual(bucket.cost_breakdown["input"], 234 * 1.0 / 1e6)
        self.assertAlmostEqual(bucket.cost_breakdown["cache_read"], 1000 * 0.1 / 1e6)
        self.assertAlmostEqual(bucket.cost_breakdown["output"], 567 * 4.0 / 1e6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
