/* The heatmap section: rows × columns × metric over the shared scope, drawn on one canvas in the score
 * colors. Hover a cell for its numbers; click it to show that forecast on the chart (location, date and
 * model), then the page scrolls up to the chart. Pure logic is in model.js. */
import { scopeOf, seasonWeekOf, startYearOf, targetHorizons, modelHorizons } from "../scope.js";
import { onThemeChange, cssColor, reducedMotion } from "../../lib/dom.js";
import { valueFormat, fmtDay, fmtLong, horizonUnit, horizonText } from "../../lib/format.js";
import { parseIso } from "../../lib/scale.js";
import { US_STATE_META } from "../../geo/eu_tiles.js";
import { chartFonts, canvasMeasure } from "../../chart/render.js";
import { chart as chartModel, setBaseline, slotOf, COLORS } from "../../features/selection.js";
import { nearestRound } from "../../features/url.js";
import {
  h, on, linkStyle, frame, fragment, action, setLine, getJson, query, isAbort, sequential, diverging, inkOn,
  resetColors, HHS, HHS_NAMES, places, fitLabels, fitCanvas, perFrame, pointerReadout, readoutContent, onScreen, onDprChange, viewState,
} from "../shared.js";
import { AXES, AXIS_LABEL, METRICS, modelAxis, waveView, metricsFor, sortsFor, normalizeView, swapView, requestFor, buildGrid, presets, presetOf, DEFAULT_VIEW } from "./model.js";

const KEY = "viz.heatmap";
const MON = new Intl.DateTimeFormat("en-US", { month: "short", timeZone: "UTC" });
const ROW_H = 20, GAP = 2, GROUP_GAP = 6, TOP = 22, LABEL_PAD = 16, REGION_W = 104;
const fin = (x) => typeof x === "number" && Number.isFinite(x);
const STATE_NAME_BY_ABBR = new Map(Object.values(US_STATE_META).filter((x) => x.abbr && x.id !== "US").map((x) => [x.abbr, x.name]));

/** @returns {{ destroy(): void }} */
export function mount(el, ctx) {
  linkStyle("heatmap");
  const { manifest, store } = ctx;
  const P = places(manifest);
  const f = frame(el, "Heatmap", "heatmap");
  const counts = () => {
    const t = manifest.targetById.get(store.get().target);
    return !t?.is_rate && t?.scale !== "proportion" && t?.scale !== "percentage";
  };
  const vs = viewState(store, "heatmap", KEY);
  let view = normalizeView(Object.keys(vs.initial).length ? vs.initial : DEFAULT_VIEW, counts());
  let resp = null, grid = null, lay = null, reqKey = "", hover = null;
  let customOn = false; // Custom picked: the axes controls stay out
  const slot = {};

  // ---------------------------------------------------------------- the control line
  const save = () => vs.write(view, JSON.stringify(view) === JSON.stringify(normalizeView(DEFAULT_VIEW, counts())));
  const setView = (patch) => { view = normalizeView({ ...view, ...patch }, counts()); save(); syncLine(); load(); };
  const baseId = () => { const s = store.get(); return manifest.baselineFor?.(s.target, s.date) ?? manifest.baseline; };
  const modelChoices = () => {
    const s = store.get(), ids = [...s.sel.selected], base = baseId();
    if (base && !ids.includes(base)) ids.push(base);
    return [{ value: "truth", label: "Observed" }, ...ids.map((id) => ({ value: id, label: manifest.label(id, ids) }))];
  };
  const axisItems = (axes) => axes.map((a) => ({ value: a, label: AXIS_LABEL[a] }));
  // the model "One model by place" shows: the focused one, else the first on the chart, else the first selected
  const oneModel = () => { const s = store.get(); return (s.focus && s.sel.selected.includes(s.focus) ? s.focus : null) ?? s.sel.charted[0]?.id ?? s.sel.selected[0] ?? null; };
  const presetList = () => presets({ model: view.model !== "truth" && modelChoices().some((c) => c.value === view.model) ? view.model : oneModel(), counts: counts() });
  const F = {
    // Custom: shows the rows and columns controls (and stays until a named view is picked again)
    view: fragment({ label: "View", title: "View", items: () => [...presetList().map((p) => ({ value: p.id, label: p.label })), "-", { value: "custom", label: "Custom rows and columns", short: "Custom" }],
      value: () => (customOn ? "custom" : presetOf(view)), isDefault: () => !customOn && presetOf(view) === "place",
      onSelect: (id) => {
        if (id === "custom") { customOn = true; syncLine(); return; }
        customOn = false;
        const p = presetList().find((x) => x.id === id); if (p) setView({ ...p.v, sort: null });
      } }),
    rows: fragment({ label: "Rows", title: "Rows", items: () => axisItems(Object.keys(AXES)), value: () => view.rows,
      isDefault: () => view.rows === "location", onSelect: (rows) => setView({ rows, sort: null }) }),
    cols: fragment({ label: "Columns", title: "Columns", items: () => axisItems(AXES[view.rows]), value: () => view.cols,
      isDefault: () => view.cols === AXES[view.rows][0], onSelect: (cols) => setView({ cols }) }),
    model: fragment({ label: "Model", title: "Model", items: modelChoices, value: () => view.model,
      isDefault: () => view.model === "truth", onSelect: (model) => setView({ model }) }),
    horizon: fragment({ label: "Horizon", title: "Horizon", items: () => {
      const tMeta = manifest.targetById.get(store.get().target);
      return horizonChoices().map((x) => ({ value: x, label: horizonText(x, tMeta), short: horizonText(x, tMeta, { short: true }) }));
    },
      value: () => view.horizon, isDefault: () => view.horizon === 1, onSelect: (horizon) => setView({ horizon }) }),
    metric: fragment({ label: "Metric", title: "Metric", items: () => metricsFor(view, counts()).map((m) => ({ value: m, label: METRICS[m].label })),
      value: () => view.metric, isDefault: () => view.metric === metricsFor(view, counts())[0], onSelect: (metric) => setView({ metric }) }),
    sort: fragment({ label: "Sort", title: "Sort rows", items: () => sortsFor(view.rows), value: () => view.sort,
      isDefault: () => view.sort === sortsFor(view.rows)[0]?.value, onSelect: (sort) => setView({ sort }) }),
    scale: fragment({ label: "Scale", title: "Colour scale", items: () => [{ value: "none", label: "One colour scale" }, { value: "row", label: "Each row its own scale", short: "Each row scaled" }],
      value: () => view.scale, isDefault: () => view.scale === "none", onSelect: (scale) => setView({ scale }) }),
  };
  F.cols.dataset.sep = "×";
  const swap = action("⇄", "Swap rows and columns", () => { view = swapView(view, counts()); save(); syncLine(); load(); });
  swap.classList.add("v-push");

  // the horizons the shown model has forecast (non-negative), else every horizon the target's forecasts have
  function horizonChoices() {
    const t = store.get().target;
    const own = view.model && view.model !== "truth" ? modelHorizons(manifest, view.model, t).filter((x) => x >= 0) : [];
    return own.length ? own : targetHorizons(manifest, t);
  }
  function syncLine() {
    const avail = horizonChoices();
    if (avail.length && !avail.includes(view.horizon)) {
      view = { ...view, horizon: avail.includes(1) ? 1 : avail[0] };
    }
    if (view.model !== "truth" && !modelChoices().some((c) => c.value === view.model)) view = normalizeView({ ...view, model: "truth" }, counts());
    Object.values(F).forEach((b) => b.sync());
    const custom = customOn || presetOf(view) === "custom";
    setLine(f.line, [
      F.view,
      custom && F.rows, custom && F.cols,
      !modelAxis(view) && F.model,
      waveView(view) && view.model !== "truth" && F.horizon,
      F.metric,
      sortsFor(view.rows).length > 1 && F.sort,
      F.scale,
    ]);
    f.line.append(swap);
  }

  // ---------------------------------------------------------------- the figure
  const fig = h("div", { class: "hm-fig" });
  const canvas = h("canvas", { class: "hm-canvas", role: "img" });
  const cursor = h("div", { class: "hm-cursor", hidden: true });
  const foot = h("p", { class: "hm-foot" });
  const key = h("div", { class: "hm-key" });
  fig.append(canvas, cursor);
  f.body.append(key, fig, foot);
  const readout = pointerReadout(fig);

  // ---------------------------------------------------------------- loading
  // soft: only the chart's date or place changed, so an unchanged request needs a redraw, not a rebuild
  function load(force = false, soft = false) {
    const s = store.get(), sc = scopeOf(s, manifest);
    const tMeta = manifest.targetById.get(s.target);
    const none = (text) => { slot._ctl?.abort(); reqKey = ""; resp = grid = null; lay = null; f.loading(false); f.empty(text); };
    if (tMeta?.is_categorical || (tMeta?.output_types?.length && !tMeta.output_types.includes("quantile") && !tMeta.output_types.includes("sample"))) {
      none("Categorical target — inspect rate-change probabilities above");
      return;
    }
    if (!sc.seasons.length) { none("No season in scope"); return; }
    const models = modelAxis(view) ? withBaseline(s.sel.selected) : null;
    // the server scores every model when given none: never ask for that
    if (modelAxis(view) && !models) {
      none("No models selected");
      const obs = presetList().find((p) => p.id === "observed");
      f.empty("No models selected", () => setView({ ...obs.v, sort: null }), "Observed by place");
      return;
    }
    const p = requestFor(view, { target: s.target, seasons: sc.seasons, place: sc.place, locationAbbr: P.abbrOf(s.location), models });
    // the evaluation window, so every view (models × places too) scores what the scope line says. Score
    // views take it as the leaderboard does: weeks and phase pick each forecast's target week (the server
    // filters), "Selected date" the one round. Value views (observed, one model's forecasts) show dates, so
    // the week range trims their date axis instead (rebuild)
    if (sc.horizons) p.horizons = sc.horizons.join(",");
    if (modelAxis(view)) {
      if (sc.weeks) p.weeks = `${sc.weeks[0]}-${sc.weeks[1]}`;
      if (sc.phase) p.phase = sc.phase;
    }
    if (sc.round) p.dates = sc.round;
    const key = query(p);
    if (key === reqKey && resp && !force) { if (soft && grid) redraw(); else rebuild(); return; }
    reqKey = key;
    f.loading(true);
    getJson(`/api/next/heatmap?${key}`, { slot }).then((j) => {
      if (key !== reqKey) return;
      resp = j; f.loading(false); rebuild();
    }, (e) => {
      if (isAbort(e)) return;
      f.loading(false); resp = grid = null;
      f.empty("Can't load the heatmap", () => load(true));
    });
  }
  // a date's week of its own season, so a week window applies to every scoped season
  const weekOf = (iso) => { const id = manifest.seasonOf(iso); return id ? seasonWeekOf(startYearOf(id), parseIso(iso)) : NaN; };
  const withBaseline = (ids) => { const b = baseId(); return ids.length ? [...new Set([...ids, b].filter(Boolean))] : null; };

  function regionOf(key) {
    const loc = P.byAbbr.get(key) || manifest.locationById.get(key);
    const reg = loc?.region;
    if (reg) {
      const m = /^HHS-(\d+)$/.exec(reg);
      if (m) return +m[1];
      return reg;
    }
    return HHS[key] ?? "Other";
  }

  function rebuild() {
    if (!resp) return;
    const s = store.get(), sc = scopeOf(s, manifest);
    const ids = [...(resp.y_keys || []), ...(resp.x_keys || [])];
    hover = null; cursor.hidden = true; readout.hide();
    grid = buildGrid(resp, view, {
      baseline: sc.baseline || baseId(), weeks: modelAxis(view) ? null : sc.weeks, weekOf, horizons: sc.horizons,
      region: regionOf,
      population: (a) => (P.byAbbr.get(a) || manifest.locationById.get(a))?.population,
      season: (iso) => manifest.seasonOf(iso),
      label: (k) => labelOf(view.rows, k, ids),
    });
    grid.ids = ids;
    if (!grid.count) {
      const n = grid.inactive.length;
      const label = sc.seasons.map((id) => manifest.seasonById.get(id)?.label ?? id).join(", ");
      f.empty(n ? `No forecasts in scope · ${label}` : "Nothing in scope");
      return;
    }
    f.empty(null);
    footer();
    draw();
  }

  // the legend: what the colours mean in this view, one quiet line above the grid
  function legendLine() {
    const L = grid.legend, label = (x) => (typeof x === "number" ? fmtMetric(view.metric, x) : x);
    const stops = Array.from({ length: 9 }, (_, i) => (L.kind === "div" ? diverging(i / 4 - 1) : sequential(L.kind === "seq" && typeof L.hi === "number" ? Math.sqrt(i / 8) : i / 8)));
    key.replaceChildren(...[
      h("span", { class: "hm-key-label" }, METRICS[view.metric].label),
      h("span", { class: "hm-key-num" }, label(L.lo)),
      h("span", { class: "hm-key-ramp", style: { background: `linear-gradient(90deg, ${stops.join(", ")})` } }, L.mid != null ? h("i", { "data-mid": label(L.mid) }) : null),
      h("span", { class: "hm-key-num" }, label(L.hi)),
      L.note ? h("span", { class: "hm-key-label" }, L.note) : null,
      h("span", { class: "hm-key-none" }, h("i"), "no value"),
    ].filter(Boolean)); // replaceChildren would print a null as "null"
  }

  function footer() {
    legendLine();
    const off = grid.inactive;
    if (!off.length) { foot.replaceChildren(); foot.title = ""; return; }
    const names = off.slice(0, 4).map((m) => manifest.label(m.id, off.map((x) => x.id)));
    foot.replaceChildren(`No forecasts in scope · ${names.join(", ")}${off.length > 4 ? ` +${off.length - 4}` : ""}`);
    foot.title = off.map((m) => `${manifest.label(m.id)}: ${m.reason}`).join("\n");
  }

  // ---------------------------------------------------------------- labels and numbers
  function labelOf(axis, k, among) {
    if (axis === "model") return manifest.label(k, among);
    if (axis === "location") return P.byAbbr.get(k)?.name ?? k;
    if (axis === "date") return fmtDay(parseIso(k));
    if (axis === "horizon") return `${k} ${horizonUnit(manifest.targetById.get(store.get().target))}`;
    return String(k);
  }
  const shortCol = (axis, k, among) => (axis === "location" ? k : labelOf(axis, k, among));
  const longOf = (axis, k) => (axis === "date" ? fmtLong(parseIso(k)) : axis === "horizon" ? horizonText(k, manifest.targetById.get(store.get().target)) : labelOf(axis, k, grid.ids));

  function fmtMetric(id, x) {
    if (!fin(x)) return "–";
    const vf = valueFormat(manifest.targetById.get(store.get().target));
    switch (id) {
      case "relwis": case "relwis_log": case "wis_log": return x.toFixed(3);
      case "wis_rate": case "rate": case "f_rate": return x.toFixed(2);
      case "cov95": return `${Math.round(x)}%`;
      case "trend": return `${x > 0 ? "+" : ""}${x.toFixed(1)}%`;
      case "error": return `${x > 0 ? "+" : x < 0 ? "−" : ""}${vf.value(Math.abs(x))}`;
      default: return vf.value(x);
    }
  }

  // ---------------------------------------------------------------- layout and drawing
  function layout() {
    const Fo = chartFonts(), measure = canvasMeasure();
    const rowFont = `${Fo.chart}px ${Fo.sans}`, colFont = `${Fo.axis}px ${Fo.mono}`;
    const width = f.body.clientWidth || el.clientWidth;
    const nR = grid.rows.length, nC = grid.cols.length;
    const rowText = grid.rows.map((r) => labelOf(view.rows, r.key, grid.ids));
    const dots = view.rows === "model";
    // states sorted by region: a gutter at the left for each region's bracket and name
    const reg = view.rows === "location" && view.sort === "region" ? REGION_W : 0;
    const labelW = reg + Math.min(220, Math.max(40, ...rowText.map((t) => measure(t, rowFont)))) + (dots ? 14 : 0) + LABEL_PAD;
    const breaks = (arr) => arr.reduce((n, x, i) => n + (i && x.group !== arr[i - 1].group ? 1 : 0), 0);
    // a few model columns: wide cells with their names set flat above them (easy to read); many: narrow
    // cells with the names turned on their side
    const flat = view.cols === "model" && nC <= 8;
    const cellW = Math.max(3, Math.min(flat ? 132 : nC <= 8 ? 88 : 44, Math.floor((width - labelW - breaks(grid.cols) * GROUP_GAP) / nC)));
    const colText = grid.cols.map((c) => shortCol(view.cols, c.key, grid.ids));
    const top = view.cols === "model" && !flat ? Math.min(150, Math.max(...colText.map((t) => measure(t, colFont)))) + 12 : view.cols === "date" ? TOP + 16 : TOP;
    const xs = [], ys = [];
    let x = labelW;
    grid.cols.forEach((c, i) => { if (i && c.group !== grid.cols[i - 1].group) x += GROUP_GAP; xs.push(x); x += cellW; });
    let y = top;
    grid.rows.forEach((r, i) => { if (i && r.group !== grid.rows[i - 1].group) y += GROUP_GAP; ys.push(y); y += ROW_H; });
    return { width, height: y + GAP, labelW, cellW, top, xs, ys, rowText, colText, rowFont, colFont, nR, nC, right: x, flat, reg };
  }

  function draw() {
    if (!grid || f.body.hidden) return;
    lay = layout();
    const L = lay, g = fitCanvas(canvas, L.width, L.height), Fo = chartFonts(), measure = canvasMeasure();
    const s = store.get();
    const ink = cssColor("var(--ink-secondary)"), ink1 = cssColor("var(--ink-primary)"), ink3 = cssColor("var(--ink-tertiary)");
    const cw = L.cellW - GAP, ch = ROW_H - GAP;
    // Numbers only where the grid is a table: columns are a few categories (models, horizons), so each
    // cell is read on its own. Over weeks or places the grid is a pattern (when, where) and stays colour
    // only, whatever the cell width; the exact value is a hover away.
    const showNums = (view.cols === "model" || view.cols === "horizon") && cw >= 40;
    g.textBaseline = "middle";
    for (let r = 0; r < L.nR; r++) for (let c = 0; c < L.nC; c++) {
      const t = grid.tone(r, c);
      if (!t) continue;
      const fill = t.kind === "div" ? diverging(t.t) : sequential(t.t);
      g.fillStyle = fill;
      g.fillRect(L.xs[c], L.ys[r], cw, ch);
      if (grid.pooled?.[r * L.nC + c]) { // over the field, not the baseline: a thin inner ring
        g.strokeStyle = inkOn(fill); g.globalAlpha = 0.45; g.lineWidth = 1;
        g.strokeRect(L.xs[c] + 1.5, L.ys[r] + 1.5, cw - 3, ch - 3);
        g.globalAlpha = 1;
      }
      if (showNums) {
        g.font = `${Fo.axis}px ${Fo.mono}`; g.fillStyle = inkOn(fill); g.textAlign = "center";
        g.fillText(fmtMetric(view.metric, grid.values[r * L.nC + c]), L.xs[c] + cw / 2, L.ys[r] + ch / 2 + 0.5);
      }
    }
    // row labels: the chart's place and week in primary ink; charted models with their color dot
    const here = P.abbrOf(s.location);
    g.font = L.rowFont; g.textAlign = "left";
    grid.rows.forEach((row, r) => {
      const y = L.ys[r] + ch / 2 + 0.5;
      let x = L.reg;
      if (view.rows === "model") {
        const sl = slotOf(s.sel, row.key);
        const color = row.key === baseId() ? "var(--series-baseline)" : sl == null ? null : `var(--series-${(sl % COLORS) + 1})`;
        if (color) { g.fillStyle = cssColor(color); g.beginPath(); g.arc(x + 4, y, 3.5, 0, Math.PI * 2); g.fill(); }
        x += 14;
      }
      const cur = (view.rows === "location" && row.key === here) || (view.rows === "date" && row.key === s.date);
      g.fillStyle = cur ? ink1 : ink;
      g.fillText(clip(L.rowText[r], L.labelW - x - LABEL_PAD, L.rowFont, measure), x, y);
    });
    // region brackets: a hairline beside each region's states, its number and short name at the top
    if (L.reg) {
      const line = cssColor("var(--line-axis)");
      let i0 = 0;
      for (let r = 1; r <= L.nR; r++) {
        if (r < L.nR && grid.rows[r].group === grid.rows[i0].group) continue;
        const y0 = L.ys[i0] + 1, y1 = L.ys[r - 1] + ch - 1, bx = L.reg - 12, n = grid.rows[i0].group;
        g.strokeStyle = line; g.lineWidth = 1; g.beginPath();
        g.moveTo(bx + 4, y0 + 0.5); g.lineTo(bx + 0.5, y0 + 0.5); g.lineTo(bx + 0.5, y1 - 0.5); g.lineTo(bx + 4, y1 - 0.5); g.stroke();
        g.textAlign = "right"; g.textBaseline = "middle";
        if (typeof n === "number" && HHS_NAMES[n]) {
          g.font = `${Fo.axis}px ${Fo.mono}`; g.fillStyle = ink3;
          g.fillText(`Region ${n}`, bx - 6, y0 + 7);
          if (y1 - y0 > 26) { g.font = `${Fo.micro ?? 11}px ${Fo.sans}`; g.fillStyle = ink; g.fillText(clip(HHS_NAMES[n], L.reg - 20, g.font, measure), bx - 6, y0 + 21); }
        } else {
          const title = STATE_NAME_BY_ABBR.get(n) || String(n || "");
          g.font = `${Fo.micro ?? 11}px ${Fo.sans}`; g.fillStyle = ink;
          g.fillText(clip(title, L.reg - 18, g.font, measure), bx - 6, Math.min(y0 + 10, (y0 + y1) / 2));
        }
        i0 = r;
      }
      g.textAlign = "left";
    }
    // column labels
    g.font = L.colFont; g.fillStyle = ink3;
    if (view.cols === "date") {
      // months on the lower line (short names, all the same size); the year above, where each one starts
      let lastMonth = -1, lastYear = -1;
      const months = [], years = [];
      grid.cols.forEach((c, i) => {
        const d = new Date(parseIso(c.key)), m = d.getUTCMonth(), y = d.getUTCFullYear();
        if (m !== lastMonth) { months.push({ x: L.xs[i], text: MON.format(d) }); lastMonth = m; }
        if (y !== lastYear) { years.push({ x: L.xs[i], text: String(y) }); lastYear = y; }
      });
      g.textAlign = "left";
      // where cells are too narrow even for short names, a month is skipped rather than overprinted
      const edge = L.xs[L.nC - 1] + L.cellW;
      for (const l of fitLabels(months, (s) => measure(s, L.colFont), 4, edge)) g.fillText(l.text, l.x, L.top - 11);
      for (const l of fitLabels(years, (s) => measure(s, L.colFont), 6, edge)) g.fillText(l.text, l.x, 9);
    } else if (view.cols === "model" && L.flat) {
      g.textAlign = "center";
      grid.cols.forEach((c, i) => g.fillText(clip(L.colText[i], cw - 6, L.colFont, measure), L.xs[i] + cw / 2, L.top / 2));
    } else if (view.cols === "model") {
      g.save(); g.textAlign = "left";
      grid.cols.forEach((c, i) => {
        g.save(); g.translate(L.xs[i] + cw / 2 + 3, L.top - 6); g.rotate(-Math.PI / 2);
        g.fillText(clip(L.colText[i], L.top - 10, L.colFont, measure), 0, 0); g.restore();
      });
      g.restore();
    } else {
      const every = Math.max(1, Math.ceil((measure("MMM", L.colFont) + 4) / L.cellW));
      g.textAlign = "center";
      grid.cols.forEach((c, i) => {
        if (i % every) return;
        g.fillStyle = view.cols === "location" && c.key === here ? ink1 : ink3;
        g.fillText(L.colText[i], L.xs[i] + cw / 2, L.top / 2);
      });
    }
    // the chart's week: an outline around its column (or row)
    g.strokeStyle = ink1; g.lineWidth = 1;
    const ci = view.cols === "date" ? grid.cols.findIndex((c) => c.key === s.date) : -1;
    if (ci >= 0) g.strokeRect(L.xs[ci] - 1.5, L.top - 1.5, cw + 3, L.ys[L.nR - 1] + ch - L.top + 3);
    const ri = view.rows === "date" ? grid.rows.findIndex((r) => r.key === s.date) : -1;
    if (ri >= 0) g.strokeRect(L.labelW - 1.5, L.ys[ri] - 1.5, L.right - L.labelW - GAP + 3, ch + 3);
    canvas.setAttribute("aria-label", `${AXIS_LABEL[view.rows]} × ${AXIS_LABEL[view.cols]} · ${METRICS[view.metric].label} · ${grid.count} cells`);
    if (hover) placeCursor(hover.r, hover.c);
  }

  function clip(text, w, font, measure) {
    if (measure(text, font) <= w) return text;
    let t = text;
    while (t.length > 1 && measure(`${t}…`, font) > w) t = t.slice(0, -1);
    return `${t}…`;
  }

  // ---------------------------------------------------------------- hover and click
  function cellAt(e) {
    if (!lay) return null;
    const rect = canvas.getBoundingClientRect(), x = e.clientX - rect.left, y = e.clientY - rect.top;
    const find = (arr, v, size) => { let lo = 0, hi = arr.length - 1, ans = -1; while (lo <= hi) { const m = (lo + hi) >> 1; if (arr[m] <= v) { ans = m; lo = m + 1; } else hi = m - 1; } return ans >= 0 && v < arr[ans] + size ? ans : -1; };
    // the gap after a cell counts as the cell, so the pointer never falls through between cells
    const c = find(lay.xs, x, lay.cellW), r = find(lay.ys, y, ROW_H);
    if (r < 0 || c < 0 || !fin(grid.values[r * lay.nC + c])) return null;
    return { r, c, x, y };
  }
  function placeCursor(r, c) {
    cursor.hidden = false;
    cursor.style.transform = `translate(${lay.xs[c] - 1.5}px, ${lay.ys[r] - 1.5}px)`;
    cursor.style.width = `${lay.cellW - GAP + 3}px`; cursor.style.height = `${ROW_H - GAP + 3}px`;
  }
  function readoutFor(r, c) {
    const rk = grid.rows[r].key, ck = grid.cols[c].key, m = grid.meta(r, c) || {};
    const x = grid.values[r * lay.nC + c];
    const vf = valueFormat(manifest.targetById.get(store.get().target));
    const rows = [[METRICS[view.metric].label, fmtMetric(view.metric, x)]];
    if (grid.base) {
      const pooled = !!grid.pooled?.[r * lay.nC + c];
      const lg = METRICS[view.metric].log, w = lg ? "wis_log" : "wis", wl = lg ? "log WIS" : "WIS";
      rows.push([wl, fmtMetric(w, x * grid.base[r * lay.nC + c])], [`${pooled ? "Field" : "Baseline"} ${wl}`, fmtMetric(w, grid.base[r * lay.nC + c]), true]);
    }
    if (fin(m.median)) rows.push(["Forecast", vf.value(m.median)]);
    if (fin(m.q025) && fin(m.q975)) rows.push(["95%", `${vf.value(m.q025)}–${vf.value(m.q975)}`, true]);
    if (fin(m.truth) && view.metric !== "count") rows.push(["Observed", vf.value(m.truth)]);
    if (fin(m.trend) && view.metric !== "trend") rows.push(["Weekly change", fmtMetric("trend", m.trend)]);
    if (fin(m.wis) && !/wis/.test(view.metric) && !modelAxis(view)) rows.push(["WIS", vf.value(m.wis)]);
    if (modelAxis(view) && view.metric !== "cov95" && fin(m.cov95)) rows.push(["95% coverage", fmtMetric("cov95", m.cov95), true]);
    const foot = fin(m.task_count) ? `${m.task_count} forecasts` : "";
    return readoutContent(`${longOf(view.rows, rk)} · ${longOf(view.cols, ck)}`, rows, foot);
  }
  const offs = [
    on(canvas, "pointermove", (e) => {
      const hit = cellAt(e);
      if (!hit) { hover = null; cursor.hidden = true; readout.hide(); canvas.style.cursor = ""; return; }
      hover = hit; canvas.style.cursor = "pointer";
      placeCursor(hit.r, hit.c);
      readout.show(lay.xs[hit.c] + lay.cellW / 2, lay.ys[hit.r], readoutFor(hit.r, hit.c));
    }),
    on(canvas, "pointerleave", () => { hover = null; cursor.hidden = true; readout.hide(); }),
    on(canvas, "click", (e) => {
      const hit = cellAt(e);
      if (hit) { showOnChart(hit.r, hit.c); return; }
      // a model row's name: its page
      if (!lay || view.rows !== "model") return;
      const rect = canvas.getBoundingClientRect(), x = e.clientX - rect.left, y = e.clientY - rect.top;
      const r = lay.ys.findIndex((y0) => y >= y0 && y < y0 + ROW_H);
      if (x < lay.labelW && r >= 0) import("../../features/ModelSheet.js").then((m) => m.openModel(grid.rows[r].key, ctx));
    }),
  ];

  /* A cell's forecast on the chart: its place, its week (snapped to a round) and its model, charted and
   * focused; then up to the chart. */
  function showOnChart(r, c) {
    const keys = { [view.rows]: grid.rows[r].key, [view.cols]: grid.cols[c].key };
    const s = store.get(), patch = {};
    if (keys.location) { const l = manifest.locationById.get(keys.location) || P.byAbbr.get(keys.location); if (l) patch.location = l.id; }
    if (keys.date) { const iso = nearestRound(keys.date, manifest); if (iso) patch.date = iso; }
    const model = keys.model ?? (view.model !== "truth" ? view.model : null);
    if (model) {
      if (model === baseId()) patch.sel = setBaseline(s.sel, true);
      else if (manifest.modelById.has(model)) patch.sel = chartModel(s.sel, model);
      patch.focus = model;
    }
    store.set(patch);
    document.getElementById("view")?.scrollIntoView({ behavior: reducedMotion() ? "auto" : "smooth" });
  }

  // ---------------------------------------------------------------- reacting
  const redraw = perFrame(draw);
  const ro = new ResizeObserver(redraw);
  ro.observe(f.body);
  const screen = onScreen(el);
  // off screen, the latest ask waits as a full load (a soft one could hide a rebuild)
  const later = (soft = false) => (screen.visible() ? load(false, soft) : screen.run(() => load()));
  offs.push(
    () => ro.disconnect(),
    () => screen.off(),
    onDprChange(redraw),
    onThemeChange(() => { resetColors(); redraw(); }),
    store.on((s, prev, changed) => {
      if (changed.has("target")) { view = normalizeView(view, counts()); syncLine(); }
      if (changed.has("sel")) syncLine();
      if (["target", "scope", "sel"].some((k) => changed.has(k))) later();
      else if (changed.has("location") || changed.has("date")) later(true);
    }),
  );
  syncLine();
  load();

  return { destroy() { slot._ctl?.abort(); offs.forEach((off) => off()); readout.el.remove(); } };
}
