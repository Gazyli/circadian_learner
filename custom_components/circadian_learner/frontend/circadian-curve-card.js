/**
 * Circadian Curve Card — plots a Circadian Learner zone's base curve, the learned
 * (adapted) curve and the stored override points. No dependencies, no build step.
 *
 * Served by the integration and loaded automatically (see __init__.py).
 *
 *   type: custom:circadian-curve-card
 *   entity: switch.living_room_adaptive_lighting   # any entity of the zone (optional
 *                                                  # if only one zone exists)
 *   x_axis: time            # time | phase
 *   y_axis: auto            # auto (fit to data) | full (0–100 %, zone Kelvin range)
 *   charts: [brightness, kelvin]
 *   show_points: true
 *   title: Living room      # defaults to the zone name
 */

const CARD_TAG = "circadian-curve-card";
const WS_SUBSCRIBE = "circadian_learner/subscribe_curve";
const CHART_HEIGHT = 190;
const MARGIN = { top: 10, right: 14, bottom: 24, left: 46 };
const POINT_HIT_PX = 8;

const CHARTS = {
  brightness: {
    title: "Brightness",
    unit: "%",
    base: "base_brightness",
    adapted: "adapted_brightness",
    points: "brightness_points",
    color: "var(--circadian-brightness-color, var(--primary-color))",
    fmt: (v) => `${Math.round(v)} %`,
    fmtDelta: (v) => `${v >= 0 ? "+" : "−"}${Math.abs(v).toFixed(1)} %`,
    fullDomain: () => [0, 100],
    autoMinSpan: 10,
    bounds: [0, 100],
  },
  kelvin: {
    title: "Color temperature",
    unit: "K",
    base: "base_kelvin",
    adapted: "adapted_kelvin",
    points: "kelvin_points",
    color: "var(--circadian-kelvin-color, #e08a2c)",
    fmt: (v) => `${Math.round(v)} K`,
    fmtDelta: (v) => `${v >= 0 ? "+" : "−"}${Math.round(Math.abs(v))} K`,
    fullDomain: (payload, values) => {
      const lo = Math.min(payload.config.min_kelvin, ...values);
      const hi = Math.max(payload.config.max_kelvin, ...values);
      return [Math.floor((lo - 100) / 500) * 500, Math.ceil((hi + 100) / 500) * 500];
    },
    autoMinSpan: 500,
    bounds: [0, Infinity],
  },
};

const PHASE_TICKS = [
  [0, "dawn"],
  [0.25, "0.25"],
  [0.5, "dusk"],
  [0.75, "0.75"],
  [1, "dawn"],
];

const esc = (s) =>
  String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

class CircadianCurveCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._payload = null;
    this._error = null;
    this._unsubPromise = null;
    this._width = 0;
    this._charts = []; // per rendered chart: geometry + data used for hover
  }

  // ---- Lovelace API -------------------------------------------------------

  setConfig(config) {
    const charts = config.charts ?? ["brightness", "kelvin"];
    for (const c of charts) {
      if (!CHARTS[c]) throw new Error(`Unknown chart '${c}' (use brightness, kelvin)`);
    }
    if (config.x_axis && !["time", "phase"].includes(config.x_axis)) {
      throw new Error("x_axis must be 'time' or 'phase'");
    }
    if (config.y_axis && !["auto", "full"].includes(config.y_axis)) {
      throw new Error("y_axis must be 'auto' or 'full'");
    }
    const targetChanged =
      this._config && (this._config.entity !== config.entity || this._config.entry_id !== config.entry_id);
    this._config = { show_points: true, y_axis: "auto", ...config, charts };
    this._xAxis = config.x_axis ?? "time";
    if (targetChanged) this._resubscribe();
    else if (this.isConnected) this._subscribe();
    this._render();
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first && this.isConnected) this._subscribe();
  }

  getCardSize() {
    return 1 + 4 * (this._config?.charts.length ?? 2);
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6 };
  }

  static getStubConfig(hass) {
    const entity = Object.values(hass?.entities ?? {}).find(
      (e) => e.platform === "circadian_learner" && e.entity_id.startsWith("switch.")
    );
    return entity ? { entity: entity.entity_id } : {};
  }

  // ---- Lifecycle ----------------------------------------------------------

  connectedCallback() {
    if (this._hass) this._subscribe();
    this._resizeObserver = new ResizeObserver((entries) => {
      const w = Math.round(entries[0].contentRect.width);
      if (w && w !== this._width) {
        this._width = w;
        this._render();
      }
    });
    this._resizeObserver.observe(this);
    // Move the "now" marker; after midnight ask the server for the new day.
    this._tick = setInterval(() => {
      if (this._payload && Date.now() >= this._payload.day_end) this._resubscribe();
      else this._render();
    }, 60_000);
  }

  disconnectedCallback() {
    this._unsubscribe();
    this._resizeObserver?.disconnect();
    clearInterval(this._tick);
  }

  _subscribe() {
    if (this._unsubPromise || !this._hass || !this._config) return;
    const msg = { type: WS_SUBSCRIBE };
    if (this._config.entry_id) msg.entry_id = this._config.entry_id;
    else if (this._config.entity) msg.entity_id = this._config.entity;
    this._unsubPromise = this._hass.connection.subscribeMessage((payload) => {
      this._payload = payload;
      this._error = null;
      this._render();
    }, msg);
    this._unsubPromise.catch((err) => {
      this._unsubPromise = null;
      this._error = err?.message ?? String(err);
      this._render();
    });
  }

  _unsubscribe() {
    const p = this._unsubPromise;
    this._unsubPromise = null;
    p?.then((unsub) => unsub()).catch(() => {});
  }

  _resubscribe() {
    this._unsubscribe();
    if (this.isConnected) this._subscribe();
  }

  // ---- Scales & formatting ------------------------------------------------

  _xDomain() {
    const p = this._payload;
    return this._xAxis === "time" ? [p.day_start, p.day_end] : [0, 1];
  }

  _fmtTime(ts) {
    return new Intl.DateTimeFormat(this._hass?.locale?.language, {
      hour: "2-digit",
      minute: "2-digit",
      timeZone: this._hass?.config?.time_zone,
    }).format(new Date(ts));
  }

  _xTicks() {
    if (this._xAxis === "phase") return PHASE_TICKS.map(([v, label]) => ({ v, label }));
    const { day_start, day_end } = this._payload;
    const ticks = [];
    // Every 3 h of elapsed time; on DST days the labels show the real clock time.
    for (let t = day_start; t <= day_end; t += 3 * 3600_000) {
      ticks.push({ v: t, label: t === day_end ? "24:00" : this._fmtTime(t) });
    }
    return ticks;
  }

  _nightBands() {
    const p = this._payload;
    if (this._xAxis === "phase") return [[0.5, 1]];
    if (!p.anchors) return [];
    return [
      [p.day_start, Math.min(p.anchors.dawn, p.day_end)],
      [Math.max(p.anchors.dusk, p.day_start), p.day_end],
    ].filter(([a, b]) => b > a);
  }

  _nowX() {
    if (this._xAxis === "time") {
      const now = Date.now();
      return now >= this._payload.day_start && now < this._payload.day_end ? now : null;
    }
    return this._currentPhase();
  }

  _currentPhase() {
    // Same piecewise mapping as curve.SolarAnchors.phase_at.
    const p = this._payload;
    const a = p.anchors;
    const t = Date.now();
    if (!a) return Math.min(1, Math.max(0, (t - p.day_start) / (p.day_end - p.day_start)));
    if (t >= a.dawn && t < a.dusk) return (0.5 * (t - a.dawn)) / (a.dusk - a.dawn);
    if (t >= a.dusk) return Math.min(1, 0.5 + (0.5 * (t - a.dusk)) / (a.next_dawn - a.dusk));
    return Math.max(0.5, 0.5 + (0.5 * (t - a.prev_dusk)) / (a.dawn - a.prev_dusk));
  }

  // ---- Rendering ----------------------------------------------------------

  _render() {
    if (!this._config) return;
    const p = this._payload;
    const title = this._config.title ?? p?.zone_name ?? "Circadian curve";

    let body;
    if (this._error) {
      body = `<div class="message error">${esc(this._error)}</div>`;
    } else if (!p) {
      body = `<div class="message">Loading…</div>`;
    } else if (!this._width) {
      body = "";
    } else {
      this._charts = [];
      body = this._config.charts.map((key) => this._renderChart(key)).join("") + this._renderFooter();
    }

    this.shadowRoot.innerHTML = `
      <style>${STYLES}</style>
      <ha-card>
        <div class="header">
          <div class="title">${esc(title)}</div>
          <div class="toggle" role="group" aria-label="X axis">
            <button data-axis="time" aria-pressed="${this._xAxis === "time"}">Time</button>
            <button data-axis="phase" aria-pressed="${this._xAxis === "phase"}">Phase</button>
          </div>
        </div>
        ${body}
        <div class="tooltip" hidden></div>
      </ha-card>`;

    this.shadowRoot.querySelectorAll(".toggle button").forEach((btn) =>
      btn.addEventListener("click", () => {
        this._xAxis = btn.dataset.axis;
        this._render();
      })
    );
    this.shadowRoot.querySelectorAll("svg.plot").forEach((svg, i) => {
      svg.addEventListener("pointermove", (ev) => this._onHover(ev, i));
      svg.addEventListener("pointerleave", () => this._hideHover(i));
    });
  }

  _renderChart(key) {
    const spec = CHARTS[key];
    const p = this._payload;
    const grid = this._xAxis === "time" ? p.time_grid : p.phase_grid;
    const base = grid[spec.base];
    const adapted = grid[spec.adapted];

    const points = this._config.show_points ? p[spec.points] : [];
    const marks = [];
    for (const pt of points) {
      const xs = this._xAxis === "time" ? pt.times : [pt.phi];
      for (const x of xs) marks.push({ ...pt, x });
    }
    const maxWeight = Math.max(1e-9, ...points.map((pt) => pt.weight));

    const W = Math.max(240, this._width - 32); // ha-card has 16px side padding
    const H = CHART_HEIGHT;
    const iw = W - MARGIN.left - MARGIN.right;
    const ih = H - MARGIN.top - MARGIN.bottom;
    const [x0, x1] = this._xDomain();
    const yValues = [...base, ...adapted, ...marks.map((m) => m.value)];
    const [y0, y1] =
      this._config.y_axis === "full"
        ? spec.fullDomain(p, yValues)
        : autoDomain(yValues, spec.autoMinSpan, spec.bounds);
    const sx = (v) => MARGIN.left + ((v - x0) / (x1 - x0)) * iw;
    const sy = (v) => MARGIN.top + ih - ((Math.min(y1, Math.max(y0, v)) - y0) / (y1 - y0)) * ih;

    const path = (ys) => grid.x.map((x, i) => `${i ? "L" : "M"}${sx(x).toFixed(1)},${sy(ys[i]).toFixed(1)}`).join("");
    const area =
      path(adapted) +
      [...grid.x].reverse().map((x, j) => `L${sx(x).toFixed(1)},${sy(base[grid.x.length - 1 - j]).toFixed(1)}`).join("") +
      "Z";

    const yTicks = niceTicks(y0, y1, 4);
    const xTicks = this._xTicks();
    const nowX = this._nowX();

    const chart = { key, spec, grid, sx, sy, marks, iw, ih };
    this._charts.push(chart);

    const learnedCount = points.length;
    return `
      <div class="chart">
        <div class="chart-head">
          <span class="chart-title">${spec.title} <span class="unit">(${spec.unit})</span></span>
          <span class="legend">
            <span class="key"><svg width="18" height="8"><line x1="0" y1="4" x2="18" y2="4" class="base-line"/></svg>Base</span>
            <span class="key"><svg width="18" height="8"><line x1="0" y1="4" x2="18" y2="4" stroke="${spec.color}" stroke-width="2"/></svg>Learned</span>
            ${this._config.show_points ? `<span class="key"><svg width="10" height="10"><circle cx="5" cy="5" r="4" fill="${spec.color}"/></svg>Overrides (${learnedCount})</span>` : ""}
          </span>
        </div>
        <svg class="plot" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img"
             aria-label="${esc(spec.title)}: base and learned curve with ${learnedCount} override points">
          ${this._nightBands()
            .map(([a, b]) => `<rect class="night" x="${sx(a)}" y="${MARGIN.top}" width="${sx(b) - sx(a)}" height="${ih}"/>`)
            .join("")}
          ${yTicks
            .map(
              (v) => `<line class="grid" x1="${MARGIN.left}" x2="${W - MARGIN.right}" y1="${sy(v)}" y2="${sy(v)}"/>
                      <text class="axis" x="${MARGIN.left - 6}" y="${sy(v)}" text-anchor="end" dominant-baseline="middle">${v}</text>`
            )
            .join("")}
          ${xTicks
            .map((t, i) => {
              const anchor = i === 0 ? "start" : i === xTicks.length - 1 ? "end" : "middle";
              return `<text class="axis" x="${sx(t.v)}" y="${H - 6}" text-anchor="${anchor}">${esc(t.label)}</text>`;
            })
            .join("")}
          <path d="${area}" fill="${spec.color}" fill-opacity="0.14" stroke="none"/>
          <path d="${path(base)}" class="base-line" fill="none"/>
          <path d="${path(adapted)}" fill="none" stroke="${spec.color}" stroke-width="2" stroke-linejoin="round"/>
          ${marks
            .map(
              (m) =>
                `<circle cx="${sx(m.x).toFixed(1)}" cy="${sy(m.value).toFixed(1)}" r="4" fill="${spec.color}"
                         fill-opacity="${(0.25 + 0.75 * Math.min(1, m.weight / maxWeight)).toFixed(2)}" class="point"/>`
            )
            .join("")}
          ${nowX === null ? "" : `<line class="now" x1="${sx(nowX)}" x2="${sx(nowX)}" y1="${MARGIN.top}" y2="${MARGIN.top + ih}"/>
                                   <text class="axis now-label" x="${sx(nowX) + 3}" y="${MARGIN.top + 9}">now</text>`}
          <g class="hover" visibility="hidden">
            <line class="crosshair" y1="${MARGIN.top}" y2="${MARGIN.top + ih}"/>
            <circle class="hover-dot base-dot" r="3.5"/>
            <circle class="hover-dot" r="4.5" fill="${spec.color}"/>
            <circle class="hover-ring" r="7" fill="none" stroke="${spec.color}" stroke-width="2"/>
          </g>
        </svg>
      </div>`;
  }

  _renderFooter() {
    const p = this._payload;
    const bits = [
      `Lux threshold ${p.state.lux_threshold} lx`,
      `Kernel σ ${Math.round(p.config.spread_minutes)} min`,
    ];
    if (p.state.sleep_mode) bits.push("Sleep mode on");
    if (!p.state.adaptive_lighting) bits.push("Adaptive lighting off");
    return `<div class="footer">${bits.map(esc).join(" · ")}</div>`;
  }

  // ---- Hover --------------------------------------------------------------

  _onHover(ev, i) {
    const chart = this._charts[i];
    if (!chart) return;
    const svg = ev.currentTarget;
    const rect = svg.getBoundingClientRect();
    const mx = ev.clientX - rect.left;
    const my = ev.clientY - rect.top;
    const { spec, grid, sx, sy, marks } = chart;
    const g = svg.querySelector(".hover");
    const [crosshair, baseDot, dot, ring] = g.children;

    // A nearby override point wins over the curve readout.
    let best = null;
    let bestD = POINT_HIT_PX;
    for (const m of marks) {
      const d = Math.hypot(sx(m.x) - mx, sy(m.value) - my);
      if (d <= bestD) [best, bestD] = [m, d];
    }

    let html;
    let anchorX;
    if (best) {
      anchorX = sx(best.x);
      crosshair.setAttribute("visibility", "hidden");
      baseDot.setAttribute("visibility", "hidden");
      dot.setAttribute("visibility", "hidden");
      ring.setAttribute("visibility", "visible");
      ring.setAttribute("cx", anchorX);
      ring.setAttribute("cy", sy(best.value));
      html = `
        <div class="tt-title">Override · ${esc(this._xLabel(best.x, best.phi))}</div>
        <div class="tt-row"><span>Set to</span><b>${spec.fmt(best.value)}</b></div>
        <div class="tt-row"><span>Base then</span><b>${spec.fmt(best.value - best.delta)}</b></div>
        <div class="tt-row"><span>Δ</span><b>${spec.fmtDelta(best.delta)}</b></div>
        <div class="tt-row"><span>Weight</span><b>${best.weight.toFixed(2)}</b></div>`;
    } else {
      const n = grid.x.length - 1;
      const frac = (mx - MARGIN.left) / chart.iw;
      if (frac < 0 || frac > 1) return this._hideHover(i);
      const idx = Math.round(frac * n);
      const x = grid.x[idx];
      const b = grid[spec.base][idx];
      const a = grid[spec.adapted][idx];
      anchorX = sx(x);
      for (const el of [crosshair, baseDot, dot]) el.setAttribute("visibility", "visible");
      ring.setAttribute("visibility", "hidden");
      crosshair.setAttribute("x1", anchorX);
      crosshair.setAttribute("x2", anchorX);
      baseDot.setAttribute("cx", anchorX);
      baseDot.setAttribute("cy", sy(b));
      dot.setAttribute("cx", anchorX);
      dot.setAttribute("cy", sy(a));
      const phase = this._xAxis === "time" ? grid.phase[idx] : x;
      html = `
        <div class="tt-title">${esc(this._xLabel(x, phase))}</div>
        <div class="tt-row"><span><i class="sw" style="background:${spec.color}"></i>Learned</span><b>${spec.fmt(a)}</b></div>
        <div class="tt-row"><span><i class="sw base"></i>Base</span><b>${spec.fmt(b)}</b></div>
        <div class="tt-row"><span>Δ</span><b>${spec.fmtDelta(a - b)}</b></div>`;
    }
    g.setAttribute("visibility", "visible");

    const tip = this.shadowRoot.querySelector(".tooltip");
    tip.innerHTML = html;
    tip.hidden = false;
    const cardRect = this.shadowRoot.querySelector("ha-card").getBoundingClientRect();
    const tipW = tip.offsetWidth;
    const left = rect.left - cardRect.left + anchorX;
    const flip = left + 12 + tipW > cardRect.width;
    tip.style.left = `${flip ? left - 12 - tipW : left + 12}px`;
    tip.style.top = `${rect.top - cardRect.top + MARGIN.top}px`;
  }

  _hideHover(i) {
    this.shadowRoot.querySelectorAll("svg.plot")[i]?.querySelector(".hover")?.setAttribute("visibility", "hidden");
    const tip = this.shadowRoot.querySelector(".tooltip");
    if (tip) tip.hidden = true;
  }

  _xLabel(x, phase) {
    return this._xAxis === "time"
      ? `${this._fmtTime(x)} · phase ${phase.toFixed(3)}`
      : `phase ${phase.toFixed(3)}`;
  }
}

function niceStep(raw) {
  const mag = 10 ** Math.floor(Math.log10(raw));
  return [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
}

/** Fit [lo, hi] to the data with ~8% padding, snapped to nice tick steps. */
function autoDomain(values, minSpan, [minBound, maxBound]) {
  let lo = Math.min(...values);
  let hi = Math.max(...values);
  if (hi - lo < minSpan) {
    const mid = (lo + hi) / 2;
    [lo, hi] = [mid - minSpan / 2, mid + minSpan / 2];
  }
  const pad = (hi - lo) * 0.08;
  const step = niceStep((hi - lo + 2 * pad) / 4);
  lo = Math.max(minBound, Math.floor((lo - pad) / step) * step);
  hi = Math.min(maxBound, Math.ceil((hi + pad) / step) * step);
  return [lo, hi];
}

function niceTicks(lo, hi, count) {
  const step = niceStep((hi - lo) / count);
  const ticks = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) ticks.push(Math.round(v * 100) / 100);
  return ticks;
}

const STYLES = `
  :host { display: block; }
  ha-card { position: relative; padding: 12px 16px 12px; overflow: hidden; }
  .header { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 4px; }
  .title { font-size: 1.15em; font-weight: 500; color: var(--primary-text-color); }
  .toggle { display: inline-flex; border: 1px solid var(--divider-color); border-radius: 8px; overflow: hidden; }
  .toggle button {
    font: inherit; font-size: 0.85em; padding: 3px 10px; border: 0; cursor: pointer;
    background: transparent; color: var(--secondary-text-color);
  }
  .toggle button[aria-pressed="true"] { background: var(--primary-color); color: var(--text-primary-color, #fff); }
  .chart { margin-top: 8px; }
  .chart-head { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 4px 12px; }
  .chart-title { font-size: 0.95em; font-weight: 500; color: var(--primary-text-color); }
  .unit { font-weight: 400; color: var(--secondary-text-color); }
  .legend { display: inline-flex; flex-wrap: wrap; gap: 10px; font-size: 0.8em; color: var(--secondary-text-color); }
  .key { display: inline-flex; align-items: center; gap: 4px; }
  svg.plot { display: block; touch-action: pan-y; }
  .grid { stroke: var(--divider-color); stroke-width: 1; }
  .axis { fill: var(--secondary-text-color); font-size: 11px; font-variant-numeric: tabular-nums; }
  .night { fill: var(--secondary-text-color); fill-opacity: 0.07; }
  .base-line { stroke: var(--secondary-text-color); stroke-width: 1.5; stroke-dasharray: 4 3; }
  .point { stroke: var(--card-background-color, var(--ha-card-background, #fff)); stroke-width: 1.5; }
  .now { stroke: var(--primary-text-color); stroke-width: 1; stroke-dasharray: 2 3; opacity: 0.7; }
  .now-label { font-size: 10px; }
  .crosshair { stroke: var(--secondary-text-color); stroke-width: 1; opacity: 0.6; }
  .hover-dot { stroke: var(--card-background-color, var(--ha-card-background, #fff)); stroke-width: 2; }
  .base-dot { fill: var(--secondary-text-color); }
  .footer { margin-top: 8px; font-size: 0.8em; color: var(--secondary-text-color); }
  .message { padding: 24px 0; text-align: center; color: var(--secondary-text-color); }
  .message.error { color: var(--error-color); }
  .tooltip {
    position: absolute; pointer-events: none; z-index: 1; min-width: 150px;
    padding: 6px 10px; border-radius: 8px; font-size: 0.8em;
    background: var(--card-background-color, var(--ha-card-background, #fff));
    color: var(--primary-text-color); border: 1px solid var(--divider-color);
    box-shadow: 0 2px 8px rgba(0, 0, 0, 0.15);
  }
  .tt-title { color: var(--secondary-text-color); margin-bottom: 2px; }
  .tt-row { display: flex; justify-content: space-between; gap: 12px; font-variant-numeric: tabular-nums; }
  .tt-row b { font-weight: 500; }
  .sw { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 5px; }
  .sw.base { background: var(--secondary-text-color); }
`;

if (!customElements.get(CARD_TAG)) {
  customElements.define(CARD_TAG, CircadianCurveCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: CARD_TAG,
    name: "Circadian Curve",
    description: "Base vs. learned brightness and color-temperature curves of a Circadian Learner zone.",
    preview: false,
  });
}
