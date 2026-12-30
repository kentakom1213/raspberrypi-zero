import base64
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR / "src"))

from notifications import (  # noqa: E402
    DEFAULT_CLICK,
    QUEUE_LIMIT,
    STATUS_ID,
    FailureMonitor,
    Notice,
    NotificationPriorities,
    NotificationWorker,
    NtfyClient,
    Reading,
    create_worker,
    humidity_emoji,
    next_report_at,
    periodic_notice,
    temperature_emoji,
)


def timestamp(value):
    return datetime.fromisoformat(value).timestamp()


NOW = timestamp("2026-01-01T12:30:00+09:00")
READING = Reading(int(NOW * 1000), 23.5, 52.4)
ENV = {"NTFY_URL": "http://ntfy.invalid/raspi-zero", "NTFY_TOKEN": "test-token"}


class NotificationTests(unittest.TestCase):
    def test_emoji_boundaries(self):
        for value, emoji in (
            (-40, "🥶"), (4.9, "🥶"), (5, "❄️"), (14.9, "❄️"),
            (15, "🌬️"), (19.9, "🌬️"), (20, "🍃"), (25.9, "🍃"),
            (26, "☀️"), (29.9, "☀️"), (30, "🥵"), (34.9, "🥵"),
            (35, "🔥"), (80, "🔥"),
        ):
            with self.subTest(value=value):
                self.assertEqual(temperature_emoji(value), emoji)
        for value, emoji in (
            (0, "🐪"), (29.9, "🐪"), (30, "🌵"), (39.9, "🌵"),
            (40, "💧"), (59.9, "💧"), (60, "💦"), (79.9, "💦"),
            (80, "🌊"), (100, "🌊"),
        ):
            with self.subTest(value=value):
                self.assertEqual(humidity_emoji(value), emoji)

    def test_periodic_status_and_stale_values(self):
        notice = periodic_notice(READING, True, NOW, 180)
        self.assertEqual(notice.title, "🍃 23.5°C　💧 52.4%")
        self.assertEqual(notice.body, "12:30")
        self.assertEqual(notice.priority, "low")
        self.assertEqual(notice.sequence_id, STATUS_ID)
        for reading, latest_ok, now in (
            (None, False, NOW), (READING, False, NOW),
            (READING, True, NOW + 180), (READING, True, NOW - 1),
        ):
            with self.subTest(reading=reading, latest_ok=latest_ok, now=now):
                stale = periodic_notice(reading, latest_ok, now, 180)
                self.assertEqual(stale.title, "⚠️ 温湿度を取得できません")
                self.assertEqual(stale.sequence_id, STATUS_ID)
                if reading is not None:
                    self.assertIn("最終正常測定: 01/01 12:30", stale.body)

    def test_periodic_trend_format_and_stale_suppression(self):
        for delta, expected in (
            (-1.2, "📉 −1.2°C"), (1.2, "📈 +1.2°C"),
            (0.1, "➡️ +0.1°C"), (-0.5, "📉 −0.5°C"),
            (0.5, "📈 +0.5°C"), (-0.01, "➡️ +0.0°C"),
        ):
            with self.subTest(delta=delta):
                notice = periodic_notice(READING, True, NOW, 180, delta=delta)
                self.assertEqual(notice.body, expected)
                self.assertEqual(notice.title, READING.title)
                self.assertEqual(notice.sequence_id, STATUS_ID)
        self.assertNotIn("📉", periodic_notice(
            READING, False, NOW, 180, delta=-1.2
        ).body)

    def test_worker_periodic_uses_same_temperature_medians(self):
        worker = create_worker({"discomfort_alert": {"enabled": False}}, 60, environ=ENV)
        for i in range(31):
            sample = Reading(int((NOW - (30 - i) * 60) * 1000),
                             20 if i <= 15 else 21.2, 52.4)
            with patch("notifications.time.monotonic", return_value=i * 60):
                worker.observe(True, True, sample)
        self.assertEqual(worker.status(NOW).body, "📈 +1.2°C")
        self.assertTrue(worker.events.empty())
        worker.observe(False, None, None)
        self.assertNotIn("📈", worker.status(NOW).body)

    def test_schedule_aligned_and_skips_old_intervals(self):
        self.assertEqual(next_report_at(NOW - 1, 1800), NOW)
        self.assertEqual(next_report_at(NOW, 1800), NOW + 1800)
        self.assertEqual(next_report_at(NOW + 3600 + 1, 1800), NOW + 5400)

    def test_optional_configuration(self):
        with patch("builtins.print"):
            self.assertIsNone(create_worker({}, 60, environ={}))
            self.assertIsNone(create_worker({"enabled": False}, 60, environ=ENV))
            self.assertIsNone(create_worker({}, 60, environ={"NTFY_TOKEN": "token"}))
            self.assertIsNone(create_worker({"interval_seconds": 0}, 60, environ=ENV))
            self.assertIsNone(create_worker({"recovery_threshold": True}, 60, environ=ENV))
            self.assertIsNone(create_worker({}, 60, environ={**ENV, "NTFY_URL": "file:///tmp/x"}))
            self.assertIsNone(create_worker({}, 60, environ={**ENV, "NTFY_TOKEN": "bad\nheader"}))
        worker = create_worker({}, 60, environ=ENV)
        self.assertEqual(worker.interval_seconds, 1800)
        self.assertEqual(worker.client.click_url, DEFAULT_CLICK)
        self.assertEqual(worker.sensor.failure_threshold, 5)
        self.assertEqual(worker.storage.failure_threshold, 3)
        self.assertEqual(worker.sensor.recovery_threshold, 3)
        custom = create_worker(
            {"interval_seconds": 600, "dashboard_url": "https://example.invalid"},
            60, environ=ENV,
        )
        self.assertEqual(custom.interval_seconds, 600)
        self.assertEqual(custom.client.click_url, "https://example.invalid")

    def test_priority_config_defaults_and_invalid_values(self):
        defaults = NotificationPriorities()
        worker = create_worker({}, 60, environ=ENV)
        self.assertEqual(worker.priorities, defaults)
        with patch("builtins.print") as log:
            worker = create_worker(
                {"priority": {
                    "periodic": "min", "startup": True, "sensor_failure": 0,
                    "storage_failure": "secret-invalid-value", "recovery": 4,
                }},
                60, environ=ENV,
            )
        self.assertEqual(
            worker.priorities,
            NotificationPriorities(periodic="min", recovery="high"),
        )
        self.assertEqual(log.call_count, 3)
        self.assertNotIn("secret-invalid-value", str(log.call_args_list))
        with patch("builtins.print") as log:
            worker = create_worker({"priority": "wrong-table"}, 60, environ=ENV)
        self.assertEqual(worker.priorities, defaults)
        self.assertEqual(log.call_count, 1)

    def test_configured_priorities_are_used_for_each_published_notice(self):
        worker = create_worker(
            {
                "priority": {
                    "periodic": 1, "startup": "default", "sensor_failure": 2,
                    "storage_failure": "urgent", "recovery": 4,
                },
                "sensor_failure_threshold": 1,
                "storage_failure_threshold": 1,
                "recovery_threshold": 1,
            },
            60, environ=ENV,
        )
        worker.observe(False, None, None)
        worker.observe(True, False, None)
        worker.observe(True, True, READING)
        with (
            patch("notifications.time.time", return_value=NOW),
            patch.object(worker.wake, "wait", side_effect=StopIteration),
            patch.object(worker.client.opener, "open") as send,
        ):
            with self.assertRaises(StopIteration):
                worker._run()
        requests = [call.args[0] for call in send.call_args_list]
        self.assertEqual(
            [request.get_header("Priority") for request in requests],
            ["default", "min", "low", "high", "max", "high"],
        )
        self.assertEqual(requests[1].get_header("Sequence-id"), STATUS_ID)
        self.assertEqual(worker.status(NOW).priority, "min")

    def test_publish_headers_and_unicode(self):
        client = NtfyClient(ENV["NTFY_URL"], ENV["NTFY_TOKEN"], DEFAULT_CLICK)
        notice = periodic_notice(READING, True, NOW, 180)
        with patch.object(client.opener, "open") as send:
            client.publish(notice)
        args, kwargs = send.call_args
        request = args[0]
        self.assertEqual(kwargs["timeout"], 5)
        self.assertEqual(request.full_url, ENV["NTFY_URL"])
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        self.assertEqual(request.get_header("Sequence-id"), STATUS_ID)
        self.assertEqual(request.get_header("Priority"), "low")
        self.assertEqual(request.get_header("Click"), DEFAULT_CLICK)
        self.assertEqual(request.data.decode(), notice.body)
        encoded = request.get_header("Title")
        self.assertEqual(base64.b64decode(encoded[10:-2]).decode(), notice.title)

    def test_no_redirect(self):
        client = NtfyClient(ENV["NTFY_URL"], ENV["NTFY_TOKEN"], DEFAULT_CLICK)
        # The redirect handler explicitly rejects redirects (including cross-host).
        from notifications import NoRedirect

        handler = next(h for h in client.opener.handlers if isinstance(h, NoRedirect))
        self.assertIsNone(handler.redirect_request(None, None, 302, "", {}, ""))

    def test_monitor_emits_only_transitions(self):
        monitor = FailureMonitor(3, 2)
        self.assertEqual(
            [monitor.observe(ok) for ok in (
                False, True, False, False, False, False, True, False, True, True, True,
                False, False, False,
            )],
            [None, None, None, None, "failed", None, None, None, None,
             "recovered", None, None, None, "failed"],
        )

    def test_independent_failures_no_db_evaluation_after_sensor_failure(self):
        client = Mock()
        worker = NotificationWorker(client, 1800, 60, 2, 2, 2)
        worker.observe(True, False, None)
        worker.observe(False, None, None)
        worker.observe(False, None, None)
        sensor = worker.events.get_nowait()
        self.assertIn("センサー異常", sensor.title)
        self.assertTrue(worker.events.empty())
        self.assertEqual(worker.status(NOW).title, "⚠️ 温湿度を取得できません")

        worker.observe(True, False, None)
        storage = worker.events.get_nowait()
        self.assertIn("記録異常", storage.title)
        worker.observe(True, True, READING)
        recovery = worker.events.get_nowait()
        self.assertIn("センサー復旧", recovery.title)
        self.assertEqual(recovery.priority, "default")
        worker.observe(True, True, READING)
        self.assertIn("記録復旧", worker.events.get_nowait().title)
        self.assertEqual(worker.status(NOW).title, READING.title)
        self.assertTrue(worker.events.empty())
        client.publish.assert_not_called()  # observe never performs HTTP

    def test_event_queue_is_bounded_and_publish_is_best_effort(self):
        client = Mock()
        client.publish.side_effect = OSError("private token in exception")
        worker = NotificationWorker(client, 1800, 60, 1, 1, 1)
        with patch("builtins.print") as log, patch("notifications.time.sleep"):
            for _ in range(QUEUE_LIMIT):
                worker.observe(False, None, None)
                worker.observe(True, True, READING)
            self.assertEqual(worker.events.qsize(), QUEUE_LIMIT)
            worker._send(periodic_notice(READING, True, NOW, 180))
            self.assertEqual(client.publish.call_count, 1)
            worker._send(worker.events.get_nowait())
            self.assertEqual(client.publish.call_count, 3)
            self.assertEqual(client.publish.call_args_list[-1], client.publish.call_args_list[-2])
            self.assertNotIn("private token", str(log.call_args_list))

    def test_publisher_skips_missed_intervals(self):
        client = Mock()
        worker = NotificationWorker(client, 1800, 60, 5, 3, 3)
        # The worker starts just before 12:30, then wakes after 13:30.
        # Only one report is emitted, not one per missed interval.
        worker.observe(True, True, Reading(int((NOW + 3600) * 1000), 24, 55))
        with (
            patch("notifications.time.time", side_effect=[
                NOW - 1, NOW + 3600 + 1, NOW + 3600 + 2,
            ]),
            patch.object(worker.wake, "wait", side_effect=StopIteration),
        ):
            with self.assertRaises(StopIteration):
                worker._run()
        notices = [call.args[0] for call in client.publish.call_args_list]
        self.assertEqual(len(notices), 2)
        self.assertIn("起動", notices[0].title)
        self.assertEqual(notices[1].sequence_id, STATUS_ID)
        self.assertEqual(notices[1].body, "13:30")
        self.assertEqual(notices[1].title, "🍃 24.0°C　💧 55.0%")

    def test_first_success_reports_once_without_changing_schedule(self):
        client = Mock()
        old = Reading(int((NOW - 3600) * 1000), 19, 45)
        worker = NotificationWorker(client, 1800, 60, 5, 3, 3, initial_reading=old)
        first = Reading(int((NOW - 59) * 1000), 23.5, 52.4)
        second = Reading(int((NOW - 57) * 1000), 24, 53)

        def observe_and_wake():
            worker.observe(False, None, None)  # Sensor failure: no initial report.

        def storage_failed():
            worker.observe(True, False, None)  # Unpersisted value: no initial report.

        def first_success():
            worker.observe(True, True, first)
            self.assertTrue(worker.wake.is_set())

        def second_success():
            worker.observe(True, True, second)
            self.assertFalse(worker.wake.is_set())  # Not another immediate report.

        waits = iter((observe_and_wake, storage_failed, first_success, second_success, lambda: None))

        def wait(**kwargs):
            next(waits)()

        with (
            patch("notifications.time.time", side_effect=[
                NOW - 62,  # Startup
                NOW - 62, NOW - 61, NOW - 60,  # Wait for first successful sample
                NOW - 59,  # Send initial status
                NOW - 58, NOW - 57,  # Another successful sample, still no report
                NOW,  # Scheduled boundary
                NOW + 1,  # Wait until next interval (stop test)
            ]),
            patch.object(worker.wake, "wait", side_effect=wait),
        ):
            with self.assertRaises(StopIteration):
                worker._run()
        notices = [call.args[0] for call in client.publish.call_args_list]
        self.assertEqual(len(notices), 3)
        self.assertIn("起動", notices[0].title)
        self.assertEqual([n.sequence_id for n in notices[1:]], [STATUS_ID, STATUS_ID])
        self.assertEqual([n.priority for n in notices[1:]], ["low", "low"])
        self.assertEqual([n.title for n in notices[1:]], [first.title, second.title])
        self.assertEqual([n.body for n in notices[1:]], ["12:29", "12:29"])

    def test_auth_error_is_not_retried(self):
        client = Mock()
        client.publish.side_effect = HTTPError(
            ENV["NTFY_URL"], 401, "private token", {}, None
        )
        worker = NotificationWorker(client, 1800, 60, 1, 1, 1)
        with patch("builtins.print") as log:
            worker._send(Notice("warning", "error", "high", retry=True))
        self.assertEqual(client.publish.call_count, 1)
        self.assertNotIn("private token", str(log.call_args_list))
        self.assertIn("HTTP 401 attempt=1", str(log.call_args_list))

    def test_success_logs_periodic_kind_without_credentials_or_message(self):
        client = Mock()
        worker = NotificationWorker(client, 1800, 60, 1, 1, 1)
        notice = periodic_notice(READING, True, NOW, 180)
        with patch("builtins.print") as log:
            worker._send(notice)
        log.assert_called_once_with("ntfy: sent periodic status priority=low attempt=1", flush=True)


if __name__ == "__main__":
    unittest.main()
