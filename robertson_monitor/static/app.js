"use strict";

const $ = (id) => document.getElementById(id);

const PALETTE = [
  "#63b5ec",
  "#ebb85e",
  "#f27474",
  "#58cf9e",
  "#b49be8",
  "#f08eb8",
  "#78dce8",
];

const MERTON_CSV_HEADER =
  "symbol,period_end,filed_date,shares_outstanding,current_debt_usd,long_debt_usd,source_url,notes\n";

const UI = {
  state: null,
  hostedMode: false,
  pollTimer: null,
  rangeDays: 90,
  cdsGroup: "ai",
  volMode: "rv",
  optionsMetric: "iv30",
  optionsGroup: "ai",
  tapeFilter: "all",
  sortCol: null,
  sortDir: "desc",
  hiddenSeries: {
    creditChart: new Set(),
    cdsChart: new Set(),
    equityChart: new Set(),
    volChart: new Set(),
    optionsChart: new Set(),
  },
};

function esc(value) {
  return String(value ?? "—").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[ch]));
}

function fmt(val, digits = 2) {
  if (val === null || val === undefined || !Number.isFinite(Number(val))) return "—";
  return Number(val).toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

function signed(val, digits = 1) {
  if (val === null || val === undefined || !Number.isFinite(Number(val))) return "—";
  const num = Number(val);
  return (num > 0 ? "+" : "") + fmt(num, digits);
}

function statusClass(s) {
  if (s === "PASS") return "pass";
  if (s === "FAIL") return "fail";
  return "unknown";
}

function badgeClass(s) {
  if (s === "PASS") return "badge-danger";
  if (s === "FAIL") return "badge-ok";
  return "badge-warn";
}

function extLink(label, url) {
  if (url && /^https:\/\//.test(url)) {
    return `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>`;
  }
  return esc(label);
}

function cell(content, className = "") {
  return `<td class="${className}">${content}</td>`;
}

function emptyRow(colspan, message = "Awaiting verified observations") {
  return `<tr><td colspan="${colspan}" class="left muted">${esc(message)}</td></tr>`;
}

function formatTtl(seconds) {
  if (seconds == null) return "—";
  if (seconds < 60) return `${seconds}s`;
  const mins = Math.floor(seconds / 60);
  const rem = seconds % 60;
  return rem ? `${mins}m ${rem}s` : `${mins}m`;
}

function sliceByDays(points, days) {
  if (!Array.isArray(points) || points.length === 0) return [];
  if (!days || points.length <= 2) return points;
  const lastTs = Date.parse(points[points.length - 1][0]);
  if (!Number.isFinite(lastTs)) return points;
  const cutoff = lastTs - days * 86400000 * 1.45; // trading days -> approx calendar span
  const filtered = points.filter((p) => Date.parse(p[0]) >= cutoff);
  return filtered.length >= 2 ? filtered : points.slice(-Math.min(points.length, days));
}

/* Interactive SVG Chart Renderer */
const CHART_META = {};

function renderChart(svgId, legendId, rawSets, options = {}) {
  const { rebase = false, zeroLine = false, unit = "", digits = 2 } = options;
  const svg = $(svgId);
  const legend = $(legendId);
  const hiddenSet = UI.hiddenSeries[svgId] || new Set();

  const prepared = rawSets
    .map((s, idx) => ({
      ...s,
      color: s.color || PALETTE[idx % PALETTE.length],
      data: sliceByDays(s.data || [], UI.rangeDays),
    }))
    .filter((s) => s.data.length > 1);

  if (!prepared.length) {
    svg.innerHTML = `<text x="325" y="112" text-anchor="middle">No verified series loaded</text>`;
    legend.innerHTML = "";
    delete CHART_META[svgId];
    return;
  }

  let visible = prepared.filter((s) => !hiddenSet.has(s.name));
  if (!visible.length) {
    visible = [prepared[0]];
    hiddenSet.delete(prepared[0].name);
  }

  if (rebase) {
    const commonStart = visible.map((s) => s.data[0][0]).sort().at(-1);
    visible = visible
      .map((s) => {
        const sub = s.data.filter((p) => p[0] >= commonStart);
        if (sub.length < 2 || !sub[0][1]) return { ...s, data: [] };
        const base = sub[0][1];
        return { ...s, data: sub.map((p) => [p[0], (p[1] / base) * 100]) };
      })
      .filter((s) => s.data.length > 1);
  }

  const pts = visible.flatMap((s) => s.data);
  if (!pts.length) {
    svg.innerHTML = `<text x="325" y="112" text-anchor="middle">Insufficient overlapping dates</text>`;
    delete CHART_META[svgId];
    return;
  }

  const padL = 56;
  const padR = 636;
  const padT = 18;
  const padB = 194;
  const width = padR - padL;
  const height = padB - padT;

  const ts = pts.map((p) => Date.parse(p[0]));
  const vs = pts.map((p) => p[1]);
  const x0 = Math.min(...ts);
  const x1 = Math.max(...ts);
  let y0 = Math.min(...vs);
  let y1 = Math.max(...vs);
  if (zeroLine) {
    y0 = Math.min(y0, 0);
    y1 = Math.max(y1, 0);
  }
  const yPad = Math.max((y1 - y0) * 0.09, 0.05);
  y0 -= yPad;
  y1 += yPad;

  const sx = (t) => padL + ((t - x0) / (x1 - x0 || 1)) * width;
  const sy = (v) => padB - ((v - y0) / (y1 - y0 || 1)) * height;

  let html = "";

  // Horizontal gridlines & Y ticks
  for (let i = 0; i <= 4; i++) {
    const v = y0 + ((y1 - y0) * i) / 4;
    const Y = sy(v);
    html += `<line x1="${padL}" x2="${padR}" y1="${Y.toFixed(1)}" y2="${Y.toFixed(1)}" stroke="#1d2c3f" stroke-width="1"/>`;
    html += `<text x="${padL - 8}" y="${(Y + 3.5).toFixed(1)}" text-anchor="end">${fmt(v, digits > 1 ? 1 : digits)}</text>`;
  }

  // Optional zero reference line
  if (zeroLine && y0 < 0 && y1 > 0) {
    const yZero = sy(0);
    html += `<line x1="${padL}" x2="${padR}" y1="${yZero.toFixed(1)}" y2="${yZero.toFixed(1)}" stroke="#46607d" stroke-dasharray="4 4" stroke-width="1.2"/>`;
  }

  // X-axis date labels
  for (let i = 0; i <= 3; i++) {
    const t = x0 + ((x1 - x0) * i) / 3;
    const anchor = i === 0 ? "start" : i === 3 ? "end" : "middle";
    html += `<text x="${(padL + (i * width) / 3).toFixed(1)}" y="214" text-anchor="${anchor}">${new Date(t).toISOString().slice(5, 10)}</text>`;
  }

  // Series paths
  for (const s of visible) {
    const dash = s.dashed ? ' stroke-dasharray="5 4"' : "";
    const dPath = s.data
      .map((p, idx) => `${idx ? "L" : "M"}${sx(Date.parse(p[0])).toFixed(1)},${sy(p[1]).toFixed(1)}`)
      .join(" ");
    html += `<path d="${dPath}" fill="none" stroke="${s.color}" stroke-width="${s.dashed ? 1.6 : 2}"${dash}/>`;
    const last = s.data[s.data.length - 1];
    html += `<circle cx="${sx(Date.parse(last[0])).toFixed(1)}" cy="${sy(last[1]).toFixed(1)}" r="3" fill="${s.color}"/>`;
  }

  // Crosshair overlay layer (updated dynamically on hover)
  html += `<g class="crosshair-layer"></g>`;
  svg.innerHTML = html;

  // Store metadata for hover interaction
  const allDates = Array.from(new Set(visible.flatMap((s) => s.data.map((p) => p[0])))).sort();
  CHART_META[svgId] = {
    visible,
    allDates,
    padL,
    padR,
    padT,
    padB,
    sx,
    sy,
    unit,
    digits,
  };

  // Clickable legend pills
  legend.innerHTML = prepared
    .map((s) => {
      const isOff = hiddenSet.has(s.name);
      return `<button type="button" class="legend-item ${isOff ? "off" : ""}" data-chart="${esc(svgId)}" data-series="${esc(s.name)}">
        <i class="dot" style="background:${s.color}"></i>${esc(s.name)}
      </button>`;
    })
    .join("");
}

function attachChartHover(svgId) {
  const svg = $(svgId);
  const tooltip = $("chartTooltip");

  svg.addEventListener("mousemove", (evt) => {
    const meta = CHART_META[svgId];
    if (!meta || !meta.allDates.length) return;

    const rect = svg.getBoundingClientRect();
    const viewX = ((evt.clientX - rect.left) / rect.width) * 650;
    if (viewX < meta.padL - 8 || viewX > meta.padR + 8) {
      hideTooltip(svgId);
      return;
    }

    // Find nearest date
    let bestDate = meta.allDates[0];
    let bestDist = Infinity;
    for (const dt of meta.allDates) {
      const dx = Math.abs(meta.sx(Date.parse(dt)) - viewX);
      if (dx < bestDist) {
        bestDist = dx;
        bestDate = dt;
      }
    }

    const xPos = meta.sx(Date.parse(bestDate));
    let layerHtml = `<line x1="${xPos.toFixed(1)}" x2="${xPos.toFixed(1)}" y1="${meta.padT}" y2="${meta.padB}" stroke="#5b7899" stroke-dasharray="3 3" stroke-width="1"/>`;
    const rows = [];

    for (const s of meta.visible) {
      // Exact date match, or nearest prior observation (useful for sparse CDS)
      let matched = null;
      for (let i = s.data.length - 1; i >= 0; i--) {
        if (s.data[i][0] <= bestDate) {
          matched = s.data[i];
          break;
        }
      }
      if (!matched) continue;
      const isExact = matched[0] === bestDate;
      if (isExact) {
        const yPos = meta.sy(matched[1]);
        layerHtml += `<circle cx="${xPos.toFixed(1)}" cy="${yPos.toFixed(1)}" r="4.2" fill="${s.color}" stroke="#080d14" stroke-width="1.5"/>`;
      }
      rows.push({
        name: s.name,
        color: s.color,
        value: matched[1],
        note: isExact ? "" : ` (${matched[0].slice(5)})`,
      });
    }

    const layer = svg.querySelector(".crosshair-layer");
    if (layer) layer.innerHTML = layerHtml;

    tooltip.innerHTML = `
      <div class="tt-date">${esc(bestDate)}</div>
      ${rows
        .map(
          (r) => `<div class="tt-row">
            <span class="tt-name"><i class="dot" style="background:${r.color}"></i>${esc(r.name)}${esc(r.note)}</span>
            <span class="tt-val">${fmt(r.value, meta.digits)}${esc(meta.unit)}</span>
          </div>`
        )
        .join("")}
    `;
    tooltip.classList.remove("hidden");

    const ttW = tooltip.offsetWidth || 180;
    const ttH = tooltip.offsetHeight || 100;
    let left = evt.clientX + 14;
    let top = evt.clientY - ttH / 2;
    if (left + ttW > window.innerWidth - 12) left = evt.clientX - ttW - 14;
    if (top < 12) top = 12;
    if (top + ttH > window.innerHeight - 12) top = window.innerHeight - ttH - 12;
    tooltip.style.left = `${left}px`;
    tooltip.style.top = `${top}px`;
  });

  svg.addEventListener("mouseleave", () => hideTooltip(svgId));
}

function hideTooltip(svgId) {
  const svg = $(svgId);
  const layer = svg?.querySelector(".crosshair-layer");
  if (layer) layer.innerHTML = "";
  $("chartTooltip").classList.add("hidden");
}

/* Main Dashboard Render */
function renderBBGauge(b) {
  const el = $("bbGauge");
  if (!b || b.low == null || b.high == null || b.current == null) {
    el.classList.add("hidden");
    return;
  }
  el.classList.remove("hidden");
  const span = Math.max(b.high - b.low, 1);
  const pct = Math.max(0, Math.min(100, ((b.current - b.low) / span) * 100));
  const targetPct = b.target != null ? Math.max(0, Math.min(100, ((b.target - b.low) / span) * 100)) : null;

  el.innerHTML = `
    <div class="bb-gauge-top">
      <span>BB OAS 20d range (${esc(b.date)})</span>
      <strong>${fmt(b.current, 0)} bp</strong>
    </div>
    <div class="bb-track">
      <div class="bb-fill" style="width:${pct.toFixed(1)}%"></div>
      ${targetPct !== null ? `<div class="bb-target" style="left:${targetPct.toFixed(1)}%" title="Approx. joint A/B level: ${fmt(b.target, 1)} bp"></div>` : ""}
      <div class="bb-marker" style="left:${pct.toFixed(1)}%" title="Current BB OAS: ${fmt(b.current, 0)} bp"></div>
    </div>
    <div class="bb-gauge-bottom">
      <span>Low ${fmt(b.low, 0)}</span>
      <span>Retrace ${b.retracement != null ? fmt(b.retracement, 1) + "%" : "n/a"}</span>
      <span>High ${fmt(b.high, 0)}</span>
    </div>
  `;
}

function renderEquityTable(s) {
  let rows = (s.equity || []).slice();
  if (UI.tapeFilter !== "all") {
    rows = rows.filter((r) => (r.group || "benchmark") === UI.tapeFilter);
  }

  if (UI.sortCol) {
    const dir = UI.sortDir === "asc" ? 1 : -1;
    rows.sort((a, b) => {
      const getVal = (item) => {
        if (UI.sortCol === "quote_val") return item.quote?.value ?? null;
        return item[UI.sortCol];
      };
      const av = getVal(a);
      const bv = getVal(b);
      if (av == null && bv == null) return 0;
      if (av == null) return 1;
      if (bv == null) return -1;
      if (typeof av === "string") return av.localeCompare(bv) * dir;
      if (typeof av === "boolean") return (Number(av) - Number(bv)) * dir;
      return (av - bv) * dir;
    });
  }

  $("equity").innerHTML =
    rows
      .map((v) => {
        const flags = [];
        if (v.stale) flags.push("stale/delayed");
        if (v.gap_truncated_after) flags.push(`truncated after gap ${v.gap_truncated_after}`);
        const dateWarn = flags.length ? ` <span class="unknown" title="${esc(flags.join("; "))}">!</span>` : "";
        const isVolIdx = v.group === "volatility";
        const volNa = '<span class="muted" title="Volatility index level — excluded from equity RV/RI gates">—</span>';
        return `<tr class="${v.stale ? "dim" : ""}">
          ${cell(extLink(v.symbol, v.source))}
          ${cell(fmt(v.quote?.value))}
          ${cell(v.quote?.time ? esc(v.quote.time.slice(5, 16).replace("T", " ")) : "—", "muted")}
          ${cell(esc(v.date) + dateWarn)}
          ${cell(v.r5 != null ? signed(v.r5) + "%" : "—", !isVolIdx && v.r5 < 0 ? "pass" : !isVolIdx && v.r5 > 0 ? "fail" : "")}
          ${cell(v.r20 != null ? signed(v.r20) + "%" : "—", !isVolIdx && v.r20 < 0 ? "pass" : !isVolIdx && v.r20 > 0 ? "fail" : "")}
          ${cell(v.rebound != null ? fmt(v.rebound, 1) + "%" : "—")}
          ${cell(isVolIdx ? volNa : v.rv != null ? fmt(v.rv, 1) + "%" : "—")}
          ${cell(isVolIdx ? volNa : v.baseline != null ? fmt(v.baseline, 1) + "%" : "—", "muted")}
          ${cell(isVolIdx ? volNa : v.ratio != null ? fmt(v.ratio, 2) + "×" : "—", !isVolIdx && v.ratio >= 1.5 ? "pass" : "")}
          ${cell(isVolIdx ? volNa : signed(v.ri))}
          ${cell(isVolIdx ? volNa : fmt(v.ri_rank, 0), !isVolIdx && v.ri_rank >= 90 ? "pass" : "")}
          ${cell(
            isVolIdx
              ? volNa
              : v.persistent == null
              ? "—"
              : `<span class="badge ${v.persistent ? "badge-danger" : "badge-ok"}">${v.persistent ? "YES" : "NO"}${v.ri_pass_days != null ? ` (${v.ri_pass_days}/5)` : ""}</span>`
          )}
          ${cell(isVolIdx ? volNa : v.overnight != null ? fmt(v.overnight, 1) + "%" : "—")}
        </tr>`;
      })
      .join("") || emptyRow(14);

  document.querySelectorAll("#equityTable th.sortable").forEach((th) => {
    th.classList.remove("sort-asc", "sort-desc");
    if (th.dataset.sort === UI.sortCol) {
      th.classList.add(UI.sortDir === "asc" ? "sort-asc" : "sort-desc");
    }
  });
}

function renderCharts(s) {
  const buildSets = (names) =>
    names.map((name, i) => ({
      name,
      data: s.charts?.[name] || [],
      color: PALETTE[i % PALETTE.length],
    }));

  renderChart("creditChart", "creditLegend", buildSets(["BB", "HY", "BBB", "AA"]), {
    unit: " bp",
    digits: 0,
  });

  const cdsNames =
    UI.cdsGroup === "ai"
      ? ["CDS CRWV", "CDS ORCL"]
      : UI.cdsGroup === "hyperscalers"
      ? ["CDS MSFT", "CDS GOOGL", "CDS AMZN", "CDS META", "CDS NVDA"]
      : ["CDS CRWV", "CDS ORCL", "CDS MSFT", "CDS GOOGL", "CDS AMZN", "CDS META", "CDS NVDA"];

  renderChart("cdsChart", "cdsLegend", buildSets(cdsNames), {
    unit: " bp",
    digits: 1,
  });

  renderChart("equityChart", "equityLegend", buildSets(["QQQ", "SOXX", "AI basket", "SPY", "IWM"]), {
    rebase: true,
    digits: 1,
  });

  if (UI.volMode === "ri") {
    $("volSubtitle").textContent = "/ percentage points (RV20 − Parkinson)";
    $("volFoot").textContent =
      "Residual Intensity (RI) = 20-session close-to-close vol minus Parkinson range vol. Gate D requires RI > 0 and ≥90th percentile in 3 of 5 sessions.";
    renderChart(
      "volChart",
      "volLegend",
      [{ name: "SOXX RI", data: s.charts?.["SOXX RI"] || [], color: PALETTE[2] }],
      { zeroLine: true, unit: " pp", digits: 2 }
    );
  } else {
    $("volSubtitle").textContent = "/ annualized %";
    $("volFoot").textContent =
      "20-session close-to-close realized volatility; proxy threshold = 1.5 × prior 60-reading median.";
    const rv = s.charts?.["SOXX RV"] || [];
    const soxx = (s.equity || []).find((v) => v.symbol === "SOXX");
    const thresholdSeries =
      soxx?.baseline != null && rv.length
        ? rv.map((p) => [p[0], Number((soxx.baseline * 1.5).toFixed(2))])
        : [];
    renderChart(
      "volChart",
      "volLegend",
      [
        { name: "SOXX RV20", data: rv, color: PALETTE[0] },
        { name: "1.5× proxy threshold", data: thresholdSeries, color: PALETTE[1], dashed: true },
      ],
      { unit: "%", digits: 1 }
    );
  }

  renderOptionsPanel(s);
}

function renderOptionsPanel(s) {
  const sec = $("optionsSection");
  const allRows = s.options || [];
  if (!allRows.length) {
    sec.classList.add("hidden");
    return;
  }
  sec.classList.remove("hidden");

  const summary = s.options_summary || {};
  const parts = [];
  if (summary.count) parts.push(`${summary.inverted_count || 0} / ${summary.count} inverted`);
  if (summary.ai_median_iv30 != null) parts.push(`AI median IV30 ${fmt(summary.ai_median_iv30, 1)}%`);
  if (summary.date) parts.push(`as of ${summary.date}`);
  $("optionsSummary").textContent = parts.length ? parts.join(" · ") : "Diagnostic options cockpit";

  const aiSet = new Set(["CRWV", "IREN", "NBIS", "APLD", "ORCL"]);
  const filteredRows =
    UI.optionsGroup === "ai"
      ? allRows.filter((r) => aiSet.has(r.symbol))
      : UI.optionsGroup === "bench"
      ? allRows.filter((r) => !aiSet.has(r.symbol))
      : allRows;

  const prefixMap = { iv30: "IV30", ts: "TS", vrp: "VRP" };
  const subtitleMap = {
    iv30: "/ 30d constant-maturity ATM IV %",
    ts: "/ 90d vs 30d term structure % (negative = inverted)",
    vrp: "/ monthly VRP (negative = RV > IV)",
  };
  const optCfg = {
    iv30: { unit: "%", digits: 1, zeroLine: false },
    ts: { unit: "%", digits: 1, zeroLine: true },
    vrp: { unit: "", digits: 2, zeroLine: true },
  }[UI.optionsMetric];

  $("optionsSubtitle").textContent = subtitleMap[UI.optionsMetric] || "";
  const prefix = prefixMap[UI.optionsMetric] || "IV30";
  const chartSets = filteredRows.map((r, i) => ({
    name: r.symbol,
    data: s.charts?.[`${prefix} ${r.symbol}`] || [],
    color: PALETTE[i % PALETTE.length],
  }));
  renderChart("optionsChart", "optionsLegend", chartSets, optCfg);

  $("optionsBody").innerHTML =
    filteredRows
      .map((r) => {
        const curveBadge = r.inverted
          ? '<span class="badge badge-danger">INVERTED</span>'
          : '<span class="badge badge-ok">CONTANGO</span>';
        const vrpCls = r.vrp_m != null ? (r.vrp_m < 0 ? "pass" : "fail") : "";
        const ts30Cls = r.ts_30_10 != null && r.ts_30_10 < 0 ? "pass" : "";
        const ts90Cls = r.ts_90_30 != null && r.ts_90_30 < 0 ? "pass" : "";
        const chgCls = r.iv30_1w != null ? (r.iv30_1w > 0 ? "pass" : r.iv30_1w < 0 ? "fail" : "") : "";
        return `<tr class="${r.stale ? "dim" : ""}">
          ${cell(extLink(r.symbol, r.source))}
          ${cell(esc(r.date), "muted")}
          ${cell(r.iv10 != null ? fmt(r.iv10, 1) + "%" : "—")}
          ${cell(r.iv30 != null ? fmt(r.iv30, 1) + "%" : "—")}
          ${cell(r.iv90 != null ? fmt(r.iv90, 1) + "%" : "—")}
          ${cell(r.iv6m != null ? fmt(r.iv6m, 1) + "%" : "—", "muted")}
          ${cell(r.iv30_1w != null ? signed(r.iv30_1w, 1) + " pp" : "—", chgCls)}
          ${cell(r.ts_30_10 != null ? signed(r.ts_30_10, 1) + "%" : "—", ts30Cls)}
          ${cell(r.ts_90_30 != null ? signed(r.ts_90_30, 1) + "%" : "—", ts90Cls)}
          ${cell(curveBadge)}
          ${cell(r.rv30 != null ? fmt(r.rv30, 1) + "%" : "—", "muted")}
          ${cell(r.vrp_m != null ? signed(r.vrp_m, 2) : "—", vrpCls)}
        </tr>`;
      })
      .join("") || emptyRow(12, "No options cockpit rows in selected group.");
}

function render(s) {
  UI.state = s;

  if (s.version) {
    $("versionBadge").textContent = `v${s.version}`;
  }

  // Connection pill
  const conn = $("connection");
  if (UI.hostedMode) {
    conn.textContent = "LIVE SNAPSHOT";
    conn.className = "pill fail";
  } else if (s.scanning) {
    conn.textContent = "SCANNING…";
    conn.className = "pill neutral";
  } else if (s.phase === "error") {
    conn.textContent = "SCAN ERROR";
    conn.className = "pill pass";
  } else if (s.phase === "starting") {
    conn.textContent = "FETCHING";
    conn.className = "pill unknown";
  } else {
    conn.textContent = "LOCAL FEED";
    conn.className = "pill fail";
  }

  // Verdict panel
  const vp = $("verdictPanel");
  vp.className = `panel verdict-panel severity-${s.severity || "incomplete"}`;
  $("verdict").textContent = s.verdict || "Waiting for first source retrieval";
  $("macroBadge").classList.toggle("hidden", !s.macro_confirmed);

  const latency = s.duration_ms != null ? ` · ${(s.duration_ms / 1000).toFixed(1)}s scan` : "";
  $("stamp").textContent = s.updated
    ? `Last scan ${new Date(s.updated).toLocaleString("en-US", { timeZone: "America/New_York" })} ET · Completed session ${s.completed_session || "—"} · Gate C: ${s.model_mode || "pending"}${latency}`
    : "Sources are being retrieved; no observations loaded.";

  renderBBGauge(s.bb_context);

  const notice = $("notice");
  const b = s.bb_context;
  notice.classList.toggle("notice-error", Boolean(s.fatal));
  const parts = [];
  if (s.fatal) parts.push(`Scan error: ${s.fatal}. Previous results are not a new signal.`);
  if (b) {
    if (b.retracement != null) {
      parts.push(
        `BB retracement ${fmt(b.retracement, 1)}% · 20d low/high ${fmt(b.low, 0)} / ${fmt(b.high, 0)} bp · approx. joint A/B level ${fmt(b.target, 1)} bp (strict B inequality and aligned equity rebound still required).`
      );
    } else {
      parts.push(
        `BB 20d low/high ${fmt(b.low, 0)} / ${fmt(b.high, 0)} bp · retracement undefined (20d low must precede high).`
      );
    }
  }
  parts.push("Data are not exchange-streaming quotes.");
  notice.textContent = parts.join(" ");

  // Gates A–F
  const gates = s.gates?.length
    ? s.gates
    : ["A", "B", "C", "D", "E", "F"].map((id) => ({
        id,
        name: "Awaiting data",
        status: "UNKNOWN",
        detail: "Source retrieval pending.",
        threshold: "",
      }));

  $("gates").innerHTML = gates
    .map(
      (g) => `<article class="tile gate ${statusClass(g.status)}">
        <div>
          <div class="gate-head">
            <h3>${esc(g.id)} · ${esc(g.name)}</h3>
            <span class="badge ${badgeClass(g.status)}">${esc(g.status)}</span>
          </div>
          <p class="gate-detail">${esc(g.detail)}</p>
        </div>
        ${g.threshold ? `<div class="gate-rule">${esc(g.threshold)}</div>` : ""}
      </article>`
    )
    .join("");

  // Credit Strip
  $("credit").innerHTML = ["BB", "HY", "BBB", "AA"]
    .map((name) => {
      const v = (s.credit || []).find((x) => x.name === name) || {};
      const c5Cls = v.change5 > 0 ? "pass" : v.change5 < 0 ? "fail" : "muted";
      const c20Cls = v.change20 > 0 ? "pass" : v.change20 < 0 ? "fail" : "muted";
      return `<article class="tile credit-tile ${v.stale ? "dim" : ""}">
        <h3>${extLink(`${name} OAS`, v.source)}</h3>
        <strong>${fmt(v.value, 0)} <small>bp</small></strong>
        <div class="credit-deltas">
          <span class="${c5Cls}">5d: ${signed(v.change5, 0)} bp</span>
          <span class="${c20Cls}">20d: ${signed(v.change20, 0)} bp</span>
        </div>
        <div class="sub muted">${esc(v.date)} · ${v.stale ? "STALE / fetch failed" : "daily close"}</div>
      </article>`;
    })
    .join("");

  // Rating dispersion bar
  const rg = s.rating_gaps;
  const ratingBar = $("ratingBar");
  if (rg) {
    ratingBar.classList.remove("hidden");
    ratingBar.innerHTML = `
      <span class="kicker">Cross-rating dispersion (${esc(rg.date)})</span>
      <div class="rating-items">
        <span class="rating-item muted">BB − BBB:<strong>${fmt(rg.BB_BBB, 0)} bp</strong></span>
        <span class="rating-item muted">BBB − AA:<strong>${fmt(rg.BBB_AA, 0)} bp</strong></span>
        <span class="rating-item muted">BB − AA:<strong>${fmt(rg.BB_AA, 0)} bp</strong></span>
        <span class="rating-item muted">BBB 20d Δ %ile:<strong class="${rg.BBB_rank >= 90 ? "pass" : ""}">${fmt(rg.BBB_rank, 0)}%</strong></span>
        <span class="rating-item muted">AA 20d Δ %ile:<strong class="${rg.AA_rank >= 90 ? "pass" : ""}">${fmt(rg.AA_rank, 0)}%</strong></span>
      </div>
    `;
  } else {
    ratingBar.classList.add("hidden");
  }

  // Charts & Equity Table
  renderCharts(s);
  renderEquityTable(s);

  // CDS Table
  $("cds").innerHTML =
    (s.cds || [])
      .map((v) => {
        const freshness =
          v.value == null
            ? `<span class="muted" title="${esc(v.note || "")}">UNAVAILABLE</span>`
            : v.stale
            ? `<span class="badge badge-warn">STALE (${v.age}d)</span>`
            : `<span class="badge badge-ok">Recent</span>`;
        return `<tr>
          ${cell(extLink(v.symbol, v.source))}
          ${cell(fmt(v.value, 1))}
          ${cell(signed(v.change), v.change > 0 ? "pass" : v.change < 0 ? "fail" : "")}
          ${cell(esc(v.date))}
          ${cell(esc(v.prints))}
          ${cell(freshness)}
        </tr>`;
      })
      .join("") || emptyRow(6);

  // Gate F Macro
  const ms = s.macro_summary;
  if (ms) {
    const mp = $("macroProgress");
    mp.textContent = `${ms.confirmed} / ${ms.required} confirmed · ${ms.unknown} unknown`;
    mp.className = `badge ${ms.confirmed >= ms.required ? "badge-danger" : ms.unknown > 0 ? "badge-warn" : "badge-ok"}`;
  }

  $("macro").innerHTML =
    (s.macro || [])
      .map((v) => {
        const obsLabel = v.date
          ? `${esc(v.date)}${v.stale ? ` <span class="unknown" title="Expired (${v.age_days}d old)">STALE</span>` : ""}`
          : "—";
        return `<tr>
          ${cell(extLink(v.name, v.source))}
          ${cell(v.value != null ? `${fmt(v.value, 2)} ${esc(v.unit)}` : "—")}
          ${cell(esc(v.trigger), "muted")}
          ${cell(obsLabel)}
          ${cell(`<span class="badge ${badgeClass(v.status)}">${esc(v.status)}</span>`)}
        </tr>`;
      })
      .join("") || emptyRow(5);

  const tx = s.tax || {};
  const missingCpi = tx.missing_cpi_months?.length
    ? ` · CPIAUCNS missing ${tx.missing_cpi_months.join(", ")}`
    : "";
  const realQualifier =
    tx.real != null && (tx.real_date && tx.real_date !== tx.date || (tx.deflator && tx.deflator !== "CPIAUCNS"))
      ? ` (through ${tx.real_date || tx.date}${tx.deflator ? ` via ${tx.deflator}` : ""})`
      : "";
  $("tax").textContent = tx.date
    ? `Treasury 13-week YoY (through ${tx.date}): nominal ${fmt(tx.nominal)}%, real ${fmt(tx.real)}%${realQualifier}${missingCpi}.`
    : "Treasury 13-week withholding tax: awaiting complete Fiscal Data window.";

  // Supplementary Labor Context
  $("laborContext").innerHTML =
    (s.labor_context || [])
      .map(
        (v) => `<tr class="${v.stale ? "dim" : ""}">
          ${cell(extLink(v.name, v.source))}
          ${cell(`${fmt(v.value, 2)} ${esc(v.unit)}`)}
          ${cell(v.change3m != null ? `${signed(v.change3m, 2)} ${esc(v.unit)}` : "—", "muted")}
          ${cell(esc(v.date), "muted")}
        </tr>`
      )
      .join("") || emptyRow(4, "Labor context series pending.");

  // Merton Structural Risk
  const mv = s.merton_validation;
  if (mv) {
    $("mertonSummary").textContent = !mv.exists
      ? "issuer_inputs.csv not found · Gate C using volatility proxy"
      : mv.total_rows === 0
      ? "issuer_inputs.csv has headers only · Gate C using volatility proxy"
      : `${mv.valid_rows}/${mv.total_rows} valid CSV rows · covered: ${mv.covered_symbols.join(", ") || "none"}`;
  }

  $("dd").innerHTML =
    (s.dd || [])
      .map((v) =>
        v.error
          ? `<tr>${cell(esc(v.symbol))}<td colspan="9" class="left muted">${esc(v.error)}</td></tr>`
          : `<tr>
              ${cell(extLink(v.symbol, v.source))}
              ${cell(fmt(v.V))}
              ${cell(fmt(v.asset_vol))}
              ${cell(fmt(v.dd), v.dd < 2 ? "pass" : "")}
              ${cell(
                v.dd_iv != null
                  ? `<span title="Implied-vol Merton DD using Moontower 6m ATM IV (${fmt(v.iv6m, 1)}%)">${fmt(v.dd_iv)}</span>`
                  : "—",
                v.dd_iv != null && v.dd_iv < 2 ? "pass" : "muted"
              )}
              ${cell(fmt(v.d2))}
              ${cell(fmt(v.prior_dd), "muted")}
              ${cell(signed(v.change, 2), v.change <= -0.5 ? "pass" : v.change < 0 ? "unknown" : "fail")}
              ${cell(esc(v.filed_date), "muted")}
              ${cell(`<span title="${esc(v.notes || "")}">${esc(v.date)}</span>`)}
            </tr>`
      )
      .join("") || emptyRow(10, "No audited issuer inputs loaded. Gate C uses the volatility proxy when available.");

  // Data Health & Cache
  const errEntries = Object.entries(s.errors || {});
  const cacheEntries = Object.entries(s.cache_meta || {});
  const okCount = cacheEntries.filter(([, meta]) => meta.ok).length;
  $("healthSummary").textContent = `${okCount} healthy · ${errEntries.length} failed · ${cacheEntries.length} cached`;

  let healthHtml = "";
  if (errEntries.length) {
    healthHtml += `<details open>
      <summary class="pass">Failed sources (${errEntries.length})</summary>
      <div class="scroll tight">
        <table>
          <thead><tr><th>Feed</th><th class="left">Error</th></tr></thead>
          <tbody>
            ${errEntries
              .map(([k, v]) => `<tr><td>${esc(k)}</td><td class="left wrap-cell muted">${esc(v)}</td></tr>`)
              .join("")}
          </tbody>
        </table>
      </div>
    </details>`;
  }

  if (cacheEntries.length) {
    healthHtml += `<details class="tight">
      <summary>Feed cache &amp; retrieval status (${cacheEntries.length})</summary>
      <div class="scroll tight">
        <table>
          <thead><tr><th>Feed</th><th>Status</th><th>Last retrieved ET</th><th>TTL</th><th>Next fetch</th></tr></thead>
          <tbody>
            ${cacheEntries
              .sort((a, b) => a[0].localeCompare(b[0]))
              .map(
                ([k, m]) => `<tr>
                  <td>${esc(k)}</td>
                  <td><span class="badge ${m.ok ? "badge-ok" : "badge-danger"}">${m.ok ? "OK" : "FAILED"}</span></td>
                  <td class="muted">${esc(m.fetched_at ? m.fetched_at.slice(0, 19).replace("T", " ") : "—")}</td>
                  <td class="muted">${formatTtl(m.ttl)}</td>
                  <td class="muted">${m.expires_in === 0 ? "due" : formatTtl(m.expires_in)}</td>
                </tr>`
              )
              .join("")}
          </tbody>
        </table>
      </div>
    </details>`;
  } else {
    healthHtml += `<p class="muted sub">No feeds cached yet.</p>`;
  }
  $("health").innerHTML = healthHtml;

  // Session Scan History
  $("scanHistory").innerHTML =
    (s.scan_history || [])
      .map((entry) => {
        const mini = ["A", "B", "C", "D", "E", "F"]
          .map((id) => {
            const st = entry.gates?.[id] || "UNKNOWN";
            return `<span class="mini-g ${statusClass(st)}" title="Gate ${id}: ${st}">${id}</span>`;
          })
          .join("");
        return `<tr>
          <td class="muted">${esc(entry.updated ? entry.updated.slice(11, 19) : "—")}</td>
          <td class="left">${esc(entry.verdict)}${entry.forced ? ' <span class="badge badge-neutral">forced</span>' : ""}</td>
          <td><div class="mini-gates">${mini}</div></td>
          <td class="${entry.failed_count > 0 ? "unknown" : "muted"}">${entry.failed_count}</td>
          <td class="muted">${entry.duration_ms != null ? `${(entry.duration_ms / 1000).toFixed(1)}s` : "—"}</td>
        </tr>`;
      })
      .join("") || emptyRow(5, "No completed scans in this session yet.");
}

/* Polling & Actions */
function enterHostedMode() {
  if (UI.hostedMode) return;
  UI.hostedMode = true;
  $("modeSubtitle").textContent = "Public data · Auto-refreshed via GitHub Actions · Hosted snapshot";
  $("forceBtn").classList.add("hidden");
  $("repoLink").classList.remove("hidden");
  $("refreshBtn").textContent = "Reload snapshot";
  $("refreshBtn").title = "Fetch the latest published snapshot from GitHub Pages";
  $("pageFoot").textContent =
    "Hosted research snapshot · Auto-updated via GitHub Actions · No fabricated data, brokerage access, or automated trades.";
  if (UI.pollTimer) {
    clearInterval(UI.pollTimer);
    UI.pollTimer = setInterval(poll, 60000);
  }
}

function downloadBlob(filename, content, mime) {
  const blob = new Blob([content], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function fetchStaticSnapshot() {
  const resp = await fetch(`./data/state.json?t=${Date.now()}`, { cache: "no-store" });
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return resp.json();
}

async function poll() {
  if (UI.hostedMode) {
    try {
      render(await fetchStaticSnapshot());
    } catch (err) {
      $("connection").textContent = "SNAPSHOT ERROR";
      $("connection").className = "pill pass";
    }
    return;
  }

  try {
    const resp = await fetch("./api/state", { cache: "no-store" });
    const ct = resp.headers.get("content-type") || "";
    if (!resp.ok || !ct.includes("application/json")) {
      throw new Error(`HTTP ${resp.status}`);
    }
    render(await resp.json());
  } catch (localErr) {
    // Automatically fall back to static hosted snapshot (e.g. GitHub Pages)
    try {
      const snapshot = await fetchStaticSnapshot();
      enterHostedMode();
      render(snapshot);
    } catch (staticErr) {
      $("connection").textContent = "SERVER OFFLINE";
      $("connection").className = "pill pass";
      $("verdict").textContent = "Disconnected — display is not live";
      $("stamp").textContent = "Start dashboard.py or start-windows.bat to reconnect.";
    }
  }
}

async function triggerRefresh(force) {
  const btn = force ? $("forceBtn") : $("refreshBtn");
  const orig = btn.textContent;
  btn.disabled = true;

  if (UI.hostedMode) {
    btn.textContent = "Reloading…";
    try {
      render(await fetchStaticSnapshot());
    } finally {
      setTimeout(() => {
        btn.disabled = false;
        btn.textContent = orig;
      }, 600);
    }
    return;
  }

  btn.textContent = force ? "Forcing…" : "Queued…";
  try {
    const resp = await fetch(`./api/refresh${force ? "?force=1" : ""}`, { method: "POST" });
    if (resp.status === 429) {
      const data = await resp.json().catch(() => ({}));
      btn.textContent = data.message ? "Cooldown" : "Wait";
    }
  } finally {
    setTimeout(() => {
      btn.disabled = false;
      btn.textContent = orig;
      poll();
    }, 2200);
  }
}

async function validateCsv() {
  const box = $("mertonValidationBox");
  box.classList.remove("hidden", "ok", "err");

  if (UI.hostedMode) {
    const mv = UI.state?.merton_validation;
    box.classList.add(mv && !mv.ok ? "err" : "ok");
    if (mv && mv.total_rows > 0) {
      box.innerHTML = `<strong>Hosted snapshot validation:</strong> ${mv.valid_rows}/${mv.total_rows} audited SEC rows covering ${esc(mv.covered_symbols.join(", "))}. Edit <code>issuer_inputs.csv</code> locally to customize.`;
    } else {
      box.innerHTML =
        '<strong>Hosted read-only view:</strong> Download the template above or clone the <a href="https://github.com/21e8-miner/robertson-monitor" target="_blank" rel="noopener noreferrer">GitHub repository</a> to customize <code>issuer_inputs.csv</code> locally.';
    }
    return;
  }

  box.textContent = "Validating issuer_inputs.csv…";
  try {
    const resp = await fetch("./api/merton/validate", { method: "POST" });
    const data = await resp.json();
    box.classList.add(data.ok ? "ok" : "err");
    if (data.ok && data.total_rows === 0) {
      box.innerHTML =
        "<strong>Schema valid (0 rows).</strong> Add audited SEC 10-K/10-Q rows to <code>issuer_inputs.csv</code> to activate Merton DD mode for Gate C (≥3 issuers required).";
    } else if (data.ok) {
      box.innerHTML = `<strong>Validation passed:</strong> ${data.valid_rows} row(s) covering ${esc(data.covered_symbols.join(", "))}.`;
    } else {
      box.innerHTML = `<strong>Validation found ${data.issues.length} issue(s):</strong><ul>${data.issues
        .map((i) => `<li>${esc(i)}</li>`)
        .join("")}</ul>`;
    }
  } catch (err) {
    box.classList.add("err");
    box.textContent = `Validation request failed: ${err}`;
  }
}

/* Event Wiring */
function bindEvents() {
  $("refreshBtn").addEventListener("click", () => triggerRefresh(false));
  $("forceBtn").addEventListener("click", () => triggerRefresh(true));
  $("validateCsvBtn").addEventListener("click", validateCsv);

  $("exportLink").addEventListener("click", (e) => {
    if (!UI.hostedMode || !UI.state) return;
    e.preventDefault();
    const stamp = new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
    downloadBlob(
      `robertson-snapshot-${stamp}.json`,
      JSON.stringify(UI.state, null, 2),
      "application/json;charset=utf-8"
    );
  });

  $("templateLink").addEventListener("click", (e) => {
    if (!UI.hostedMode) return;
    e.preventDefault();
    downloadBlob("issuer_inputs.csv", MERTON_CSV_HEADER, "text/csv;charset=utf-8");
  });

  $("rangeSelector").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-range]");
    if (!btn) return;
    UI.rangeDays = Number(btn.dataset.range);
    $("rangeSelector").querySelectorAll(".seg").forEach((b) => b.classList.toggle("active", b === btn));
    if (UI.state) renderCharts(UI.state);
  });

  $("cdsGroupSelector").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-group]");
    if (!btn) return;
    UI.cdsGroup = btn.dataset.group;
    $("cdsGroupSelector").querySelectorAll(".seg").forEach((b) => b.classList.toggle("active", b === btn));
    if (UI.state) renderCharts(UI.state);
  });

  $("volModeSelector").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-mode]");
    if (!btn) return;
    UI.volMode = btn.dataset.mode;
    $("volModeSelector").querySelectorAll(".seg").forEach((b) => b.classList.toggle("active", b === btn));
    if (UI.state) renderCharts(UI.state);
  });

  $("optionsMetricSelector").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-metric]");
    if (!btn) return;
    UI.optionsMetric = btn.dataset.metric;
    $("optionsMetricSelector").querySelectorAll(".seg").forEach((b) => b.classList.toggle("active", b === btn));
    if (UI.state) renderOptionsPanel(UI.state);
  });

  $("optionsGroupSelector").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-group]");
    if (!btn) return;
    UI.optionsGroup = btn.dataset.group;
    $("optionsGroupSelector").querySelectorAll(".seg").forEach((b) => b.classList.toggle("active", b === btn));
    if (UI.state) renderOptionsPanel(UI.state);
  });

  $("tapeFilter").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-filter]");
    if (!btn) return;
    UI.tapeFilter = btn.dataset.filter;
    $("tapeFilter").querySelectorAll(".seg").forEach((b) => b.classList.toggle("active", b === btn));
    if (UI.state) renderEquityTable(UI.state);
  });

  document.querySelectorAll("#equityTable th.sortable").forEach((th) => {
    th.addEventListener("click", () => {
      const col = th.dataset.sort;
      if (UI.sortCol === col) {
        UI.sortDir = UI.sortDir === "desc" ? "asc" : "desc";
      } else {
        UI.sortCol = col;
        UI.sortDir = col === "symbol" || col === "date" ? "asc" : "desc";
      }
      if (UI.state) renderEquityTable(UI.state);
    });
  });

  // Delegated legend toggles
  document.addEventListener("click", (e) => {
    const item = e.target.closest(".legend-item[data-chart]");
    if (!item) return;
    const chartId = item.dataset.chart;
    const seriesName = item.dataset.series;
    const set = UI.hiddenSeries[chartId];
    if (!set) return;
    if (set.has(seriesName)) set.delete(seriesName);
    else set.add(seriesName);
    if (UI.state) renderCharts(UI.state);
  });

  ["creditChart", "cdsChart", "equityChart", "volChart", "optionsChart"].forEach(attachChartHover);
}

function updateClock() {
  $("clock").textContent =
    new Date().toLocaleTimeString("en-US", { timeZone: "America/New_York" }) + " ET";
}

function isLocalHost() {
  const host = window.location.hostname;
  return host === "127.0.0.1" || host === "localhost" || host === "::1" || host === "";
}

bindEvents();
updateClock();
setInterval(updateClock, 1000);
if (!isLocalHost()) {
  enterHostedMode();
}
poll();
UI.pollTimer = setInterval(poll, UI.hostedMode ? 60000 : 5000);
