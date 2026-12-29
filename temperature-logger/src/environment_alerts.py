"""Temperature-band and discomfort-index alerts from persisted observations."""

import math
from collections import deque
from dataclasses import dataclass, replace


HOUR_SECONDS = 3600


def log_boundaries(boundaries):
    if len(boundaries) > 6:
        return f"{boundaries[0]:g}..{boundaries[-1]:g} ({len(boundaries)} boundaries)"
    return ",".join(f"{boundary:g}" for boundary in boundaries)


def discomfort_index(temperature, humidity):
    # Same formula as src/static/comfort.mjs (reference index, not WBGT).
    return 0.81 * temperature + 0.01 * humidity * (0.99 * temperature - 14.3) + 46.3


@dataclass(frozen=True)
class AlertSettings:
    step: float = 5.0
    hysteresis: float = 0.5
    duration_seconds: int = 300
    max_per_boundary_per_hour: int = 3
    min_threshold: float | None = None

    @classmethod
    def load(cls, config, name, defaults):
        if not isinstance(config, dict):
            raise ValueError("invalid alert table")
        enabled = config.get("enabled", True)
        if type(enabled) is not bool:
            raise ValueError("invalid enabled setting")
        if not enabled:
            return None
        values = {
            key: config.get(key, default)
            for key, default in vars(defaults).items()
        }
        if name == "temperature" and values["min_threshold"] is not None:
            raise ValueError("min_threshold applies only to discomfort alerts")
        for key in ("step", "hysteresis", "min_threshold"):
            value = values[key]
            if key == "min_threshold" and value is None and name == "temperature":
                continue
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError("invalid numerical alert setting")
        step, hysteresis = values["step"], values["hysteresis"]
        # Bound the number of per-boundary trackers on a Raspberry Pi Zero.
        if step < 0.1 or not 0 <= hysteresis < step / 2:
            raise ValueError("invalid step or hysteresis")
        duration = values["duration_seconds"]
        limit = values["max_per_boundary_per_hour"]
        if type(duration) is not int or duration < 0 or type(limit) is not int or limit <= 0:
            raise ValueError("invalid alert duration or rate limit")
        return cls(**values)


@dataclass
class BoundaryState:
    above: bool
    pending_since: float | None = None


@dataclass(frozen=True)
class Crossing:
    metric: str
    rising: bool
    value: float
    boundaries: tuple[float, ...]
    limit: int


@dataclass(frozen=True)
class EnvironmentAlert:
    crossings: tuple[Crossing, ...]


def crossing_label(crossing):
    direction = "up" if crossing.rising else "down"
    return (
        f"{crossing.metric} direction={direction} "
        f"boundaries={log_boundaries(crossing.boundaries)} value={crossing.value:.1f}"
    )


class BoundaryMonitor:
    """Confirm each crossing independently, using a symmetric hysteresis."""

    def __init__(self, metric, settings, lower, upper, max_gap_seconds, upward_only=False):
        self.metric = metric
        self.settings = settings
        self.max_gap_seconds = max_gap_seconds
        self.upward_only = upward_only
        if settings.min_threshold is not None:
            lower = max(lower, settings.min_threshold)
        # Integer step indices avoid accumulating floating-point addition errors.
        self.boundaries = (
            tuple(
                index * settings.step
                for index in range(
                    math.ceil(lower / settings.step), math.floor(upper / settings.step) + 1
                )
            )
            if lower <= upper else ()
        )
        self.states = None
        self.last_sample = None

    def _reset_pending(self):
        if self.states is not None:
            pending = [
                boundary for boundary, state in zip(self.boundaries, self.states)
                if state.pending_since is not None
            ]
            if pending:
                print(
                    f"ntfy: cancelled {self.metric} boundaries={log_boundaries(pending)} "
                    "reason=measurement_gap", flush=True,
                )
            for state in self.states:
                state.pending_since = None

    def observe(self, value, now):
        if value is None or not math.isfinite(value):
            self._reset_pending()
            self.last_sample = None
            return ()
        if self.states is None:
            # Establish the baseline from the first live reading without alerts.
            self.states = [BoundaryState(value >= boundary) for boundary in self.boundaries]
            self.last_sample = now
            lower = max((b for b in self.boundaries if b <= value), default=None)
            upper = min((b for b in self.boundaries if b > value), default=None)
            print(
                f"ntfy: baseline {self.metric} value={value:.1f} "
                f"lower={lower} upper={upper} hysteresis={self.settings.hysteresis:g} "
                f"duration={self.settings.duration_seconds}s", flush=True,
            )
            return ()
        if self.last_sample is None or not 0 <= now - self.last_sample < self.max_gap_seconds:
            self._reset_pending()
        self.last_sample = now
        up, down = [], []
        pending, cancelled = {True: [], False: []}, {True: [], False: []}
        h = self.settings.hysteresis
        for boundary, state in zip(self.boundaries, self.states):
            if state.above:
                # With zero hysteresis, equality belongs to the upper band.
                crossed = value <= boundary - h if h > 0 else value < boundary
            else:
                crossed = value >= boundary + h
            if not crossed:
                if state.pending_since is not None:
                    cancelled[not state.above].append(boundary)
                state.pending_since = None
                continue
            if state.pending_since is None:
                state.pending_since = now
                if self.settings.duration_seconds > 0:
                    pending[not state.above].append(boundary)
            if now - state.pending_since < self.settings.duration_seconds:
                continue
            state.above = not state.above
            state.pending_since = None
            if state.above:
                up.append(boundary)
            elif not self.upward_only:
                down.append(boundary)
            # Silent downward DI crossings still re-arm subsequent increases.
        for action, groups in (("pending", pending), ("cancelled", cancelled)):
            for rising, boundaries in groups.items():
                if boundaries:
                    change = Crossing(
                        self.metric, rising, value, tuple(boundaries),
                        self.settings.max_per_boundary_per_hour,
                    )
                    print(f"ntfy: {action} {crossing_label(change)}", flush=True)
        return tuple(
            Crossing(self.metric, rising, value, tuple(boundaries),
                     self.settings.max_per_boundary_per_hour)
            for rising, boundaries in ((True, up), (False, down)) if boundaries
        )


class EnvironmentDetector:
    """Independent metric monitors; one event per measurement."""

    def __init__(self, temperature, discomfort):
        self.temperature = temperature
        self.discomfort = discomfort

    @classmethod
    def from_config(cls, config, measurement_interval_seconds):
        max_gap = 3 * measurement_interval_seconds
        monitors = {}
        for metric, defaults in (
            ("temperature", AlertSettings()),
            ("discomfort", AlertSettings(hysteresis=1.0, min_threshold=70.0)),
        ):
            try:
                settings = AlertSettings.load(
                    config.get(f"{metric}_alert", {}), metric, defaults
                )
            except (ValueError, OverflowError):
                print(f"ntfy: invalid notification.{metric}_alert; disabled", flush=True)
                settings = None
            if settings is None:
                monitors[metric] = None
                continue
            # DHT22 readings are validated in storage.py: -40..80 C, 0..100% RH.
            if metric == "temperature":
                lower, upper = -40, 80
            else:
                corners = [discomfort_index(t, h) for t in (-40, 80) for h in (0, 100)]
                lower, upper = min(corners), max(corners)
            monitors[metric] = BoundaryMonitor(
                metric, settings, lower, upper, max_gap,
                upward_only=(metric == "discomfort"),
            )
        return cls(**monitors)

    def observe(self, reading, now):
        crossings = ()
        if self.temperature is not None:
            value = reading.temperature if reading is not None else None
            crossings += self.temperature.observe(value, now)
        if self.discomfort is not None:
            value = (
                discomfort_index(reading.temperature, reading.humidity)
                if reading is not None else None
            )
            crossings += self.discomfort.observe(value, now)
        return EnvironmentAlert(crossings) if crossings else None


class BoundaryRateLimiter:
    """Count logical sends per metric/boundary in a rolling monotonic hour."""

    def __init__(self):
        self.history = {}

    def admit(self, alert, now):
        # Remove expired entries, including those for currently quiet boundaries.
        for key, times in list(self.history.items()):
            while times and times[0] <= now - HOUR_SECONDS:
                times.popleft()
            if not times:
                del self.history[key]

        allowed = []
        for crossing in alert.crossings:
            boundaries = []
            suppressed = []
            for boundary in crossing.boundaries:
                # The direction is deliberately not part of the key.
                times = self.history.setdefault((crossing.metric, boundary), deque())
                if len(times) < crossing.limit:
                    times.append(now)
                    boundaries.append(boundary)
                else:
                    suppressed.append(boundary)
            if suppressed:
                skipped = replace(crossing, boundaries=tuple(suppressed))
                print(
                    f"ntfy: suppressed {crossing_label(skipped)} "
                    f"reason=rate_limit limit={crossing.limit}/h", flush=True,
                )
            if boundaries:
                allowed.append(replace(crossing, boundaries=tuple(boundaries)))
        # Excess crossings are discarded, never delayed for a later retry.
        return EnvironmentAlert(tuple(allowed)) if allowed else None
