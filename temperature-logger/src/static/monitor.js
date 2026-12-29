import { discomfortIndex, comfortLevel, comfortColor, normalizeHistory, timelinePoints, comfortBands } from "./comfort.mjs";
import { MINUTE, HOUR, DAY, PERIODS, measurementTime, measurementStatus, hourDelta, sparklineSegments, monitorQueries } from "./monitor-utils.mjs";

const JST_OFFSET = 9 * HOUR;
const $ = id => document.getElementById(id);
const fields = ["temperature", "humidity"];
const labels = { temperature: "気温", humidity: "湿度" };
const units = { temperature: "℃", humidity: "%" };
const timeFormat = (options) => new Intl.DateTimeFormat("ja-JP", { timeZone: "Asia/Tokyo", ...options });
const hourTime = timeFormat({ hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
const dayTime = timeFormat({ month: "numeric", day: "numeric" });
const fullTime = timeFormat({ year: "numeric", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });
const dark = matchMedia("(prefers-color-scheme: dark)");
let selectedRange = new URLSearchParams(location.search).get("range");
if (!Object.hasOwn(PERIODS, selectedRange)) selectedRange = "6h";
let chart = null, controller = null, requestNumber = 0;
let current = null, connected = false, recent = [];

function color(name) {
  return getComputedStyle($("currentStatus").closest(".monitor-page")).getPropertyValue("--" + name).trim();
}
function numberText(value) {
  return typeof value === "number" && Number.isFinite(value) ? value.toFixed(1) : "—";
}
function setChartMessage(message) {
  $("chartMessage").textContent = message;
  $("chartMessage").hidden = !message;
}
function updateStatus() {
  const status = measurementStatus(measurementTime(current?.sent_at), Date.now(), connected);
  $("currentStatus").dataset.state = status.state;
  $("currentStatus").title = status.detail;
  $("currentStatus").setAttribute("aria-label", status.label + "．" + status.detail);
  $("statusLabel").textContent = status.label;
}
function renderCurrent() {
  updateStatus();
  if (!current) return;
  const measured = measurementTime(current.sent_at);
  for (const field of fields) {
    $(field + "Value").textContent = numberText(current[field]);
    const delta = connected && Date.now() - measured < 3 * MINUTE
      ? hourDelta(recent, measured, current[field], field) : null;
    $(field + "Change").hidden = delta == null;
    if (delta != null) {
      const arrow = delta > 0 ? "↗ " : delta < 0 ? "↘ " : "→ ";
      $(field + "Delta").textContent = arrow + (delta > 0 ? "+" : "") + delta.toFixed(1) + (field === "temperature" ? " ℃" : " pt");
      $(field + "Delta").dataset.direction = delta > 0 ? "up" : delta < 0 ? "down" : "flat";
    }
  }
  $("measuredAt").textContent = Number.isFinite(measured) ? fullTime.format(measured) : "—";
  if (Number.isFinite(measured)) $("measuredAt").dateTime = new Date(measured).toISOString();
  else $("measuredAt").removeAttribute("datetime");
  const di = discomfortIndex(current.temperature, current.humidity);
  $("comfortValue").textContent = numberText(di);
  $("comfortLabel").textContent = comfortLevel(di)?.label ?? "—";
  $("comfortSummary").style.setProperty("--comfort-tone", comfortColor(di, dark.matches ? .12 : .45));
}
function renderSparks(end) {
  for (const field of fields) {
    const svg = $(field + "Spark");
    svg.replaceChildren();
    for (const segment of sparklineSegments(recent, end - HOUR, end, field)) {
      const line = segment.map(([x, y], i) => (i ? "L" : "M") + x.toFixed(2) + " " + y.toFixed(2)).join(" ");
      const area = document.createElementNS("http://www.w3.org/2000/svg", "path");
      const first = segment[0][0], last = segment.at(-1)[0];
      area.setAttribute("d", line + " L" + last + " 100 L" + first + " 100 Z");
      area.setAttribute("class", "spark-fill");
      const stroke = document.createElementNS("http://www.w3.org/2000/svg", "path");
      stroke.setAttribute("d", line);
      stroke.setAttribute("class", "spark-line");
      svg.append(area, stroke);
    }
  }
}

function tickStep() {
  return selectedRange === "1h" ? 15 * MINUTE : selectedRange === "6h" ? HOUR : selectedRange === "24h" ? 4 * HOUR : DAY;
}
function tickLabel(value) {
  return selectedRange === "7d" || (selectedRange === "24h" && (value + JST_OFFSET) % DAY === 0)
    ? dayTime.format(value) : hourTime.format(value);
}
const comfortBackground = {
  id: "comfortBackground",
  beforeDatasetsDraw(source) {
    const { ctx, chartArea: area, scales } = source;
    if (!area) return;
    ctx.save();
    for (const band of source.$bands || []) {
      const a = Math.max(area.left, scales.x.getPixelForValue(band.start));
      const b = Math.min(area.right, scales.x.getPixelForValue(band.end));
      if (b <= a) continue;
      ctx.fillStyle = comfortColor(band.di, dark.matches ? .09 : .22);
      ctx.fillRect(a, area.top, b - a, area.bottom - area.top);
    }
    ctx.restore();
  },
  afterDatasetsDraw(source) {
    const point = source.getActiveElements()[0];
    const area = source.chartArea;
    if (!point || !area) return;
    const x = point.element.x, ctx = source.ctx;
    ctx.save();
    ctx.strokeStyle = color("muted");
    ctx.setLineDash([4, 4]);
    ctx.beginPath(); ctx.moveTo(x, area.top); ctx.lineTo(x, area.bottom); ctx.stroke();
    ctx.restore();
  },
};
function createChart(start, end) {
  return new Chart($("trendChart"), {
    type: "line",
    plugins: [comfortBackground],
    data: { datasets: fields.map(field => ({
      label: labels[field], yAxisID: field, data: [], parsing: false,
      borderColor: color(field), backgroundColor: color(field), borderWidth: 2,
      pointRadius: 0, pointHoverRadius: 4, pointHitRadius: 10, tension: 0, spanGaps: false,
    })) },
    options: {
      responsive: true, maintainAspectRatio: false, animation: false,
      interaction: { mode: "index", axis: "x", intersect: false },
      plugins: { legend: { display: false }, tooltip: { callbacks: {
        title: items => items.length ? fullTime.format(items[0].parsed.x) + " JST" : "",
        label: item => labels[item.dataset.yAxisID] + "：" + numberText(item.parsed.y) + " " + units[item.dataset.yAxisID],
        footer: items => {
          const di = items.find(item => item.raw.di != null)?.raw.di;
          return di == null ? "" : "不快指数：" + di.toFixed(1) + "（" + comfortLevel(di).label + "）";
        },
      } } },
      scales: {
        x: {
          type: "linear", min: start, max: end,
          afterBuildTicks(scale) {
            const step = tickStep(), anchor = selectedRange === "7d" ? JST_OFFSET : 0;
            const ticks = [];
            for (let x = Math.ceil((scale.min + anchor) / step) * step - anchor; x <= scale.max; x += step) ticks.push({ value: x });
            if (ticks.length) scale.ticks = ticks;
          },
          ticks: { color: color("muted"), maxRotation: 0, autoSkip: true, callback: tickLabel },
          grid: { color: color("line") }, border: { display: false },
        },
        temperature: { type: "linear", position: "left", grace: "10%", ticks: { color: color("temperature"), maxTicksLimit: 6 }, grid: { color: color("line") }, border: { display: false } },
        humidity: { type: "linear", position: "right", grace: "10%", ticks: { color: color("humidity"), maxTicksLimit: 6 }, grid: { drawOnChartArea: false }, border: { display: false } },
      },
    },
  });
}
function renderChart(rows, query) {
  if (typeof Chart === "undefined") { setChartMessage("グラフを読み込めませんでした．"); return; }
  const data = rows.filter(row => row.time >= query.start && row.time <= query.end);
  if (!chart) chart = createChart(query.start, query.end);
  const gap = query.hourly ? 90 * MINUTE : 5 * MINUTE;
  chart.$bands = comfortBands(data, query.hourly ? 3 * HOUR : 15 * MINUTE, gap);
  for (const [index, field] of fields.entries()) chart.data.datasets[index].data = timelinePoints(data, field, gap);
  chart.options.scales.x.min = query.start;
  chart.options.scales.x.max = query.end;
  chart.update("none");
  setChartMessage(data.length ? "" : "この期間の測定データはありません．");
}
async function fetchJson(url, signal) {
  const response = await fetch(url, { signal, cache: "no-store" });
  if (!response.ok) throw new Error("HTTP " + response.status);
  return response.json();
}
async function refresh() {
  const request = ++requestNumber;
  controller?.abort();
  controller = new AbortController();
  const query = monitorQueries(selectedRange, Date.now());
  const signal = controller.signal;
  const tasks = [fetchJson("/health", signal), fetchJson(query.graph, signal)];
  if (query.recent) tasks.push(fetchJson(query.recent, signal));
  const [health, historyResult, recentResult] = await Promise.allSettled(tasks);
  if (request !== requestNumber) return;
  connected = health.status === "fulfilled";
  if (connected) current = health.value;
  if (historyResult.status === "fulfilled") {
    const rows = normalizeHistory(query.hourly ? historyResult.value.buckets : historyResult.value, query.hourly);
    renderChart(rows, query);
    if (!query.hourly) recent = rows;
  } else {
    setChartMessage("グラフを更新できませんでした．次の自動更新で再試行します．");
    if (!query.hourly) recent = [];
  }
  if (query.recent) recent = recentResult.status === "fulfilled" ? normalizeHistory(recentResult.value) : [];
  renderCurrent();
  renderSparks(query.end);
}
function chooseRange(range) {
  selectedRange = range;
  document.querySelectorAll("[data-range]").forEach(button => button.setAttribute("aria-pressed", String(button.dataset.range === range)));
  const url = new URL(location.href);
  url.searchParams.set("range", range);
  history.replaceState(null, "", url);
  refresh();
}
document.querySelectorAll("[data-range]").forEach(button => button.addEventListener("click", () => chooseRange(button.dataset.range)));
dark.addEventListener("change", () => {
  renderCurrent();
  if (!chart) return;
  for (const [index, field] of fields.entries()) {
    chart.data.datasets[index].borderColor = color(field);
    chart.data.datasets[index].backgroundColor = color(field);
    chart.options.scales[field].ticks.color = color(field);
  }
  chart.options.scales.x.ticks.color = color("muted");
  chart.options.scales.x.grid.color = color("line");
  chart.options.scales.temperature.grid.color = color("line");
  chart.update("none");
});
chooseRange(selectedRange);
setInterval(refresh, 60_000);
