import assert from "node:assert/strict";
import test from "node:test";
import { MINUTE, HOUR, measurementTime, measurementStatus, hourDelta, sparklineSegments, monitorQueries } from "../../src/static/monitor-utils.mjs";

test("status uses last successful measurement, not a transient error", () => {
  const t = measurementTime("2026-12-29 12:00:00");
  assert.equal(t, Date.parse("2026-12-29T03:00:00Z"));
  assert.equal(measurementStatus(t, t + 3 * MINUTE - 1).state, "active");
  assert.equal(measurementStatus(t, t + 3 * MINUTE).state, "stale");
  assert.equal(measurementStatus(t, t + 15 * MINUTE).state, "stopped");
  assert.equal(measurementStatus(t, t, false).state, "offline");
  assert.equal(measurementStatus(NaN, t).state, "unknown");
  assert.ok(Number.isNaN(measurementTime("invalid")));
});
test("hour delta uses nearby raw baseline and rejects missing measurements", () => {
  const t = 10 * HOUR;
  const rows = [{ time: t - HOUR - MINUTE, temperature: 20.9, humidity: 39.6 }];
  assert.equal(hourDelta(rows, t, 22.1, "temperature"), 1.2);
  assert.equal(hourDelta(rows, t, 37.3, "humidity"), -2.3);
  assert.equal(hourDelta(rows, t, 20.9, "temperature"), 0);
  assert.equal(hourDelta(rows, t + 10 * MINUTE, 22.1, "temperature"), null);
  assert.equal(hourDelta([], t, 22.1, "temperature"), null);
  assert.equal(hourDelta(rows, t, null, "temperature"), null);
});
test("sparkline splits gaps and filters the one-hour window", () => {
  const rows = [0, 1, 2, 8, 9, 61].map(min => ({ time: min * MINUTE, temperature: 20 + min / 10 }));
  const segments = sparklineSegments(rows, 0, HOUR, "temperature");
  assert.deepEqual(segments.map(segment => segment.length), [3, 2]);
  assert.equal(segments[0][0][0], 0);
  assert.ok(segments.flat().every(([x, y]) => x >= 0 && x <= 320 && y >= 0 && y <= 100));
});
test("short ranges reuse raw data, seven days uses separate raw card history", () => {
  const end = 100 * HOUR;
  for (const range of ["1h", "6h", "24h"]) {
    const q = monitorQueries(range, end);
    assert.equal(q.recent, null);
    assert.ok(q.graph.includes("/api/readings"));
    assert.ok(Number(new URL(q.graph, "https://example.test").searchParams.get("start_ms")) <= end - HOUR - 5 * MINUTE);
  }
  const week = monitorQueries("7d", end);
  assert.equal(week.hourly, true);
  assert.ok(week.graph.includes("/api/stats?interval=hour"));
  assert.ok(week.recent.includes("/api/readings"));
});
