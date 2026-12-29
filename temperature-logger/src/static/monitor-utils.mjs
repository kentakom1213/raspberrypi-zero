import { nearestReadingIndex } from "./comfort.mjs";

export const MINUTE = 60_000;
export const HOUR = 60 * MINUTE;
export const DAY = 24 * HOUR;
export const PERIODS = { "1h": HOUR, "6h": 6 * HOUR, "24h": DAY, "7d": 7 * DAY };

export function measurementTime(value) {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(value)) return NaN;
  return Date.parse(value.replace(" ", "T") + "+09:00");
}

export function measurementStatus(measured, now, connected = true) {
  if (!connected) return { state: "offline", label: "接続エラー", detail: "APIに接続できません．表示値は最新ではない可能性があります．" };
  if (!Number.isFinite(measured)) return { state: "unknown", label: "測定待ち", detail: "まだ正常な測定値がありません．" };
  const age = now - measured;
  if (age >= 15 * MINUTE) return { state: "stopped", label: "測定停止", detail: "最終正常測定から15分以上経過しています．" };
  if (age >= 3 * MINUTE) return { state: "stale", label: "測定遅延", detail: "最終正常測定から3分以上経過しています．" };
  return { state: "active", label: "測定中", detail: "最終正常測定から3分未満です．" };
}

// Never substitute an hourly average or a distant sample for the one-hour baseline.
export function hourDelta(rows, measured, value, field) {
  if (!Number.isFinite(measured) || !Number.isFinite(value)) return null;
  const target = measured - HOUR;
  const index = nearestReadingIndex(rows, target);
  const row = rows[index];
  if (!row || Math.abs(row.time - target) > 5 * MINUTE ||
      row.time >= measured || !Number.isFinite(row[field])) return null;
  return Math.round((value - row[field]) * 10) / 10 || 0;
}

// Split missing intervals; use only actual samples in the fixed recent window.
export function sparklineSegments(rows, start, end, field) {
  const selected = rows.filter(row => row.time >= start && row.time <= end && Number.isFinite(row[field]));
  if (selected.length < 2 || end <= start) return [];
  const values = selected.map(row => row[field]);
  const min = Math.min(...values), max = Math.max(...values);
  const spread = Math.max(max - min, field === "temperature" ? 1 : 4);
  const center = (min + max) / 2;
  const segments = [];
  let previous = null;
  for (const row of selected) {
    if (!previous || row.time - previous.time >= 5 * MINUTE) segments.push([]);
    const x = (row.time - start) / (end - start) * 320;
    const y = 58 - (row[field] - center) / spread * 60;
    segments.at(-1).push([x, y]);
    previous = row;
  }
  return segments.filter(segment => segment.length >= 2);
}

export function readingQuery(start, end) {
  return "/api/readings?start_ms=" + start + "&end_ms=" + end + "&limit=2000";
}

export function monitorQueries(range, end) {
  const start = end - PERIODS[range];
  const recentStart = end - HOUR - 6 * MINUTE;
  if (range === "7d") return {
    start, end, hourly: true,
    graph: "/api/stats?interval=hour&start_ms=" + start + "&end_ms=" + end,
    recent: readingQuery(recentStart, end),
  };
  return { start, end, hourly: false, graph: readingQuery(Math.min(start, recentStart), end), recent: null };
}
