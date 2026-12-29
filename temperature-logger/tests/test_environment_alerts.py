import sys
import tomllib
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR / "src"))

from environment_alerts import (  # noqa: E402
    AlertSettings,
    BoundaryMonitor,
    BoundaryRateLimiter,
    Crossing,
    EnvironmentAlert,
    EnvironmentDetector,
    discomfort_index,
)
from notifications import (  # noqa: E402
    STATUS_ID,
    NotificationPriorities,
    Reading,
    create_worker,
    environment_notice,
)


def monitor(**kwargs):
    return BoundaryMonitor(
        "temperature", AlertSettings(**kwargs), -40, 80,
        max_gap_seconds=180,
    )


def reading(t, h=60):
    return Reading(0, t, h)


def crossing(metric, rising, boundaries, value=25.6):
    return Crossing(metric, rising, value, tuple(boundaries), limit=3)


class BoundaryMonitorTests(unittest.TestCase):
    def test_twenty_degree_drop_depends_on_confirmed_baseline(self):
        # A brief 20.5°C excursion must not establish a new upper band.
        temperatures = [20.4, 20.5, 20.4, 20.5, 20.4, 20.0,
                        18.7, 17.8, 17.3, 17.0, 16.8, 16.7, 16.6]
        for baseline in (19.8, 20.4):
            with self.subTest(baseline=baseline), patch("builtins.print") as log:
                tracker = monitor()
                tracker.observe(baseline, 0)
                changes = []
                for i, value in enumerate(temperatures, 1):
                    changes.extend(tracker.observe(value, i * 60))
                messages = "\n".join(call.args[0] for call in log.call_args_list)
                self.assertIn(f"baseline temperature value={baseline}", messages)
                if baseline < 20:
                    self.assertEqual(changes, [])
                    self.assertIn("pending temperature direction=up boundaries=20", messages)
                    self.assertIn("cancelled temperature direction=up boundaries=20", messages)
                else:
                    self.assertEqual(changes, [crossing("temperature", False, (20,), 16.7)])
                    self.assertIn("pending temperature direction=down boundaries=20", messages)

    def test_initial_baseline_hysteresis_and_duration(self):
        tracker = monitor()
        self.assertEqual(tracker.observe(24, 0), ())
        # Within the deadband: no candidate.
        self.assertEqual(tracker.observe(25.4, 60), ())
        for now in (120, 180, 240, 300, 360):
            self.assertEqual(tracker.observe(25.5, now), ())
        changes = tracker.observe(25.6, 420)
        self.assertEqual(changes, (crossing("temperature", True, (25,)),))
        # No repeated alert in the same temperature band.
        self.assertEqual(tracker.observe(26, 480), ())
        self.assertEqual(tracker.observe(24.6, 540), ())
        for now in (600, 660, 720, 780, 840):
            self.assertEqual(tracker.observe(24.5, now), ())
        changes = tracker.observe(24.4, 900)
        self.assertEqual(changes, (crossing("temperature", False, (25,), 24.4),))

    def test_brief_excursion_resets_duration(self):
        tracker = monitor()
        tracker.observe(24, 0)
        for now in (60, 120, 180):
            self.assertEqual(tracker.observe(26, now), ())
        tracker.observe(25.3, 240)
        for now in (300, 360, 420, 480, 540):
            self.assertEqual(tracker.observe(26, now), ())
        self.assertEqual(len(tracker.observe(26, 600)), 1)

    def test_measurement_failure_and_gap_reset_duration(self):
        for interruption in ("failure", "gap"):
            with self.subTest(interruption=interruption):
                tracker = monitor()
                tracker.observe(24, 0)
                for now in (60, 120, 180):
                    tracker.observe(26, now)
                if interruption == "failure":
                    tracker.observe(None, 240)
                # A failure resets even without a long gap; a long gap resets without failure.
                start = 300 if interruption == "failure" else 360
                for now in range(start, start + 300, 60):
                    self.assertEqual(tracker.observe(26, now), ())
                self.assertEqual(len(tracker.observe(26, start + 300)), 1)

    def test_multiple_boundaries_and_negative_temperature(self):
        tracker = monitor(duration_seconds=0)
        self.assertEqual(tracker.observe(-1.0, 0), ())
        changes = tracker.observe(11, 60)
        self.assertEqual(changes, (crossing("temperature", True, (0, 5, 10), 11),))
        changes = tracker.observe(-6, 120)
        self.assertEqual(changes, (crossing("temperature", False, (-5, 0, 5, 10), -6),))

    def test_each_boundary_has_independent_dwell(self):
        tracker = monitor()
        tracker.observe(24, 0)
        for now in (60, 120, 180):
            tracker.observe(26, now)
        for now in (240, 300):
            tracker.observe(31, now)
        self.assertEqual(
            tracker.observe(31, 360), (crossing("temperature", True, (25,), 31),)
        )
        self.assertEqual(tracker.observe(31, 420), ())
        self.assertEqual(tracker.observe(31, 480), ())
        self.assertEqual(
            tracker.observe(31, 540), (crossing("temperature", True, (30,), 31),)
        )

    def test_zero_hysteresis_does_not_oscillate_at_equality(self):
        tracker = monitor(hysteresis=0, duration_seconds=0)
        tracker.observe(24, 0)
        self.assertTrue(tracker.observe(25, 60)[0].rising)
        self.assertEqual(tracker.observe(25, 120), ())
        self.assertFalse(tracker.observe(24.99, 180)[0].rising)

    def test_discomfort_matches_frontend_and_only_notifies_rises(self):
        self.assertAlmostEqual(discomfort_index(25, 60), 72.82, places=8)
        tracker = BoundaryMonitor(
            "discomfort",
            AlertSettings(hysteresis=1, min_threshold=70, duration_seconds=0),
            -40, 176, 180, upward_only=True,
        )
        tracker.observe(63, 0)
        self.assertEqual(tracker.observe(69, 60), ())
        self.assertEqual(tracker.observe(70.9, 120), ())
        self.assertEqual(tracker.observe(71, 180)[0].boundaries, (70,))
        self.assertEqual(tracker.observe(76, 240)[0].boundaries, (75,))
        self.assertEqual(tracker.observe(74, 300), ())  # silent re-arm
        self.assertEqual(tracker.observe(76, 360)[0].boundaries, (75,))


class BoundaryRateLimitTests(unittest.TestCase):
    def test_per_boundary_shared_directions_and_rolling_hour(self):
        limiter = BoundaryRateLimiter()
        for now, direction in ((0, True), (30, False), (60, True)):
            alert = EnvironmentAlert((crossing("temperature", direction, (25,)),))
            self.assertEqual(limiter.admit(alert, now), alert)
        limited = EnvironmentAlert((crossing("temperature", False, (25, 30)),))
        self.assertEqual(limiter.admit(limited, 3599).crossings[0].boundaries, (30,))
        self.assertIsNone(limiter.admit(
            EnvironmentAlert((crossing("temperature", False, (25,)),)), 3599
        ))
        # The first send expires exactly one hour later.
        self.assertEqual(limiter.admit(limited, 3600).crossings[0].boundaries, (25, 30))
        self.assertIsNone(limiter.admit(
            EnvironmentAlert((crossing("temperature", True, (25,)),)), 3601
        ))
        self.assertIsNotNone(limiter.admit(
            EnvironmentAlert((crossing("discomfort", True, (25,)),)), 3601
        ))

    def test_multiple_boundaries_count_and_suppress_individually(self):
        limiter = BoundaryRateLimiter()
        both = EnvironmentAlert((crossing("temperature", True, (20, 25)),))
        for now in range(3):
            self.assertEqual(limiter.admit(both, now), both)
        mixed = EnvironmentAlert((
            crossing("temperature", False, (15, 20, 25)),
            crossing("discomfort", True, (75,), 76.2),
        ))
        admitted = limiter.admit(mixed, 3)
        self.assertEqual(admitted.crossings[0].boundaries, (15,))
        self.assertEqual(admitted.crossings[1].boundaries, (75,))


class EnvironmentIntegrationTests(unittest.TestCase):
    def test_config_defaults_and_independent_disabling(self):
        config = tomllib.loads((PROJECT_DIR / "config.toml").read_text())["notification"]
        defaults = EnvironmentDetector.from_config({}, 60)
        configured = EnvironmentDetector.from_config(config, 60)
        self.assertEqual(configured.temperature.settings, defaults.temperature.settings)
        self.assertEqual(configured.discomfort.settings, defaults.discomfort.settings)
        self.assertEqual(defaults.discomfort.settings.min_threshold, 70)
        with patch("builtins.print") as log:
            detector = EnvironmentDetector.from_config({
                "temperature_alert": {"step": 0},
                "discomfort_alert": {"duration_seconds": 10},
            }, 60)
        self.assertIsNone(detector.temperature)
        self.assertIsNotNone(detector.discomfort)
        self.assertEqual(log.call_count, 1)
        detector = EnvironmentDetector.from_config({
            "temperature_alert": {"enabled": False},
            "discomfort_alert": {"enabled": False},
        }, 60)
        self.assertIsNone(detector.observe(reading(30), 0))

    def test_same_observation_combined_and_priority(self):
        detector = EnvironmentDetector.from_config({
            "temperature_alert": {"duration_seconds": 0},
            "discomfort_alert": {"duration_seconds": 0},
        }, 60)
        self.assertIsNone(detector.observe(reading(24), 0))
        alert = detector.observe(reading(27, 80), 60)
        self.assertEqual([c.metric for c in alert.crossings], ["temperature", "discomfort"])
        notice = environment_notice(
            alert, NotificationPriorities(temperature_alert="low", discomfort_alert="high")
        )
        self.assertIn("📈 27.0°C", notice.title)
        self.assertIn("📈 不快指数", notice.title)
        self.assertIn("気温境界：25°C", notice.body)
        self.assertIn("不快指数境界：75", notice.body)
        self.assertEqual(notice.priority, "high")
        self.assertNotEqual(notice.sequence_id, STATUS_ID)
        self.assertTrue(notice.retry)
        self.assertNotEqual(notice.sequence_id, environment_notice(
            alert, NotificationPriorities()
        ).sequence_id)

    def test_discomfort_can_rise_from_humidity_alone(self):
        detector = EnvironmentDetector.from_config({
            "temperature_alert": {"duration_seconds": 0},
            "discomfort_alert": {"duration_seconds": 300},
        }, 60)
        self.assertIsNone(detector.observe(reading(27, 40), 0))
        for now in (60, 120, 180, 240, 300):
            self.assertIsNone(detector.observe(reading(27, 80), now))
        alert = detector.observe(reading(27, 80), 360)
        self.assertEqual(len(alert.crossings), 1)
        self.assertEqual(alert.crossings[0].metric, "discomfort")
        self.assertEqual(alert.crossings[0].boundaries, (75,))

    def test_temperature_only_and_discomfort_only_titles(self):
        priorities = NotificationPriorities()
        cases = (
            (crossing("temperature", True, (25,)), "📈 気温上昇　25.6°C"),
            (crossing("temperature", False, (20,), 19.3), "📉 気温下降　19.3°C"),
            (crossing("discomfort", True, (75,), 76.2), "📈 不快指数　76.2"),
        )
        for event, expected in cases:
            with self.subTest(event=event):
                notice = environment_notice(EnvironmentAlert((event,)), priorities)
                self.assertEqual(notice.title, expected)

    def test_measurement_enqueues_once_and_publisher_limits_without_http_in_observe(self):
        worker = create_worker({
            "temperature_alert": {"duration_seconds": 0},
            "discomfort_alert": {"enabled": False},
            "priority": {"temperature_alert": "min"},
        }, 60, environ={
            "NTFY_URL": "http://ntfy.invalid/raspi-zero",
            "NTFY_TOKEN": "test-token",
        })
        worker.client = Mock()
        for now, t in ((0, 24), (60, 26), (120, 24), (180, 26), (240, 24)):
            with patch("notifications.time.monotonic", return_value=now):
                worker.observe(True, True, reading(t))
        self.assertEqual(worker.events.qsize(), 4)
        worker.client.publish.assert_not_called()
        for now in (60, 120, 180, 240):
            with patch("notifications.time.monotonic", return_value=now):
                worker._publish_event(worker.events.get_nowait())
        notices = [call.args[0] for call in worker.client.publish.call_args_list]
        self.assertEqual(len(notices), 3)
        self.assertTrue(all(n.priority == "min" and n.retry for n in notices))
        self.assertEqual(len({n.sequence_id for n in notices}), 3)

        # The fourth suppressed transition still changed the detector's state.
        with patch("notifications.time.monotonic", return_value=3660):
            worker.observe(True, True, reading(26))
            worker._publish_event(worker.events.get_nowait())
        self.assertEqual(worker.client.publish.call_count, 4)
        self.assertIn("気温上昇", worker.client.publish.call_args.args[0].title)

    def test_publisher_uses_configured_priority_and_click_header(self):
        worker = create_worker({
            "temperature_alert": {"duration_seconds": 0},
            "discomfort_alert": {"enabled": False},
            "priority": {"temperature_alert": "high"},
        }, 60, environ={
            "NTFY_URL": "http://ntfy.invalid/raspi-zero",
            "NTFY_TOKEN": "test-token",
        })
        with patch("notifications.time.monotonic", return_value=0):
            worker.observe(True, True, reading(24))
            worker.observe(True, True, reading(26))
        with (
            patch("notifications.time.time", return_value=0),
            patch("notifications.time.monotonic", return_value=60),
            patch.object(worker.wake, "wait", side_effect=StopIteration),
            patch.object(worker.client.opener, "open") as send,
        ):
            with self.assertRaises(StopIteration):
                worker._run()
        self.assertEqual(send.call_count, 3)  # startup, status and crossing
        request = send.call_args.args[0]
        self.assertEqual(request.get_header("Priority"), "high")
        self.assertEqual(request.get_header("Click"), "https://temp.pwll.dev")
        self.assertNotEqual(request.get_header("Sequence-id"), STATUS_ID)
        self.assertEqual(request.data.decode(), "気温境界：25°C")

    def test_retries_reuse_sequence_id_and_count_as_one_logical_notification(self):
        worker = create_worker({}, 60, environ={
            "NTFY_URL": "http://ntfy.invalid/raspi-zero",
            "NTFY_TOKEN": "test-token",
        })
        worker.client = Mock()
        worker.client.publish.side_effect = [OSError("offline"), None, None, None]
        alert = EnvironmentAlert((crossing("temperature", True, (25,)),))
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
        self.assertIn("ntfy: suppressed temperature direction=up boundaries=25", messages[-1])
        self.assertIn("attempt=2", messages[1])
        self.assertNotIn("test-token", "\n".join(messages))
        self.assertNotIn("offline", "\n".join(messages))

    def test_logs_detected_and_partially_suppressed_alert(self):
        worker = create_worker({
            "temperature_alert": {"duration_seconds": 0, "max_per_boundary_per_hour": 1},
            "discomfort_alert": {"enabled": False},
        }, 60, environ={
            "NTFY_URL": "http://ntfy.invalid/raspi-zero", "NTFY_TOKEN": "test-token",
        })
        worker.client = Mock()
        with patch("builtins.print") as log:
            for now, value in enumerate((24, 26, 24, 31)):
                with patch("notifications.time.monotonic", return_value=now * 60):
                    worker.observe(True, True, reading(value))
                    while not worker.events.empty():
                        worker._publish_event(worker.events.get_nowait())
        messages = "\n".join(call.args[0] for call in log.call_args_list)
        self.assertIn("detected alert temperature direction=up boundaries=25,30", messages)
        self.assertIn("suppressed temperature direction=up boundaries=25 ", messages)
        self.assertIn("sent alert temperature direction=up boundaries=30 ", messages)
        self.assertEqual(worker.client.publish.call_count, 2)


if __name__ == "__main__":
    unittest.main()
