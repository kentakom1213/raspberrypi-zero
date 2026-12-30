"""Optional, best-effort ntfy notifications, independent of measurement I/O."""

import base64
import os
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from zoneinfo import ZoneInfo

from environment_alerts import (
    ChangeRateLimiter, EnvironmentAlert, EnvironmentDetector, change_label,
)


JST = ZoneInfo("Asia/Tokyo")
STATUS_ID = "temperature-status"
DEFAULT_CLICK = "https://temp.pwll.dev"
TIMEOUT_SECONDS = 5
QUEUE_LIMIT = 16
PRIORITY_NAMES = ("min", "low", "default", "high", "max")


def normalize_priority(value):
    """Accept ntfy priority names or TOML integers 1 through 5."""
    if type(value) is int and 1 <= value <= 5:
        return PRIORITY_NAMES[value - 1]
    if isinstance(value, str):
        if value == "urgent":
            return "max"
        if value in PRIORITY_NAMES:
            return value
    raise ValueError("invalid ntfy priority")


@dataclass(frozen=True)
class NotificationPriorities:
    periodic: str = "low"
    startup: str = "low"
    sensor_failure: str = "high"
    storage_failure: str = "high"
    recovery: str = "default"
    temperature_alert: str = "default"
    discomfort_alert: str = "default"

    @classmethod
    def from_config(cls, values):
        defaults = cls()
        if not isinstance(values, dict):
            print("ntfy: invalid notification.priority table; using defaults", flush=True)
            return defaults
        resolved = {}
        for name, default in vars(defaults).items():
            try:
                resolved[name] = normalize_priority(values.get(name, default))
            except ValueError:
                # Keep alerts operational even if one priority is mistyped.
                print(f"ntfy: invalid notification.priority.{name}; using default", flush=True)
                resolved[name] = default
        if values.keys() - resolved.keys():
            print("ntfy: unknown notification.priority key(s); ignored", flush=True)
        return cls(**resolved)


def temperature_emoji(value):
    for bound, emoji in (
        (5, "🥶"), (15, "❄️"), (20, "🌬️"), (26, "🍃"),
        (30, "☀️"), (35, "🥵"),
    ):
        if value < bound:
            return emoji
    return "🔥"


def humidity_emoji(value):
    for bound, emoji in ((30, "🐪"), (40, "🌵"), (60, "💧"), (80, "💦")):
        if value < bound:
            return emoji
    return "🌊"


@dataclass(frozen=True)
class Reading:
    measured_at_ms: int
    temperature: float
    humidity: float

    @property
    def measured_at(self):
        return datetime.fromtimestamp(self.measured_at_ms / 1000, JST)

    @property
    def title(self):
        return (
            f"{temperature_emoji(self.temperature)} {self.temperature:.1f}°C　"
            f"{humidity_emoji(self.humidity)} {self.humidity:.1f}%"
        )


@dataclass(frozen=True)
class Notice:
    title: str
    body: str
    priority: str
    sequence_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    retry: bool = False
    log_label: str = "notification"


def format_temperature_delta(delta):
    rounded = round(delta, 1)
    sign = "−" if rounded < 0 else "+"
    return f"{sign}{abs(rounded):.1f}°C"


def temperature_trend(delta):
    arrow = "➡️" if abs(delta) < 0.5 else ("📈" if delta > 0 else "📉")
    return f"{arrow} {format_temperature_delta(delta)}"


def environment_notice(alert, priorities):
    titles, bodies, levels = [], [], []
    for change in alert.changes:
        arrow = "📈" if change.rising else "📉"
        sign = "＋" if change.rising else "−"
        if change.metric == "temperature":
            direction = "急上昇" if change.rising else "急低下"
            titles.append(f"{arrow} 室温が{direction}しました")
            current = f"{temperature_emoji(change.value)} {change.value:.1f}°C"
            if alert.humidity is not None:
                current += f"　{humidity_emoji(alert.humidity)} {alert.humidity:.1f}%"
            bodies.append(f"{current}\n{format_temperature_delta(change.delta)}")
            levels.append(priorities.temperature_alert)
            continue
        else:
            label, unit = "不快指数", ""
            title = f"{arrow} {label} {change.value:.1f}"
            priority = priorities.discomfort_alert
        titles.append(f"{title}（{sign}{abs(change.delta):.1f}{unit}）")
        bodies.append(
            f"{label}中央値：{change.previous_median:.1f}{unit} → "
            f"{change.recent_median:.1f}{unit}"
        )
        levels.append(priority)
    return Notice(
        "　".join(titles), "\n".join(bodies), max(levels, key=PRIORITY_NAMES.index),
        retry=True,
        log_label="alert " + "; ".join(map(change_label, alert.changes)),
    )


def periodic_notice(reading, latest_ok, now, max_age_seconds, priority="low", delta=None):
    fresh = (
        reading is not None and latest_ok
        and 0 <= now - reading.measured_at_ms / 1000 < max_age_seconds
    )
    if fresh:
        title = reading.title
        body = temperature_trend(delta) if delta is not None else f"{reading.measured_at:%H:%M}"
    else:
        title = "⚠️ 温湿度を取得できません"
        body = "正常な測定値がありません"
        if reading is not None:
            body = f"最終正常測定: {reading.measured_at:%m/%d %H:%M}\n{reading.title}"
    return Notice(title, body, priority, STATUS_ID, log_label="periodic status")


def next_report_at(now, interval_seconds):
    # Align to wall-clock intervals (00/30 each hour with the default).
    return (int(now) // interval_seconds + 1) * interval_seconds


class FailureMonitor:
    """Emit a transition only after consecutive failures/successes."""

    def __init__(self, failure_threshold, recovery_threshold):
        self.failure_threshold = failure_threshold
        self.recovery_threshold = recovery_threshold
        self.failures = 0
        self.successes = 0
        self.active = False

    def observe(self, ok):
        if ok:
            self.failures = 0
            self.successes = min(self.successes + 1, self.recovery_threshold)
            if self.active and self.successes >= self.recovery_threshold:
                self.active = False
                return "recovered"
        else:
            self.successes = 0
            self.failures = min(self.failures + 1, self.failure_threshold)
            if not self.active and self.failures >= self.failure_threshold:
                self.active = True
                return "failed"
        return None


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        # Never forward the bearer token to a redirected host.
        return None


def valid_url(url):
    try:
        parsed = urlsplit(url)
        # Accessing port validates its syntax and range.
        _ = parsed.port
        return (
            parsed.scheme in ("http", "https") and bool(parsed.hostname)
            and parsed.username is None and parsed.password is None
            and not parsed.fragment and not any(c.isspace() for c in url)
        )
    except ValueError:
        return False


class NtfyClient:
    def __init__(self, url, token, click_url):
        self.url = url
        self.token = token
        self.click_url = click_url
        # Connect directly to the configured server (typically a LAN address).
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def publish(self, notice):
        # HTTP headers must be ASCII. ntfy decodes RFC 2047 encoded titles.
        title = base64.b64encode(notice.title.encode("utf-8")).decode("ascii")
        request = Request(
            self.url,
            data=notice.body.encode("utf-8"),
            headers={
                "Authorization": "Bearer " + self.token,
                "Title": f"=?UTF-8?B?{title}?=",
                "Priority": notice.priority,
                "Sequence-ID": notice.sequence_id,
                "Click": self.click_url,
                "Content-Type": "text/plain; charset=utf-8",
            },
            method="POST",
        )
        with self.opener.open(request, timeout=TIMEOUT_SECONDS):
            pass


class NotificationWorker:
    """One publisher thread; the measurement loop only updates state/enqueues."""

    def __init__(
        self, client, interval_seconds, measurement_interval_seconds,
        sensor_failure_threshold, storage_failure_threshold, recovery_threshold,
        initial_reading=None, priorities=None, environment_detector=None,
    ):
        self.client = client
        self.priorities = priorities or NotificationPriorities()
        self.environment_detector = environment_detector
        self.environment_rate_limit = ChangeRateLimiter()
        self.interval_seconds = interval_seconds
        self.max_age_seconds = 3 * measurement_interval_seconds
        self.sensor = FailureMonitor(sensor_failure_threshold, recovery_threshold)
        self.storage = FailureMonitor(storage_failure_threshold, recovery_threshold)
        self.lock = threading.Lock()
        self.reading = initial_reading
        self.latest_ok = False
        self.first_success_seen = False
        self.initial_report_pending = False
        self.events = queue.Queue(maxsize=QUEUE_LIMIT)
        self.wake = threading.Event()

    def start(self):
        detector = self.environment_detector
        temperature = (detector is not None and detector.temperature is not None
                       and detector.temperature_alert_enabled)
        discomfort = detector is not None and detector.discomfort is not None
        print(
            f"ntfy: publisher started interval={self.interval_seconds}s "
            f"temperature_alert={'enabled' if temperature else 'disabled'} "
            f"discomfort_alert={'enabled' if discomfort else 'disabled'}", flush=True,
        )
        threading.Thread(target=self._run, name="ntfy-publisher", daemon=True).start()

    def _enqueue_transition(self, label, metric, transition, failure_priority):
        if transition == "failed":
            notice = Notice(
                f"⚠️ {label}異常", "連続失敗を検知しました", failure_priority, retry=True,
                log_label=f"{metric} failure",
            )
        elif transition == "recovered":
            notice = Notice(
                f"✅ {label}復旧", "正常動作に戻りました", self.priorities.recovery, retry=True,
                log_label=f"{metric} recovery",
            )
        else:
            return
        self._enqueue(notice)

    def _enqueue(self, notice):
        label = (
            "alert " + "; ".join(map(change_label, notice.changes))
            if isinstance(notice, EnvironmentAlert) else notice.log_label
        )
        print(f"ntfy: detected {label}", flush=True)
        try:
            self.events.put_nowait(notice)
            self.wake.set()
        except queue.Full:
            print(f"ntfy: dropped {label} reason=queue_full", flush=True)

    def observe(self, sensor_ok, storage_ok, reading):
        with self.lock:
            self.latest_ok = reading is not None
            if reading is not None:
                self.reading = reading
                if not self.first_success_seen:
                    # Only a live, successfully persisted reading triggers this,
                    # not the last reading loaded from SQLite on startup.
                    self.first_success_seen = True
                    self.initial_report_pending = True
                    self.wake.set()
            self._enqueue_transition(
                "センサー", "sensor", self.sensor.observe(sensor_ok), self.priorities.sensor_failure
            )
            # When the sensor fails, there is no DB write to evaluate.
            if storage_ok is not None:
                self._enqueue_transition(
                    "記録", "storage", self.storage.observe(storage_ok), self.priorities.storage_failure
                )

            if self.environment_detector is not None:
                alert = self.environment_detector.observe(reading, time.monotonic())
                if alert is not None:
                    self._enqueue(alert)

    def _periodic_notice(self, now):
        # Caller holds the lock: the trend and current reading share a snapshot.
        delta = (self.environment_detector.temperature_delta
                 if self.environment_detector is not None else None)
        return periodic_notice(
            self.reading, self.latest_ok, now, self.max_age_seconds,
            self.priorities.periodic, delta,
        )

    def status(self, now):
        with self.lock:
            return self._periodic_notice(now)

    def _send(self, notice):
        # Retry transitions once, using the same ID to avoid duplicate entries
        # when a response was lost. Periodic reports and startup are best effort.
        for attempt in range(2 if notice.retry else 1):
            try:
                self.client.publish(notice)
                print(
                    f"ntfy: sent {notice.log_label} priority={notice.priority} "
                    f"attempt={attempt + 1}", flush=True,
                )
                return
            except HTTPError as error:
                print(
                    f"ntfy: publish failed {notice.log_label} "
                    f"HTTP {error.code} attempt={attempt + 1}", flush=True,
                )
                retryable = error.code >= 500 or error.code in (408, 429)
                error.close()
                if not retryable:
                    return
            except Exception as error:
                # Deliberately omit exception text, URLs, headers and tokens.
                print(
                    f"ntfy: publish failed {notice.log_label} "
                    f"({type(error).__name__}) attempt={attempt + 1}", flush=True,
                )
            if notice.retry and attempt == 0:
                time.sleep(1)

    def _publish_event(self, event):
        if isinstance(event, EnvironmentAlert):
            event = self.environment_rate_limit.admit(event, time.monotonic())
            if event is None:
                return
            event = environment_notice(event, self.priorities)
        self._send(event)

    def _run(self):
        next_report = next_report_at(time.time(), self.interval_seconds)
        self._send(Notice(
            "temperature-logger 起動", "計測サービスを起動しました", self.priorities.startup,
            log_label="startup",
        ))
        while True:
            # Clear before checking state/queue so a concurrent observe() can't
            # lose a wake-up between the checks and the wait below.
            self.wake.clear()
            with self.lock:
                now = time.time()
                scheduled = now >= next_report
                if scheduled:
                    # Do not queue catch-up reports.
                    next_report = next_report_at(now, self.interval_seconds)
                if scheduled or self.initial_report_pending:
                    # Coalesce an initial report and scheduled report if both
                    # are due. Do not shift the normal wall-clock schedule.
                    self.initial_report_pending = False
                    report = self._periodic_notice(now)
                else:
                    report = None
            if report is not None:
                self._send(report)
                continue
            # Re-align after a backwards wall-clock correction, too.
            next_report = min(next_report, next_report_at(now, self.interval_seconds))
            try:
                notice = self.events.get_nowait()
            except queue.Empty:
                self.wake.wait(timeout=min(60, next_report - now))
                continue
            self._publish_event(notice)


def create_worker(config, measurement_interval_seconds, initial_reading=None, environ=None):
    """Return None if notifications are disabled, unconfigured or invalid."""
    environ = os.environ if environ is None else environ
    if not isinstance(config, dict):
        print("ntfy: invalid notification config; disabled", flush=True)
        return None
    if config.get("enabled", True) is False:
        print("ntfy: disabled by configuration", flush=True)
        return None
    url = environ.get("NTFY_URL", "").strip()
    token = environ.get("NTFY_TOKEN", "").strip()
    if not url or not token:
        print("ntfy: missing configuration; disabled", flush=True)
        return None
    try:
        interval = config.get("interval_seconds", 1800)
        sensor_threshold = config.get("sensor_failure_threshold", 5)
        storage_threshold = config.get("storage_failure_threshold", 3)
        recovery_threshold = config.get("recovery_threshold", 3)
        click_url = config.get("dashboard_url", DEFAULT_CLICK)
        if any(type(value) is not int or value <= 0 for value in (
            interval, sensor_threshold, storage_threshold, recovery_threshold
        )):
            raise ValueError("invalid notification interval or threshold")
        if (
            not valid_url(url) or not urlsplit(url).path.strip("/")
            or not isinstance(click_url, str) or not valid_url(click_url)
        ):
            raise ValueError("invalid notification URL")
        if not token.isascii() or any(not 33 <= ord(c) <= 126 for c in token):
            raise ValueError("invalid token")
        return NotificationWorker(
            NtfyClient(url, token, click_url), interval, measurement_interval_seconds,
            sensor_threshold, storage_threshold, recovery_threshold, initial_reading,
            priorities=NotificationPriorities.from_config(config.get("priority", {})),
            environment_detector=EnvironmentDetector.from_config(
                config, measurement_interval_seconds
            ),
        )
    except Exception:
        print("ntfy: invalid notification config; disabled", flush=True)
        return None
