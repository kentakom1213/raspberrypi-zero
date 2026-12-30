"""Window-median alerts from successfully persisted live observations."""

import math
from collections import deque
from dataclasses import dataclass
from statistics import median


HOUR_SECONDS = 3600


def discomfort_index(temperature, humidity):
    # Same formula as src/static/comfort.mjs (reference index, not WBGT).
    return 0.81 * temperature + 0.01 * humidity * (0.99 * temperature - 14.3) + 46.3


@dataclass(frozen=True)
class AlertSettings:
    window_seconds: int = 300
    threshold: float = 3.0
    max_per_hour: int = 3
    rearm_threshold: float | None = None
    min_samples: int | None = None

    @classmethod
    def load(cls, config, metric, defaults, measurement_interval_seconds):
        if not isinstance(config, dict):
            raise ValueError("invalid alert table")
        enabled = config.get("enabled", True)
        if type(enabled) is not bool:
            raise ValueError("invalid enabled setting")
        if not enabled:
            return None
        # Old fixed-boundary settings no longer describe the new detector.
        if config.keys() & {
            "step", "hysteresis", "duration_seconds",
            "min_threshold", "max_per_boundary_per_hour",
        }:
            print(
                f"ntfy: obsolete notification.{metric}_alert boundary settings ignored",
                flush=True,
            )
        values = {key: config.get(key, default) for key, default in vars(defaults).items()}
        window, threshold, limit = (
            values["window_seconds"], values["threshold"], values["max_per_hour"]
        )
        if (
            measurement_interval_seconds <= 0 or type(window) is not int
            or window < 2 * measurement_interval_seconds
        ):
            raise ValueError("window must accommodate at least two measurements")
        if type(threshold) not in (int, float) or not math.isfinite(threshold) or threshold <= 0:
            raise ValueError("invalid change threshold")
        if type(limit) is not int or limit <= 0:
            raise ValueError("invalid rate limit")
        rearm = values["rearm_threshold"]
        if rearm is not None and (
            type(rearm) not in (int, float) or not math.isfinite(rearm)
            or not 0 < rearm <= threshold
        ):
            raise ValueError("invalid rearm threshold")
        minimum = values["min_samples"]
        if minimum is not None and (
            type(minimum) is not int or not 2 <= minimum <= window // measurement_interval_seconds
        ):
            raise ValueError("invalid minimum sample count")
        return cls(**values)


@dataclass(frozen=True)
class Change:
    metric: str
    value: float
    previous_median: float
    recent_median: float
    limit: int

    @property
    def delta(self):
        return self.recent_median - self.previous_median

    @property
    def rising(self):
        return self.delta > 0


@dataclass(frozen=True)
class EnvironmentAlert:
    changes: tuple[Change, ...]
    temperature: float | None = None
    humidity: float | None = None


def change_label(change):
    direction = "up" if change.rising else "down"
    return (
        f"{change.metric} direction={direction} "
        f"previous_median={change.previous_median:.2f} recent_median={change.recent_median:.2f} "
        f"delta={change.delta:+.2f} value={change.value:.1f}"
    )


class WindowMonitor:
    """Compare the medians of adjacent, non-overlapping monotonic time windows."""

    def __init__(self, metric, settings, measurement_interval_seconds, upward_only=False):
        self.metric = metric
        self.settings = settings
        self.max_gap_seconds = 2 * measurement_interval_seconds
        # Tolerate normal jitter near window boundaries, not very sparse windows.
        self.min_samples = (settings.min_samples if settings.min_samples is not None
                            else max(2, settings.window_seconds // measurement_interval_seconds - 1))
        # Explicit sample counts allow occasional missed readings within a window.
        self.tolerate_missing = settings.min_samples is not None
        if self.tolerate_missing:
            self.max_gap_seconds = settings.window_seconds
        self.latest_change = None
        self.upward_only = upward_only
        self.samples = deque()
        self.active = None
        self.ready = False

    def _reset(self):
        if self.samples:
            print(f"ntfy: window reset {self.metric} reason=measurement_gap", flush=True)
        self.samples.clear()
        self.latest_change = None
        self.active = None
        self.ready = False

    def observe(self, value, now):
        self.latest_change = None
        if value is None or not math.isfinite(value):
            if not self.tolerate_missing or (self.samples and now - self.samples[-1][0] >= self.max_gap_seconds):
                self._reset()
            return ()
        if self.samples and not 0 < now - self.samples[-1][0] < self.max_gap_seconds:
            self._reset()
        if not self.samples:
            print(
                f"ntfy: window collecting {self.metric} "
                f"window={self.settings.window_seconds}s threshold={self.settings.threshold:g} "
                f"warmup={2 * self.settings.window_seconds}s",
                flush=True,
            )
        self.samples.append((now, value))
        middle = now - self.settings.window_seconds
        start = middle - self.settings.window_seconds
        # Keep one predecessor as evidence of full time coverage. It is not
        # included in either median. The intervals are (start, middle] and
        # (middle, now], so a sample is never counted twice.
        while len(self.samples) > 1 and self.samples[1][0] <= start:
            self.samples.popleft()
        if self.samples[0][0] > start:
            return ()
        previous = [v for ts, v in self.samples if start < ts <= middle]
        recent = [v for ts, v in self.samples if middle < ts <= now]
        if min(len(previous), len(recent)) < self.min_samples:
            if self.ready:
                print(
                    f"ntfy: window insufficient {self.metric} "
                    f"previous_count={len(previous)} recent_count={len(recent)}",
                    flush=True,
                )
            self.ready = False
            return ()
        if not self.ready:
            print(
                f"ntfy: window ready {self.metric} "
                f"previous_count={len(previous)} recent_count={len(recent)}",
                flush=True,
            )
            self.ready = True
        change = Change(self.metric, value, median(previous), median(recent), self.settings.max_per_hour)
        self.latest_change = change
        threshold = self.settings.threshold
        magnitude = abs(change.delta)
        # Avoid losing exact-threshold changes to floating-point subtraction.
        meets_threshold = magnitude >= threshold or math.isclose(
            magnitude, threshold, rel_tol=1e-12
        )
        direction = None
        if meets_threshold and change.delta != 0:
            if change.rising or not self.upward_only:
                direction = "up" if change.rising else "down"
        rearm = self.settings.rearm_threshold
        if rearm is not None and self.active is not None:
            # Hysteresis: even an opposite change must first pass through the
            # neutral band before a new event can be emitted.
            if magnitude >= rearm:
                return ()
        if direction == self.active:
            return ()
        if self.active is not None:
            print(
                f"ntfy: cleared {self.metric} direction={self.active} delta={change.delta:+.2f}",
                flush=True,
            )
        self.active = direction
        # Fire only on a false -> true edge for each direction, including the
        # first complete comparison. A suppressed event still consumes its edge.
        return (change,) if direction is not None else ()


class EnvironmentDetector:
    """Independent metric monitors; one event per measurement."""

    def __init__(self, temperature, discomfort, temperature_alert_enabled=True):
        self.temperature = temperature
        self.discomfort = discomfort
        self.temperature_alert_enabled = temperature_alert_enabled

    @property
    def temperature_delta(self):
        if self.temperature is None or self.temperature.latest_change is None:
            return None
        return self.temperature.latest_change.delta

    @classmethod
    def from_config(cls, config, measurement_interval_seconds):
        monitors = {}
        temperature_alert_enabled = True
        for metric, defaults in (
            ("temperature", AlertSettings(window_seconds=900, rearm_threshold=1.0,
                                           min_samples=max(2, 600 // measurement_interval_seconds))),
            ("discomfort", AlertSettings(threshold=5.0)),
        ):
            try:
                metric_config = config.get(f"{metric}_alert", {})
                if metric == "temperature" and isinstance(metric_config, dict):
                    temperature_alert_enabled = metric_config.get("enabled", True) is not False
                    if not temperature_alert_enabled:
                        metric_config = {**metric_config, "enabled": True}
                    # Scale the default minimum when a custom window is used.
                    window = metric_config.get("window_seconds", defaults.window_seconds)
                    if type(window) is int and "min_samples" not in metric_config:
                        metric_config = {**metric_config, "min_samples": max(2, 2 * window // (3 * measurement_interval_seconds))}
                settings = AlertSettings.load(
                    metric_config, metric, defaults, measurement_interval_seconds,
                )
            except (ValueError, OverflowError):
                print(f"ntfy: invalid notification.{metric}_alert; disabled", flush=True)
                settings = None
            monitors[metric] = (
                WindowMonitor(metric, settings, measurement_interval_seconds,
                              upward_only=(metric == "discomfort"))
                if settings is not None else None
            )
        return cls(**monitors, temperature_alert_enabled=temperature_alert_enabled)

    def observe(self, reading, now):
        changes = ()
        if self.temperature is not None:
            value = reading.temperature if reading is not None else None
            temperature_changes = self.temperature.observe(value, now)
            if self.temperature_alert_enabled:
                changes += temperature_changes
        if self.discomfort is not None:
            value = (
                discomfort_index(reading.temperature, reading.humidity)
                if reading is not None else None
            )
            changes += self.discomfort.observe(value, now)
        return EnvironmentAlert(changes, reading.temperature, reading.humidity) if changes else None


class ChangeRateLimiter:
    """Count logical sends per metric/direction in a rolling monotonic hour."""

    def __init__(self):
        self.history = {}

    def admit(self, alert, now):
        for key, times in list(self.history.items()):
            while times and times[0] <= now - HOUR_SECONDS:
                times.popleft()
            if not times:
                del self.history[key]

        allowed = []
        for change in alert.changes:
            times = self.history.setdefault((change.metric, change.rising), deque())
            if len(times) < change.limit:
                times.append(now)
                allowed.append(change)
            else:
                print(
                    f"ntfy: suppressed {change_label(change)} "
                    f"reason=rate_limit limit={change.limit}/h", flush=True,
                )
        # Excess events are discarded, never deferred. A retry uses the same ID.
        return EnvironmentAlert(tuple(allowed), alert.temperature, alert.humidity) if allowed else None
