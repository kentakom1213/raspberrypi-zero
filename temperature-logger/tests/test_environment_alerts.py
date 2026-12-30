import sys
import tomllib
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR / "src"))

from environment_alerts import (  # noqa: E402
    AlertSettings,
    Change,
    ChangeRateLimiter,
    EnvironmentAlert,
    EnvironmentDetector,
    WindowMonitor,
    discomfort_index,
)
from notifications import (  # noqa: E402
    STATUS_ID,
    NotificationPriorities,
    Reading,
    create_worker,
    environment_notice,
)


ENV = {"NTFY_URL": "http://ntfy.invalid/raspi-zero", "NTFY_TOKEN": "test-token"}


def monitor(**kwargs):
    return WindowMonitor("temperature", AlertSettings(**kwargs), 60)


def reading(t, h=60):
    return Reading(0, t, h)


def change(metric="temperature", rising=True, limit=3):
    previous, recent = (20, 24) if rising else (24, 20)
    if metric == "discomfort":
        previous, recent = 65, 71
    return Change(metric, recent, previous, recent, limit)


def feed(tracker, values, start=0):
    return [
        event for i, value in enumerate(values)
        for event in tracker.observe(value, start + i * 60)
    ]


class WindowMonitorTests(unittest.TestCase):
    def test_no_alert_before_full_two_windows_and_exact_boundary(self):
        tracker = monitor()
        # At t=600 the windows are (0, 300] and (300, 600].
        # The value at t=0 is coverage evidence only, not part of a median.
        for i, t in enumerate([100] + [20] * 5 + [23] * 4):
            self.assertEqual(tracker.observe(t, i * 60), ())
        self.assertEqual(tracker.observe(23, 600), (Change("temperature", 23, 20, 23, 3),))
        self.assertEqual(len(tracker.samples), 11)

    def test_step_latches_once_and_rearms_after_clear(self):
        tracker = monitor()
        events = feed(tracker, [20] * 11 + [24] * 12)
        self.assertEqual(events, [Change("temperature", 24, 20, 24, 3)])
        events = feed(tracker, [20] * 12 + [24] * 12, start=23 * 60)
        self.assertEqual([c.rising for c in events], [False, True])

    def test_slow_four_degree_drop_independent_of_starting_temperature(self):
        for baseline in (19.8, 21.0):
            with self.subTest(baseline=baseline):
                tracker = monitor()
                values = [baseline] + [20.4] * 12 + [20.0, 18.7, 17.8, 17.3,
                                                       17.0, 16.8, 16.7, 16.6]
                events = feed(tracker, values)
                self.assertEqual(len(events), 1)
                self.assertFalse(events[0].rising)
                self.assertAlmostEqual(events[0].delta, -3.1)
                self.assertEqual(events[0].previous_median, 20.4)
                self.assertEqual(events[0].recent_median, 17.3)

    def test_small_fixed_boundary_crossing_does_not_alert(self):
        self.assertEqual(feed(monitor(), [19.8] * 11 + [20.4] * 12), [])

    def test_one_sample_outlier_does_not_alert(self):
        self.assertEqual(feed(monitor(), [20] * 11 + [40] + [20] * 12), [])

    def test_threshold_inclusive_despite_float_roundoff(self):
        events = feed(monitor(), [20.4] * 11 + [17.4] * 12)
        self.assertEqual(len(events), 1)
        self.assertAlmostEqual(events[0].delta, -3.0)

    def test_irregular_sample_times_use_time_not_count(self):
        tracker = monitor()
        samples = [(0, 20), (64, 20), (120, 20), (184, 20), (239, 20),
                   (304, 20), (363, 24), (419, 24), (483, 24), (540, 24)]
        for now, value in samples:
            self.assertEqual(tracker.observe(value, now), ())
        self.assertEqual(tracker.observe(24, 603), (Change("temperature", 24, 20, 24, 3),))
        self.assertEqual(tracker.observe(24, 661), ())
        self.assertLessEqual(len(tracker.samples), 12)

    def test_failure_or_gap_requires_fresh_full_windows(self):
        for failure in (True, False):
            with self.subTest(failure=failure), patch("builtins.print") as log:
                tracker = monitor()
                feed(tracker, [20] * 11)
                if failure:
                    tracker.observe(None, 660)
                # From 600 to 720 there is a two-interval gap.
                start = 720
                self.assertEqual(feed(tracker, [24] * 10, start), [])
                self.assertEqual(tracker.observe(24, start + 600), ())
                self.assertEqual(tracker.observe(24, start + 660), ())
                messages = "\n".join(call.args[0] for call in log.call_args_list)
                self.assertIn("window reset temperature reason=measurement_gap", messages)
                self.assertEqual(messages.count("window ready temperature"), 2)

    def test_temperature_trend_warmup_and_tolerates_missing_samples(self):
        detector = EnvironmentDetector.from_config({"discomfort_alert": {"enabled": False}}, 60)
        for i in range(30):
            detector.observe(None if i in (3, 20) else reading(20 if i <= 15 else 22), i * 60)
            self.assertIsNone(detector.temperature_delta)
        self.assertIsNone(detector.observe(reading(22), 1800))
        self.assertEqual(detector.temperature_delta, 2)
        detector.observe(None, 1860)
        self.assertIsNone(detector.temperature_delta)

    def test_temperature_hysteresis_prevents_repeated_events(self):
        tracker = monitor(window_seconds=900, min_samples=10, rearm_threshold=1)
        # Consecutive ramps produce median differences of 4.5, 2, then 4.5.
        # The slower ramp never enters the neutral band, so it cannot rearm.
        first = [20 + i * 0.3 for i in range(31)]
        self.assertEqual(len(feed(tracker, first)), 1)
        slower = [first[-1] + i * (2 / 15) for i in range(1, 31)]
        self.assertEqual(feed(tracker, slower, start=31 * 60), [])
        self.assertAlmostEqual(tracker.latest_change.delta, 2)
        self.assertEqual(tracker.active, "up")
        faster = [slower[-1] + i * 0.3 for i in range(1, 31)]
        self.assertEqual(feed(tracker, faster, start=61 * 60), [])
        self.assertAlmostEqual(tracker.latest_change.delta, 4.5)
        self.assertEqual(feed(tracker, [faster[-1]] * 31, start=91 * 60), [])
        self.assertIsNone(tracker.active)
        events = feed(tracker, [faster[-1] - 4] * 16, start=122 * 60)
        self.assertEqual(len(events), 1)
        self.assertFalse(events[0].rising)

    def test_temperature_trend_is_available_when_alert_is_disabled(self):
        detector = EnvironmentDetector.from_config({
            "temperature_alert": {"enabled": False},
            "discomfort_alert": {"enabled": False},
        }, 60)
        for i in range(31):
            self.assertIsNone(detector.observe(reading(20 if i <= 15 else 24), i * 60))
        self.assertEqual(detector.temperature_delta, 4)

    def test_memory_is_bounded_after_many_samples(self):
        tracker = monitor()
        self.assertEqual(feed(tracker, [20] * 1000), [])
        self.assertEqual(len(tracker.samples), 11)


class RateLimitTests(unittest.TestCase):
    def test_each_metric_and_direction_has_own_rolling_limit(self):
        limiter = ChangeRateLimiter()
        up = EnvironmentAlert((change(),))
        down = EnvironmentAlert((change(rising=False),))
        for now in (0, 60, 120):
            self.assertEqual(limiter.admit(up, now), up)
        self.assertIsNone(limiter.admit(up, 3599))
        self.assertEqual(limiter.admit(down, 3599), down)
        di = EnvironmentAlert((change("discomfort"),))
        self.assertEqual(limiter.admit(di, 3599), di)
        self.assertEqual(limiter.admit(up, 3600), up)
        self.assertIsNone(limiter.admit(up, 3601))

    def test_partial_suppression_of_combined_event(self):
        limiter = ChangeRateLimiter()
        temp, di = change(limit=1), change("discomfort")
        self.assertIsNotNone(limiter.admit(EnvironmentAlert((temp,)), 0))
        with patch("builtins.print") as log:
            self.assertEqual(
                limiter.admit(EnvironmentAlert((temp, di)), 60),
                EnvironmentAlert((di,)),
            )
        self.assertIn("suppressed temperature direction=up", str(log.call_args_list))
        self.assertNotIn("suppressed discomfort", str(log.call_args_list))


class EnvironmentIntegrationTests(unittest.TestCase):
    def test_config_defaults_and_disabled_metrics(self):
        config = tomllib.loads((PROJECT_DIR / "config.toml").read_text())["notification"]
        default = EnvironmentDetector.from_config({}, 60)
        configured = EnvironmentDetector.from_config(config, 60)
        self.assertEqual(default.temperature.settings, configured.temperature.settings)
        self.assertEqual(default.discomfort.settings, configured.discomfort.settings)
        self.assertEqual(default.temperature.settings.threshold, 3)
        self.assertEqual(default.discomfort.settings.threshold, 5)
        detector = EnvironmentDetector.from_config({
            "temperature_alert": {"enabled": False},
            "discomfort_alert": {"enabled": False},
        }, 60)
        self.assertIsNone(detector.observe(reading(30), 0))

    def test_settings_validation_is_independent(self):
        for invalid in ({"window_seconds": 60}, {"threshold": 0},
                        {"threshold": float("nan")}, {"max_per_hour": True}):
            with self.subTest(invalid=invalid), patch("builtins.print") as log:
                detector = EnvironmentDetector.from_config({
                    "temperature_alert": invalid, "discomfort_alert": {"threshold": 4},
                }, 60)
            self.assertIsNone(detector.temperature)
            self.assertEqual(detector.discomfort.settings.threshold, 4)
            self.assertIn("invalid notification.temperature_alert", str(log.call_args_list))

    def test_old_boundary_keys_are_ignored_with_warning(self):
        with patch("builtins.print") as log:
            detector = EnvironmentDetector.from_config({
                "temperature_alert": {"step": 5, "hysteresis": 0.5, "duration_seconds": 300},
                "discomfort_alert": {"min_threshold": 70, "max_per_boundary_per_hour": 3},
            }, 60)
        self.assertEqual(detector.temperature.settings, AlertSettings(
            window_seconds=900, rearm_threshold=1.0, min_samples=10
        ))
        self.assertEqual(detector.discomfort.settings, AlertSettings(threshold=5))
        self.assertEqual(log.call_count, 2)
        self.assertIn("obsolete notification.temperature_alert", str(log.call_args_list))

    def test_same_observation_combined_and_priority(self):
        detector = EnvironmentDetector.from_config({"temperature_alert": {"window_seconds": 300}}, 60)
        # At a constant humidity of 100%, a 4°C rise exceeds both thresholds.
        events = []
        for i, t in enumerate([20] * 11 + [24] * 12):
            event = detector.observe(reading(t, 100), i * 60)
            if event:
                events.append(event)
        self.assertEqual(len(events), 1)
        alert = events[0]
        self.assertEqual([c.metric for c in alert.changes], ["temperature", "discomfort"])
        notice = environment_notice(
            alert, NotificationPriorities(temperature_alert="low", discomfort_alert="high")
        )
        self.assertIn("📈 室温が急上昇しました", notice.title)
        self.assertIn("📈 不快指数", notice.title)
        self.assertIn("🍃 24.0°C　🌊 100.0%\n+4.0°C", notice.body)
        self.assertIn("不快指数中央値：", notice.body)
        self.assertEqual(notice.priority, "high")
        self.assertNotEqual(notice.sequence_id, STATUS_ID)
        self.assertTrue(notice.retry)
        self.assertNotEqual(notice.sequence_id, environment_notice(
            alert, NotificationPriorities()
        ).sequence_id)

    def test_discomfort_can_rise_from_humidity_alone_below_70(self):
        self.assertAlmostEqual(discomfort_index(25, 60), 72.82, places=8)
        detector = EnvironmentDetector.from_config({}, 60)
        events = []
        for i, h in enumerate([0] * 11 + [100] * 12 + [0] * 12 + [100] * 12):
            event = detector.observe(reading(20, h), i * 60)
            if event:
                events.extend(event.changes)
        self.assertEqual(len(events), 2)
        for c in events:
            self.assertEqual(c.metric, "discomfort")
            self.assertTrue(c.rising)
            self.assertGreaterEqual(c.delta, 5)
            self.assertLess(c.recent_median, 70)

    def test_temperature_notice_shows_current_value_and_median_delta(self):
        c = Change("temperature", 16.8, 20.4, 17.3, 3)
        notice = environment_notice(EnvironmentAlert((c,), 16.8, 48.2), NotificationPriorities())
        self.assertEqual(notice.title, "📉 室温が急低下しました")
        self.assertEqual(notice.body, "🌬️ 16.8°C　💧 48.2%\n−3.1°C")

    def test_partially_suppressed_combined_notice_uses_remaining_priority(self):
        worker = create_worker({
            "priority": {"temperature_alert": "high", "discomfort_alert": "low"},
        }, 60, environ=ENV)
        worker.client = Mock()
        temp, di = change(limit=1), change("discomfort")
        with patch("notifications.time.monotonic", return_value=60):
            worker._publish_event(EnvironmentAlert((temp,)))
            worker._publish_event(EnvironmentAlert((temp, di)))
        notice = worker.client.publish.call_args.args[0]
        self.assertEqual(notice.priority, "low")
        self.assertIn("不快指数", notice.title)
        self.assertNotIn("°C", notice.title)

    def test_publisher_uses_configured_priority_and_click_header(self):
        worker = create_worker({
            "temperature_alert": {"window_seconds": 300},
            "discomfort_alert": {"enabled": False},
            "priority": {"temperature_alert": "high"},
        }, 60, environ=ENV)
        for i, t in enumerate([20] * 11 + [24] * 12):
            with patch("notifications.time.monotonic", return_value=i * 60):
                worker.observe(True, True, reading(t))
        self.assertEqual(worker.events.qsize(), 1)
        with (
            patch("notifications.time.time", return_value=0),
            patch("notifications.time.monotonic", return_value=1380),
            patch.object(worker.wake, "wait", side_effect=StopIteration),
            patch.object(worker.client.opener, "open") as send,
        ):
            with self.assertRaises(StopIteration):
                worker._run()
        self.assertEqual(send.call_count, 3)  # startup, status and change
        request = send.call_args.args[0]
        self.assertEqual(request.get_header("Priority"), "high")
        self.assertEqual(request.get_header("Click"), "https://temp.pwll.dev")
        self.assertNotEqual(request.get_header("Sequence-id"), STATUS_ID)
        self.assertEqual(request.data.decode(), "🍃 24.0°C　💦 60.0%\n+4.0°C")

    def test_suppression_consumes_edge_and_does_not_defer(self):
        worker = create_worker({
            "temperature_alert": {"max_per_hour": 1, "window_seconds": 300},
            "discomfort_alert": {"enabled": False},
        }, 60, environ=ENV)
        worker.client = Mock()
        # Saturate the upward notification quota; downward events have their own quota.
        with patch("notifications.time.monotonic", return_value=0):
            worker._publish_event(EnvironmentAlert((change(limit=1),)))
        with patch("builtins.print") as log:
            # The second step occurs shortly before the rate limit expires.
            for i, t in enumerate([20] * 11 + [24] * 12, start=46):
                with patch("notifications.time.monotonic", return_value=i * 60):
                    worker.observe(True, True, reading(t))
                    while not worker.events.empty():
                        worker._publish_event(worker.events.get_nowait())
        self.assertEqual(worker.client.publish.call_count, 1)
        self.assertIn("suppressed temperature", str(log.call_args_list))

    def test_retry_reuses_sequence_id_and_counts_once(self):
        worker = create_worker({}, 60, environ=ENV)
        worker.client = Mock()
        worker.client.publish.side_effect = [OSError("private token"), None, None, None]
        alert = EnvironmentAlert((change(),))
        with patch("notifications.time.monotonic", return_value=60), patch(
            "notifications.time.sleep"
        ), patch("builtins.print") as log:
            for _ in range(4):
                worker._publish_event(alert)
        notices = [call.args[0] for call in worker.client.publish.call_args_list]
        self.assertEqual(len(notices), 4)
        self.assertEqual(notices[0].sequence_id, notices[1].sequence_id)
        self.assertEqual(len({n.sequence_id for n in notices}), 3)
        messages = [call.args[0] for call in log.call_args_list]
        self.assertEqual(sum(msg.startswith("ntfy: sent alert") for msg in messages), 3)
        self.assertIn("suppressed temperature direction=up", messages[-1])
        self.assertIn("attempt=2", messages[1])
        self.assertNotIn("private token", "\n".join(messages))
        self.assertNotIn("test-token", "\n".join(messages))


if __name__ == "__main__":
    unittest.main()
