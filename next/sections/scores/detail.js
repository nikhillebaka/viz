/* An expanded leaderboard row: one model's detail. Anatomy by horizon, coverage curve against the baseline's, a state tile grid in the score
 * colors, one tick per round, and facts from /api/model-details. Paper, not a panel. */
import { h, safeHref } from "../../lib/dom.js";
import { horizonText } from "../../lib/format.js";
import { linear } from "../../lib/scale.js";
import { tooltip } from "../../ui/floating.js";
import { TILES, COLUMNS } from "../../features/LocationPicker.js";
import { classifyHubGeo } from "../../geo/picker_geo.js";
import { EU_GRID_PROPORTIONED, EU_TILES_PROPORTIONED, EU_TILES_PROPORTIONED_UK_SPLIT } from "../../geo/eu_tiles.js";
import { LEVELS, fmtScore, fmtRel, relScaleFor, modelLocationsQuery, groupScoresQuery, rankHistory } from "./model.js";
import { loadDetails, loadPlaces, loadGroups } from "./data.js";
import { targetHorizons } from "../scope.js";
import { s } from "./figures.js";
import { seriesColor } from "../../chart/layout.js";
import { slotOf } from "../../features/selection.js";

const MON = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
const fmtIso = (iso) => MON.format(Date.parse(`${iso}T00:00:00Z`));

/**
 * @param {object} row the model's leaderboard row
 * @param {object | undefined} base the baseline's row
 * @param {{ ctx: object, scope: object, baseline: string, goTo(patch: { date?: string, location?: string }): void }} o
 *   baseline: the baseline the scores are relative to (the server's, when the scope's has no forecasts)
 * @returns {HTMLElement}
 */
export function detail(row, base, { ctx, scope, baseline, goTo }) {
  const { manifest, store } = ctx;
  const el = h("div", { class: "sc-detail", role: "region", "aria-label": `${row.label} detail` });
  const block = (title, ...kids) => h("div", { class: "sc-block" }, h("div", { class: "sc-block-title" }, ...(Array.isArray(title) ? title : [title])), ...kids);

  // anatomy by horizon: spread, over, under as one thin bar per horizon, toggleable between raw WIS and 100% share
  const hs = Object.keys(row.byH || {}).map(Number).filter((k) => Number.isFinite(k) && row.byH[k]?.wis != null).sort((a, b) => a - b);
  const tot = (c) => (c.spread || 0) + (c.over || 0) + (c.under || 0);
  const max = Math.max(1e-9, ...hs.map((k) => tot(row.byH[k].comp)));
  const tMeta = manifest.targetById.get(store.get().target);
  let share = false;
  const anatomy = h("div", { class: "sc-anat" });
  const shareBtn = h("button", {
    type: "button",
    class: "sc-fig-toggle",
    "aria-pressed": "false",
    onclick: () => { share = !share; renderAnatomy(); },
  }, "WIS");
  tooltip(shareBtn, "Switch between raw WIS and component share");
  const renderAnatomy = () => {
    shareBtn.textContent = share ? "Share" : "WIS";
    shareBtn.setAttribute("aria-pressed", String(share));
    if (!hs.length) {
      anatomy.replaceChildren(h("span", { class: "sc-quiet" }, "–"));
      return;
    }
    anatomy.replaceChildren(...hs.map((k) => {
      const c = row.byH[k].comp, t = tot(c);
      const pct = (part) => (t > 0 ? Math.round(((part || 0) / t) * 100) : 0);
      const rEl = h("div", { class: "sc-anat-row" },
        h("span", { class: "sc-anat-h mono" }, horizonText(k, tMeta, { short: true })),
        h("span", { class: "sc-anat-bar", style: { "--w": `${t > 0 ? (share ? 100 : (t / max) * 100) : 0}%` } },
          ...[["spread", "sc-c1"], ["over", "sc-c2"], ["under", "sc-c3"]].map(([keyName, cls]) => h("i", { class: cls, style: { flexGrow: String(t ? (c[keyName] || 0) / t : 0) } }))),
        h("span", { class: "sc-anat-v mono" }, fmtScore(t)));
      tooltip(rEl, `${horizonText(k, tMeta, { short: true })} · WIS ${fmtScore(t)} · spread ${pct(c.spread)}% · over ${pct(c.over)}% · under ${pct(c.under)}%`);
      return rEl;
    }));
  };
  renderAnatomy();
  const key = h("div", { class: "sc-key" }, ...[["sc-c1", "spread"], ["sc-c2", "over"], ["sc-c3", "under"]].map(([c, l]) => h("span", null, h("i", { class: c }), l)));

  // coverage: empirical vs nominal at every level, the baseline in grey
  const cov = s("svg", { class: "sc-cov", role: "img", "aria-label": "Coverage by interval level" });
  // a model on the fan chart draws in its chart colour here too
  const slot = slotOf(ctx.store.get().sel, row.id);
  requestAnimationFrame(() => drawCoverage(cov, row, base, slot == null ? null : seriesColor(slot)));

  const byAbbr = new Map();
  for (const l of manifest.locations) {
    const prev = byAbbr.get(l.abbr);
    if (!prev || (l.level === "state" && prev.level !== "state")) byAbbr.set(l.abbr, l);
  }
  const geoCls = classifyHubGeo(manifest);
  const { tileClass, gridCols, items: tileItems } = buildTileLayout(geoCls, manifest, byAbbr);
  const tiles = h("div", {
    class: ["sc-tiles", tileClass],
    style: gridCols ? { "--cols": String(gridCols) } : undefined,
  });
  const mapKey = (!row.baseline && scope.seasons.length) ? h("div", { class: "sc-map-key" }) : null;
  const mapKeyTip = mapKey ? tooltip(mapKey, "") : null;
  function renderMapKey(scale) {
    if (!mapKey) return;
    mapKey.replaceChildren(
      h("span", { class: "sc-map-end" }, "better"),
      h("div", { class: "sc-map-scale" },
        h("span", { class: ["sc-map-ramp", scale.expanded && "is-expanded"], "aria-hidden": "true" },
          ...scale.ticks
            .filter((t) => t.role === "sub" || t.role === "base")
            .map((t) => h("i", { class: ["sc-map-tick", t.role === "base" ? "is-base" : "is-sub"], style: { left: t.pos } }))),
        h("div", { class: "sc-map-ticks mono", "aria-hidden": "true" },
          ...scale.ticks.map((t) => h("span", { style: { left: t.pos } }, t.label)))),
      h("span", { class: "sc-map-end" }, "worse"),
    );
    mapKeyTip?.set(`Relative WIS vs baseline · < 1 better (down to ${scale.min}), 1 = baseline, > 1 worse`);
  }
  renderMapKey(relScaleFor([]));
  const subs = h("div", { class: "sc-subs" });
  const facts = h("div", { class: "sc-facts" });
  const rankSvg = s("svg", { class: "sc-rankfig", role: "img", "aria-label": "Rank over time" });
  let rankLog = scope.scale === "log", rankResp;
  const rankBtn = h("button", {
    type: "button", class: "sc-fig-toggle", "aria-pressed": String(rankLog),
    onclick: () => { rankLog = !rankLog; drawRankNow(); },
  });
  tooltip(rankBtn, "Rank by Relative WIS or Relative log WIS");
  const drawRankNow = () => {
    rankBtn.textContent = rankLog ? "Rel. log WIS" : "Rel. WIS";
    rankBtn.setAttribute("aria-pressed", String(rankLog));
    if (rankResp === undefined) return;
    if (rankResp === null) return drawRank(rankSvg, [], { failed: true });
    const slot = slotOf(store.get().sel, row.id);
    // ranked among the leaderboard's rows (the selected models and the baseline), as its Rank column
    const among = [...store.get().sel.selected, baseline || scope.baseline].filter(Boolean);
    drawRank(rankSvg, rankHistory(rankResp, row.id, { log: rankLog, among }), { color: slot == null ? null : seriesColor(slot), goTo, log: rankLog });
  };
  drawRankNow();

  el.append(
    block(["Anatomy", ...(hs.length ? [h("span", { class: "sc-sep", "aria-hidden": "true" }, "·"), shareBtn] : []), h("span", { class: "sc-block-sub" }, [scope.horizons ? "all horizons" : "by horizon", scope.scale === "log" && "log scale"].filter(Boolean).join(" · "))], anatomy, key),
    block(["Coverage", h("span", { class: "sc-block-sub" }, "empirical vs nominal")], h("div", { class: "sc-cov-wrap" }, cov)),
    block(["Locations", h("span", { class: "sc-block-sub" }, "Rel. WIS · all places")], tiles, ...(mapKey ? [mapKey] : [])),
    block(["Rank", h("span", { class: "sc-sep", "aria-hidden": "true" }, "·"), rankBtn, h("span", { class: "sc-block-sub" }, "season to date")], h("div", { class: "sc-rank-wrap" }, rankSvg)),
    h("div", { class: "sc-block sc-span2" }, h("div", { class: "sc-block-title" }, "Submissions"), subs),
    h("div", { class: "sc-block sc-wide" }, facts),
  );

  // per location: pairwise tournament relative WIS, WIS, and count matching the leaderboard scope
  if (scope.seasons.length && !row.baseline) {
    const st = store.get();
    const isLog = scope.scale === "log";
    const query = modelLocationsQuery(row.id, scope, {
      target: st.target,
      selected: st.sel.selected,
      allSeasons: (manifest.seasons || []).map((x) => x.id),
      availableHorizons: targetHorizons(manifest, st.target),
      baseline: baseline || scope.baseline,
    });
    tiles.append(h("span", { class: "sc-quiet" }, "Loading"));
    loadPlaces(query).then(({ locations }) => {
      const resolved = tileItems.map((it) => {
        const { loc, key: k } = it;
        const entry = loc ? (locations.get(loc.id) ?? locations.get(loc.abbr) ?? locations.get(k)) : null;
        return {
          it,
          rel: entry ? (isLog ? entry.rel_wis_log : entry.rel_wis) : null,
          wis: entry ? (isLog ? entry.wis_log : entry.wis) : null,
          n: entry?.n ?? null,
        };
      });
      const scale = relScaleFor(resolved.map((x) => x.rel));
      renderMapKey(scale);
      tiles.replaceChildren(...resolved.map(({ it, rel, wis, n }) => {
        const { loc, label } = it;
        const color = scale.color(rel);
        const gridStyle = it.col != null
          ? {
            gridColumn: it.w > 1 ? `${it.col} / span ${it.w}` : String(it.col),
            gridRow: it.h > 1 ? `${it.row} / span ${it.h}` : String(it.row),
          }
          : {};
        const t = h("button", {
          type: "button", class: ["sc-tile", !color && "is-empty"], disabled: !loc || null,
          style: { ...gridStyle, "--c": color },
          "aria-label": label, onclick: () => loc && goTo({ location: loc.id }),
        });
        const tip = rel == null && wis == null
          ? `${label} · –`
          : [
            label,
            rel != null && `Rel. WIS ${fmtRel(rel)}`,
            wis != null && `${isLog ? "Log WIS" : "WIS"} ${fmtScore(wis)}`,
            n != null && `${n} ${n === 1 ? "forecast" : "forecasts"}`,
          ].filter(Boolean).join(" · ");
        tooltip(t, tip);
        return t;
      }));
    }, () => tiles.replaceChildren(h("span", { class: "sc-quiet" }, "Can't load locations")));
  } else tiles.append(h("span", { class: "sc-quiet" }, row.baseline ? "Baseline · 1.000 everywhere" : "–"));

  // rank over time: each round's pairwise tournament (every model in scope, or the selected ones when the
  // scores are among those), in the scope's places and horizons; ranks count the leaderboard's rows
  if (scope.seasons.length) {
    const st = store.get();
    const models = scope.rank === "all" && !scope.fair ? "all" : [...st.sel.selected, baseline || scope.baseline, row.id];
    const q = groupScoresQuery("reference_date", scope, {
      target: st.target, models,
      allSeasons: (manifest.seasons || []).map((x) => x.id),
      availableHorizons: targetHorizons(manifest, st.target),
    });
    requestAnimationFrame(() => drawRank(rankSvg, null, {}));
    loadGroups(q).then((resp) => { rankResp = resp; requestAnimationFrame(drawRankNow); },
      () => { rankResp = null; requestAnimationFrame(drawRankNow); });
  } else requestAnimationFrame(() => drawRank(rankSvg, [], {}));

  loadDetails(row.id).then((d) => {
    renderSubs(subs, d, scope, manifest, goTo);
    renderFacts(facts, d, row, manifest);
  }, () => { subs.replaceChildren(h("span", { class: "sc-quiet" }, "Can't load details")); });
  return el;
}

/* Adapt mini-map tile grid to the active hub's geography (US states, Europe countries, or generic list). */
function buildTileLayout(geoCls, manifest, byAbbr) {
  if (geoCls.kind === "eu-countries") {
    const spec = geoCls.ukSplitAvailable ? EU_TILES_PROPORTIONED_UK_SPLIT : EU_TILES_PROPORTIONED;
    return {
      tileClass: "is-eu",
      gridCols: EU_GRID_PROPORTIONED.cols,
      items: Object.entries(spec).map(([id, [c, r, w = 1, hSpan = 1]]) => {
        const loc = manifest.locationById.get(id) || byAbbr.get(id) || null;
        return { key: loc?.abbr || id, loc, label: loc?.name || id, col: c, row: r, w, h: hSpan };
      }),
    };
  }
  if (geoCls.kind !== "us-states" && geoCls.kind !== "us-metrocast") {
    const leaves = (manifest.locations || []).filter((l) => !l.is_aggregate);
    const list = leaves.length ? leaves : (manifest.locations || []);
    return {
      tileClass: "is-generic",
      gridCols: null,
      items: list.slice(0, 60).map((loc) => ({ key: loc.abbr || loc.id, loc, label: loc.name || loc.id, col: null, row: null, w: 1, h: 1 })),
    };
  }
  return {
    tileClass: null,
    gridCols: COLUMNS,
    items: Object.entries(TILES).map(([abbr, [cx, cy]]) => {
      const loc = byAbbr.get(abbr) || null;
      return { key: abbr, loc, label: loc?.name || abbr, col: cx + 1, row: cy + 1, w: 1, h: 1 };
    }),
  };
}

function drawCoverage(svg, row, base, color) {
  const w = svg.clientWidth || 220, hh = svg.clientHeight || 150;
  svg.setAttribute("viewBox", `0 0 ${w} ${hh}`);
  const pad = { l: 28, r: 8, t: 6, b: 18 };
  const X = linear([0, 100], [pad.l, w - pad.r]), Y = linear([0, 100], [hh - pad.b, pad.t]);
  const g = s("g", { class: "sc-axis" });
  for (const t of [0, 50, 100]) {
    g.append(s("line", { x1: pad.l, x2: w - pad.r, y1: Y(t), y2: Y(t), class: "sc-grid" }));
    g.append(s("text", { x: pad.l - 6, y: Y(t), class: "sc-tick", "text-anchor": "end", "dominant-baseline": "middle", text: String(t) }));
    g.append(s("text", { x: X(t), y: hh - 4, class: "sc-tick", "text-anchor": "middle", text: `${t}%` }));
  }
  g.append(s("line", { x1: X(0), y1: Y(0), x2: X(100), y2: Y(100), class: "sc-ref" }));
  svg.append(g);
  const line = (r, cls) => {
    const pts = LEVELS.map((l, i) => [l * 100, r?.cal[i]]).filter(([, v]) => v != null);
    if (!pts.length) return;
    const style = cls.includes("is-emph") && color ? `stroke:${color}` : null;
    svg.append(s("path", { d: pts.map(([x, y], i) => `${i ? "L" : "M"}${X(x).toFixed(1)},${Y(y).toFixed(1)}`).join(""), class: cls, style }));
    if (cls.includes("is-emph")) for (const [x, y] of pts) svg.append(s("circle", { cx: X(x), cy: Y(y), r: 2, class: "sc-pt-solid", style: color ? `fill:${color}` : null }));
  };
  if (base && base.id !== row.id) line(base, "sc-line-base");
  line(row, "sc-line-solid is-emph");
}

/* rank on the season so far (the line: the leaderboard's tournament up to each round, rank 1 on top) and
 * in each round's own tournament (dots); the axis spans only the ranks reached; a dot opens its round */
function drawRank(svg, pts, { color, goTo, log = false, failed = false }) {
  const w = svg.clientWidth || 240, hh = svg.clientHeight || 112;
  svg.replaceChildren();
  svg.setAttribute("viewBox", `0 0 ${w} ${hh}`);
  const pad = { l: 28, r: 8, t: 6, b: 18 };
  if (!pts?.length) {
    svg.append(s("text", { x: w / 2, y: hh / 2, class: "sc-tick", "text-anchor": "middle", text: pts == null ? "Loading" : failed ? "Can't load" : "No scored rounds" }));
    return;
  }
  const ranks = pts.flatMap((p) => [p.rank, p.cum]).filter((v) => v != null);
  let lo = Math.min(...ranks), hi = Math.max(...ranks);
  if (lo <= 3) lo = 1;
  if (hi - lo < 4) hi = lo + 4;
  const t0 = Date.parse(`${pts[0].date}T00:00:00Z`), t1 = Date.parse(`${pts.at(-1).date}T00:00:00Z`);
  const X = linear([t0, Math.max(t1, t0 + 1)], [pad.l, w - pad.r]);
  const Y = linear([lo, hi], [pad.t, hh - pad.b]);
  const xOf = (p) => X(Date.parse(`${p.date}T00:00:00Z`));
  const g = s("g", { class: "sc-axis" });
  for (const v of [lo, Math.round((lo + hi) / 2), hi]) {
    g.append(s("line", { x1: pad.l, x2: w - pad.r, y1: Y(v), y2: Y(v), class: "sc-grid" }));
    g.append(s("text", { x: pad.l - 6, y: Y(v), class: "sc-tick", "text-anchor": "end", "dominant-baseline": "middle", text: `#${v}` }));
  }
  const MONF = new Intl.DateTimeFormat("en-US", { month: "short", timeZone: "UTC" });
  let lastM = "", lastX = -Infinity;
  for (const p of pts) {
    const m = MONF.format(Date.parse(`${p.date}T00:00:00Z`)), x = xOf(p);
    if (m === lastM || x - lastX < 32) continue;
    lastM = m; lastX = x;
    g.append(s("text", { x, y: hh - 4, class: "sc-tick", "text-anchor": "middle", text: m }));
  }
  svg.append(g);
  const metric = log ? "Rel. log WIS" : "Rel. WIS";
  const style = color ? `stroke:${color}` : null;
  const line = pts.filter((p) => p.cum != null);
  if (line.length) {
    svg.append(s("path", { d: line.map((p, i) => `${i ? "L" : "M"}${xOf(p).toFixed(1)},${Y(p.cum).toFixed(1)}`).join(""), class: "sc-line-solid is-emph", style }));
    const last = line.at(-1);
    svg.append(s("circle", { cx: xOf(last), cy: Y(last.cum), r: 2.5, class: "sc-pt-solid", style: color ? `fill:${color}` : null }));
  }
  // each round's own rank: a small dot, with a larger invisible target for hover and click
  for (const p of pts) {
    const g = s("g", { class: "sc-rank-pt", tabindex: "-1" });
    g.append(s("circle", { cx: xOf(p), cy: Y(p.rank), r: 7, class: "sc-rank-hit" }), s("circle", { cx: xOf(p), cy: Y(p.rank), r: 2 }));
    g.addEventListener("click", () => goTo?.({ date: p.date }));
    tooltip(g, `${fmtIso(p.date)} · #${p.rank} of ${p.of} · ${metric} ${fmtRel(p.rel)}`);
    svg.append(g);
  }
}

/* one tick per hub round in every season the model submitted to (and the scoped ones), newest first:
 * full, partial (some locations), missing. Three seasons show; the rest scroll. */
function renderSubs(el, d, scope, manifest, goTo) {
  const label = (id) => manifest.seasonById.get(id)?.label || id;
  const rows = (d.seasons || [])
    .filter((x) => x.submitted_count > 0 || scope.seasons.includes(x.season))
    .sort((a, b) => b.season.localeCompare(a.season));
  if (!rows.length) { el.replaceChildren(h("span", { class: "sc-quiet" }, "No submissions")); return; }
  el.classList.toggle("is-scroll", rows.length > 3);
  el.replaceChildren(...rows.map((x) => {
    const dates = [...(x.dates || [])].sort((a, b) => a.date.localeCompare(b.date));
    return h("div", { class: "sc-sub-row" },
      h("span", { class: "sc-sub-season mono" }, label(x.season)),
      h("span", { class: "sc-ticks" }, dates.map((dt) => {
        const full = dt.submitted && dt.loc_info?.is_full_coverage !== false;
        const kind = !dt.submitted ? "is-missing" : full ? "is-full" : "is-partial";
        const miss = dt.loc_info?.missing_count ?? dt.loc_info?.missing_locations?.length;
        const b = h("button", { type: "button", class: ["sc-tick-mark", kind], "aria-label": fmtIso(dt.date), onclick: () => goTo({ date: dt.date }) });
        const li = dt.loc_info;
        tooltip(b, `${fmtIso(dt.date)} · ${!dt.submitted ? "missing" : full ? "submitted" : `${li?.locations_count ?? "?"} of ${li?.total_locations ?? "?"} places (${miss} fewer than usual)`}`);
        return b;
      })),
      h("span", { class: "sc-sub-n mono" }, `${x.submitted_count}/${x.total_hub_rounds}`));
  }));
}

function renderFacts(el, d, row, manifest) {
  const md = d.metadata || {}, m = manifest.modelById.get(row.id) || {};
  const hub = d.hub ? manifest.hubs?.find((x) => x.id === d.hub)?.short_label || d.hub : null;
  const line = [
    md.team_name || m.team_name || m.team,
    md.model_name,
    (d.family || m.family) && `${d.family || m.family} family`,
    hub ? `${hub} hub` : d.source,
    row.q && `${row.q} quantiles`,
    md.license,
    (md.designated_model ?? d.designated) ? "designated" : null,
  ].filter(Boolean);
  const methods = md.methods || md.methods_long;
  const siteUrl = safeHref(md.website_url);
  el.replaceChildren(...[
    h("div", { class: "sc-fact-line" }, line.join(" · ")),
    methods ? h("p", { class: "sc-methods" }, methods) : null,
    siteUrl ? h("a", { class: "c-link sc-fact-link", href: siteUrl, target: "_blank", rel: "noopener noreferrer" }, "Website") : null,
  ].filter(Boolean));
}
