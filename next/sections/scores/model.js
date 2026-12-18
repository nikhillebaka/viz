/* The leaderboard's logic, without DOM: the /api/next/metrics request for a scope, rows from its response
 * (horizon subsets, log scale), sorting and ranks, score colors, the scope line's words, exports and the
 * CLI command. Pure (node tests run it). */
import { HORIZONS, seasonWeekEnd, startYearOf } from "../scope.js";

export const LEVELS = Object.freeze([0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95, 0.98]);
export const SMALL = 10;          // fewer scored forecasts than this: a small sample
export const DASH = "–";

/* ------------------------------------------------------------------ request */

/**
 * The /api/next/metrics query for a scope. With a horizon subset the server scores only those horizons
 * (`query`); `full` is the same scope on every horizon, for the by-horizon columns (null without a subset). When `query` scores every model,
 * `quick` is the same scope on just the selected models and the baseline: a fraction of the cost, so the
 * table can show them while the full pool loads, and the pool "Wins" is counted in (null otherwise:
 * `query` already is that).
 * @param {ReturnType<import("../scope.js").scopeOf>} scope
 * @param {{ target: string, selected: string[], allSeasons: string[] }} o
 * @returns {{ query: string, full: string | null, quick: string | null, key: string, models: "all" | string[] }}
 *   key identifies the response
 */
function applyScopeFilters(p, scope, { allSeasons = [], availableHorizons = HORIZONS } = {}) {
  const all = allSeasons.length > 1 && scope.seasons.length === allSeasons.length;
  p.set("season", all ? "all" : scope.seasons.join(","));
  p.set("fair", scope.fair ? "1" : "0");
  if (scope.weeks) p.set("weeks", `${scope.weeks[0]}-${scope.weeks[1]}`);
  if (scope.phase) p.set("phase", scope.phase);
  const hs = scope.horizons && scope.horizons.length < availableHorizons.length ? [...scope.horizons].sort((a, b) => a - b) : null;
  return hs;
}

export function metricsRequest(scope, { target, selected, allSeasons, availableHorizons = HORIZONS }) {
  const p = new URLSearchParams();
  p.set("target", target);
  p.set("location", scope.location);
  p.set("date", scope.round || "all");
  const hs = applyScopeFilters(p, scope, { allSeasons, availableHorizons });
  // relative WIS among every model in scope, so adding a model never moves anyone else's number;
  // shared-only (common tasks) is defined among the selected models, so it scores just those
  const picked = [...new Set([...selected, scope.baseline].filter(Boolean))].sort();
  const models = scope.rank === "all" && !scope.fair ? "all" : picked;
  p.set("models", models === "all" ? "all" : models.join(","));
  if (scope.baseline) p.set("baseline", scope.baseline);
  const full = hs ? p.toString() : null;
  if (hs) p.set("horizons", hs.join(","));
  const query = p.toString();
  let quick = null;
  if (models === "all" && picked.length) { p.set("models", picked.join(",")); quick = p.toString(); }
  return { query, full, quick, key: query, models };
}

/**
 * Query string for `/api/next/model-locations` matching the active leaderboard evaluation scope.
 * @param {string} id
 * @param {ReturnType<import("../scope.js").scopeOf>} scope
 * @param {{ target: string, selected?: string[], allSeasons?: string[], availableHorizons?: number[], baseline?: string | null }} o
 * @returns {string}
 */
export function modelLocationsQuery(id, scope, { target, selected = [], allSeasons = [], availableHorizons = HORIZONS, baseline = null } = {}) {
  const p = new URLSearchParams();
  p.set("model", id);
  p.set("target", target);
  if (scope.round) p.set("date", scope.round);
  const hs = applyScopeFilters(p, scope, { allSeasons, availableHorizons });
  const effBase = baseline || scope.baseline;
  const picked = [...new Set([...selected, effBase, id].filter(Boolean))].sort();
  const models = scope.rank === "all" && !scope.fair ? "all" : picked;
  p.set("models", models === "all" ? "all" : models.join(","));
  if (effBase) p.set("baseline", effBase);
  if (hs) p.set("horizons", hs.join(","));
  return p.toString();
}

/**
 * Query string for `/api/next/group-scores` in a scope: every place (`group` "location", for place wins)
 * or each forecast round in the scope's places (`group` "reference_date", for rank over time).
 * @param {"location" | "reference_date"} group
 * @param {ReturnType<import("../scope.js").scopeOf>} scope
 * @param {{ target: string, models: "all" | string[], allSeasons?: string[], availableHorizons?: number[] }} o
 * @returns {string}
 */
export function groupScoresQuery(group, scope, { target, models, allSeasons = [], availableHorizons = HORIZONS }) {
  const p = new URLSearchParams();
  p.set("group", group);
  p.set("target", target);
  p.set("location", group === "location" ? "all" : scope.location);
  p.set("date", scope.round || "all");
  const hs = applyScopeFilters(p, scope, { allSeasons, availableHorizons });
  p.set("models", models === "all" ? "all" : [...new Set(models)].filter(Boolean).sort().join(","));
  if (scope.baseline) p.set("baseline", scope.baseline);
  if (hs) p.set("horizons", hs.join(","));
  return p.toString();
}

/**
 * Wins per group from a group-scores response: in each group (a place, a round) the model with the
 * lowest pairwise Relative WIS (log, on the log scale) among `ids` wins it. Groups only one of them
 * forecast don't count.
 * @param {object | null} resp
 * @param {string[]} ids the competing models
 * @param {boolean} log
 * @returns {Map<string, { won: number, competed: number, groups: string[] }>} groups: the ones it won
 */
export function groupWins(resp, ids, log) {
  const out = new Map(ids.map((id) => [id, { won: 0, competed: 0, groups: [] }]));
  if (!resp?.models) return out;
  const key = log ? "rel_wis_log" : "rel_wis";
  const groups = new Map();
  for (const id of ids) {
    for (const [g, e] of Object.entries(resp.models[id] || {})) {
      const v = num(e?.[key]);
      if (v == null || !(e?.n > 0)) continue;
      if (!groups.has(g)) groups.set(g, []);
      groups.get(g).push([id, v]);
    }
  }
  for (const [g, list] of groups) {
    if (list.length < 2) continue;
    const best = Math.min(...list.map(([, v]) => v));
    for (const [id, v] of list) {
      const o = out.get(id);
      o.competed++;
      if (v === best) { o.won++; o.groups.push(g); }
    }
  }
  return out;
}

/**
 * A model's rank over time from a per-round group-scores response: in each round, its rank in that
 * round's own tournament (the models that forecast it), and its rank on the season so far (the server's
 * `cumulative`: the leaderboard's tournament over the season's rounds up to that one, so the newest
 * point is the leaderboard's rank). Like the leaderboard, scores come from the tournament over every
 * model in it, and ranks count only `among` (the leaderboard's rows) when given.
 * @param {object | null} resp
 * @param {string} id
 * @param {{ log?: boolean, among?: Iterable<string> | null }} [o]
 * @returns {{ date: string, rank: number, of: number, cum: number | null, cumOf: number, rel: number }[]}
 *   rounds it forecast, oldest first
 */
export function rankHistory(resp, id, { log = false, among = null } = {}) {
  const key = log ? "rel_wis_log" : "rel_wis", ci = log ? 1 : 0;
  const peers = among ? new Set([...among, id]) : null;
  const counts = (mid) => !peers || peers.has(mid);
  const byDate = new Map();
  for (const [mid, groups] of Object.entries(resp?.models || {})) {
    if (!counts(mid)) continue;
    for (const [d, e] of Object.entries(groups || {})) {
      const v = num(e?.[key]);
      if (v == null || !(v > 0) || !(e?.n > 0)) continue;
      if (!byDate.has(d)) byDate.set(d, new Map());
      byDate.get(d).set(mid, v);
    }
  }
  const rankIn = (vals, mine) => 1 + vals.filter((v) => v < mine).length;
  const out = [];
  for (const d of [...byDate.keys()].sort()) {
    const day = byDate.get(d);
    if (!day.has(id)) continue;
    const mine = day.get(id);
    const cums = Object.entries(resp?.cumulative?.[d] || {}).filter(([mid]) => counts(mid))
      .map(([, x]) => num(x?.[ci])).filter((v) => v != null && v > 0);
    const myCum = num(resp?.cumulative?.[d]?.[id]?.[ci]);
    out.push({
      date: d, rank: rankIn([...day.values()], mine), of: day.size, rel: mine,
      cum: myCum != null && myCum > 0 ? rankIn(cums, myCum) : null, cumOf: cums.length,
    });
  }
  return out;
}

/* ------------------------------------------------------------------ rows */

const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);
const calOf = (cal) => LEVELS.map((l) => {
  if (!cal) return null;
  const k = Object.keys(cal).find((x) => Math.abs(+x - l) < 1e-3);
  return k == null ? null : num(cal[k]);
});

/**
 * Leaderboard rows from a /api/next/metrics response.
 * @param {object} resp the response (scored on the scope's horizons)
 * @param {{ ids: string[], baseline: string, scale: "natural" | "log", full?: object | null,
 *           wins?: object | null, pending?: boolean, label(id: string): string, team?(id: string): string }} o
 *   ids: the models to show (the baseline is added); full: the response on every horizon, read for
 *   `byH` when `resp` covers a horizon subset (default `resp`); wins: the response "Wins" is read from
 *   (the selected models' own; default `resp`, null: not here yet); pending: `resp` is the quick
 *   (selected-only) response standing in for the full pool, so relative WIS is not shown yet
 * @returns {object[]} one row per id (and the baseline), in `ids` order, baseline last. A row: { id,
 *   label, team, baseline, active, pending, note, seasons, n, rounds: [available, total], q, rel, wis,
 *   mae, cov50, cov80, cov95, sharp, per100k, bias, wins, competed, comp: { spread, over, under },
 *   cal: (number|null)[] by LEVELS, byH: { [h]: { wis, rel, ref, comp, cal, n } } }.
 *   byH's rel is the ratio of mean WIS to the baseline's at that horizon (ref "baseline"), or, where the
 *   baseline has no forecasts, to the geometric mean of the scored models' (ref "pool"). comp is on the
 *   scale asked for (the log-scale decomposition when scale is "log").
 */
export function rowsFrom(resp, { ids, baseline, scale, full = null, wins = resp, pending = false, label, team = () => "" }) {
  const byId = new Map((resp?.rankings || []).map((r) => [r.model_id, r]));
  const winsById = new Map((wins?.rankings || []).map((r) => [r.model_id, r]));
  const allH = full ? new Map((full.rankings || []).map((r) => [r.model_id, r])) : byId;
  const isCat = !!resp?.is_categorical || (resp?.rankings || []).some((r) => r.has_data_in_scope && r.wis == null && (r.rps != null || r.log_score != null));
  const ordinal = resp?.ordinal !== false;
  const rankMetric = resp?.rank_metric || (ordinal ? "rps" : "log_score");
  const log = scale === "log";
  const eff = resp?.baseline_model || baseline;
  const effBaseId = full?.baseline_model || eff;
  const base = allH.get(effBaseId) || allH.get(baseline);
  const wisKey = log ? "wis_log" : "wis";
  const hValKey = isCat ? rankMetric : wisKey;
  const hSet = new Set(HORIZONS);
  for (const entry of allH.values()) {
    for (const k of Object.keys(entry?.by_horizon || {})) {
      const n = Number(k);
      if (Number.isInteger(n)) hSet.add(n);
    }
  }
  const hs = [...hSet].sort((a, b) => a - b);
  // the reference each horizon's ratio is over: the baseline's score there, or, where the baseline makes
  // no forecasts (a 4-week baseline past 4 weeks, in a hub with season-long models), the geometric mean
  // of every scored model's there ("pool"), so those horizons still read as better or worse than the field
  const baseH = {}, refKind = {};
  for (const h of hs) {
    const b = num(base?.by_horizon?.[h]?.[hValKey]);
    if (b) { baseH[h] = b; refKind[h] = "baseline"; continue; }
    const vals = [...allH.values()].map((e) => num(e?.by_horizon?.[h]?.[hValKey])).filter((v) => v > 0);
    baseH[h] = vals.length >= 2 ? Math.exp(vals.reduce((a, v) => a + Math.log(v), 0) / vals.length) : null;
    refKind[h] = baseH[h] ? "pool" : null;
  }
  const cKey = (k) => (log ? `${k}_log` : k);

  const want = [...ids.filter((id) => id !== baseline), baseline].filter((id, i, a) => id && a.indexOf(id) === i);
  return want.map((id) => {
    const r = byId.get(id);
    const isBase = id === baseline;
    const active = isCat
      ? !!(r && r.has_data_in_scope && r.count > 0 && (num(r.rps) != null || num(r.log_score) != null))
      : !!(r && r.has_data_in_scope && num(r.wis) != null && r.count > 0);
    const byH = {};
    const rh = allH.get(id);
    const isEffBase = id === effBaseId;
    for (const h of hs) {
      const b = rh?.by_horizon?.[h];
      const w = num(b?.[hValKey]);
      byH[h] = b ? {
        wis: num(b?.[wisKey]),
        rps: num(b.rps),
        logScore: num(b.log_score),
        brier: num(b.brier),
        hitMode: num(b.hit_mode),
        n: num(b.count) || 0,
        rel: isEffBase && refKind[h] === "baseline" ? ((num(b.count) || 0) > 0 && w != null ? 1 : null) : (w != null && baseH[h] ? w / baseH[h] : null),
        ref: refKind[h],
        comp: { spread: num(b[cKey("sharpness_component")]), over: num(b[cKey("overprediction_penalty")]), under: num(b[cKey("underprediction_penalty")]) },
        cal: calOf(b.calibration),
      } : null;
    }
    const row = {
      id, label: label(id), team: team(id), baseline: isBase, active,
      isCategorical: isCat, ordinal,
      pending: !!r?.pending_truth, note: r?.status_note || (r ? "" : "No forecasts in scope"),
      seasons: r?.active_seasons || [],
      n: active ? r.count : 0,
      rounds: [r?.scope_rounds_available ?? 0, r?.scope_rounds_total ?? 0],
      q: r?.quantile_count ?? null, q23: r ? r.has_23_quantiles !== false : true,
      rel: null, wis: null, mae: null, cov50: null, cov80: null, cov95: null, sharp: null, per100k: null, bias: null,
      rps: null, logScore: null, brier: null, hitMode: null,
      wins: null, competed: null, winsLoc: null, competedLoc: null, comp: { spread: null, over: null, under: null },
      cal: LEVELS.map(() => null), byH,
    };
    if (!active) return row;
    if (isCat) {
      row.rps = num(r.rps);
      row.logScore = num(r.log_score);
      row.brier = num(r.brier);
      row.hitMode = num(r.hit_mode);
    } else {
      row.wis = num(r[wisKey]);
      row.mae = num(r[log ? "mae_log" : "mae"]);
      row.cov50 = num(r.cov50); row.cov95 = num(r.cov95);
      row.sharp = num(r.sharpness); row.per100k = num(r.wis_per_100k);
      row.comp = { spread: num(r[cKey("decomp_sharpness")]), over: num(r[cKey("decomp_overpred")]), under: num(r[cKey("decomp_underpred")]) };
      row.bias = biasOf(row.comp);
      row.cal = calOf(r.calibration);
      row.cov80 = row.cal[LEVELS.indexOf(0.8)];
    }
    row.rel = pending ? null : num(r[!isCat && log ? "relative_wis_log" : "relative_wis"]);
    if (isBase && id === eff && !pending) row.rel = 1;
    const w = winsById.get(id);
    row.wins = w ? num(w[!isCat && log ? "weeks_won_log" : "weeks_won"]) : null;
    row.competed = w ? num(w.weeks_competed) || null : null;
    if (row.n === 0) row.active = false;
    return row;
  });
}

/**
 * Horizons in `availableHorizons` where at least one active row has a baseline-comparable `byH[h].rel`.
 * Falls back to `availableHorizons` when none do (e.g. while loading or when a hub has no baseline).
 * @param {object[]} rows from rowsFrom
 * @param {number[]} [availableHorizons=HORIZONS]
 * @returns {number[]}
 */
export function scoredHorizons(rows, availableHorizons = HORIZONS) {
  const hs = availableHorizons?.length ? [...availableHorizons] : [...HORIZONS];
  const active = (rows || []).filter((r) => r.active);
  if (!active.length) return hs;
  const present = hs.filter((h) => active.some((r) => r.byH?.[h]?.rel != null));
  return present.length ? present : hs;
}

/* ------------------------------------------------------------------ sorting and ranks */

/** Sort keys: what they read, and whether a new sort starts best-first ascending. */
export const SORTS = Object.freeze({
  rel: { get: (r) => r.rel, asc: true, score: true },
  wis: { get: (r) => r.wis, asc: true, score: true },
  mae: { get: (r) => r.mae, asc: true, score: true },
  rps: { get: (r) => r.rps, asc: true, score: true },
  logScore: { get: (r) => r.logScore, asc: true, score: true },
  brier: { get: (r) => r.brier, asc: true, score: true },
  hitMode: { get: (r) => r.hitMode, asc: false, score: true },
  cov50: { get: (r) => (r.cov50 == null ? null : Math.abs(r.cov50 - 50)), asc: true, score: true },
  cov80: { get: (r) => (r.cov80 == null ? null : Math.abs(r.cov80 - 80)), asc: true, score: true },
  cov95: { get: (r) => (r.cov95 == null ? null : Math.abs(r.cov95 - 95)), asc: true, score: true },
  per100k: { get: (r) => r.per100k, asc: true, score: true },
  bias: { get: (r) => (r.bias == null ? null : Math.abs(r.bias)), asc: true, score: true },
  sharp: { get: (r) => r.sharp, asc: true, score: false },
  wins: { get: (r) => r.wins, asc: false, score: true },
  winsLoc: { get: (r) => r.winsLoc, asc: false, score: true },
  n: { get: (r) => r.n, asc: false, score: false },
  name: { get: (r) => r.label.toLowerCase(), asc: true, score: false },
  h0: { get: (r) => r.byH[0]?.rel ?? null, asc: true, score: true },
  h1: { get: (r) => r.byH[1]?.rel ?? null, asc: true, score: true },
  h2: { get: (r) => r.byH[2]?.rel ?? null, asc: true, score: true },
  h3: { get: (r) => r.byH[3]?.rel ?? null, asc: true, score: true },
  h4: { get: (r) => r.byH[4]?.rel ?? null, asc: true, score: true },
});
export const DEFAULT_SORT = "rel";

/**
 * Look up sort spec for a leaderboard column, supporting dynamic `h<n>` horizon keys (including negative/extended horizons).
 * @param {string} key
 */
export function sortSpecFor(key) {
  if (Object.prototype.hasOwnProperty.call(SORTS, key)) return SORTS[key];
  const m = /^h(-?\d+)$/.exec(String(key || ""));
  if (m) {
    const h = Number(m[1]);
    return { get: (r) => r.byH?.[h]?.rel ?? null, asc: true, score: true };
  }
  return SORTS[DEFAULT_SORT];
}

/**
 * Rows in table order: ranked rows by the sort (nulls last whatever the direction, ties by name), then
 * the unranked (no forecasts in scope) by name. Ranks only when the sort is a score; ties share one.
 * @param {object[]} rows from rowsFrom
 * @param {string} key a SORTS key
 * @param {boolean} [reversed=false] the opposite of the key's natural direction
 * @returns {{ ranked: object[], unranked: object[], ranks: Map<string, number> }}
 */
export function sortRows(rows, key = DEFAULT_SORT, reversed = false) {
  const s = sortSpecFor(key);
  const asc = s.asc !== reversed;
  const byName = (a, b) => a.label.localeCompare(b.label);
  const ranked = rows.filter((r) => r.active), unranked = rows.filter((r) => !r.active).sort(byName);
  ranked.sort((a, b) => {
    const va = s.get(a), vb = s.get(b);
    if (va == null || vb == null) return va == null && vb == null ? byName(a, b) : va == null ? 1 : -1;
    const c = typeof va === "string" ? va.localeCompare(vb) : va - vb;
    return (asc ? c : -c) || byName(a, b);
  });
  const ranks = new Map();
  if (s.score) {
    let prev, rank = 0;
    ranked.forEach((r, i) => {
      const v = s.get(r);
      if (v == null) return;
      if (i === 0 || v !== prev) rank = i + 1;
      prev = v;
      ranks.set(r.id, rank);
    });
  }
  return { ranked, unranked, ranks };
}

/* ------------------------------------------------------------------ score colors */

/**
 * The --score-1..9 step for a ratio to the baseline: 1 (half or less) … 5 (equal) … 9 (twice or more),
 * on a log scale.
 * @param {number | null} rel
 * @returns {number | null}
 */
export function relLevel(rel) {
  if (!(rel > 0)) return null;
  const t = Math.max(-1, Math.min(1, Math.log2(rel)));
  return 5 + Math.round(t * 4);
}

const REL_MAP_STOPS = Object.freeze([
  [-2, "var(--score-cool-2)"],
  [-1.5, "var(--score-cool-1)"],
  [-1, "var(--score-1)"],
  [-0.75, "var(--score-2)"],
  [-0.5, "var(--score-3)"],
  [-0.25, "var(--score-4)"],
  [0, "var(--score-5)"],
  [0.25, "var(--score-6)"],
  [0.5, "var(--score-7)"],
  [0.75, "var(--score-8)"],
  [1, "var(--score-9)"],
]);

/**
 * Continuous CSS color for a location's Relative WIS in log2 space, expressed via theme tokens and
 * `color-mix()` so theme changes apply without recomputation.
 * @param {number | null} rel
 * @param {{ expanded?: boolean }} [opts] when false, clamps to [0.5, 2]; when true, extends down to 0.25
 * @returns {string | null}
 */
export function relMapColor(rel, { expanded = true } = {}) {
  if (!(rel > 0) || !Number.isFinite(rel)) return null;
  const stops = expanded ? REL_MAP_STOPS : REL_MAP_STOPS.slice(2);
  const x = Math.log2(rel);
  const first = stops[0];
  const last = stops[stops.length - 1];
  if (x <= first[0]) return first[1];
  if (x >= last[0]) return last[1];
  for (let i = 0; i < stops.length - 1; i++) {
    const [x0, c0] = stops[i];
    const [x1, c1] = stops[i + 1];
    if (x <= x1) {
      const pct = Math.round(((x - x0) / (x1 - x0)) * 100);
      if (pct <= 0) return c0;
      if (pct >= 100) return c1;
      return `color-mix(in srgb, ${c1} ${pct}%, ${c0})`;
    }
  }
  return last[1];
}

/**
 * Shared adaptive log2 scale for Relative WIS across a column or tile map: [0.5, 2] by default,
 * expanding cleanly to [0.25, 2] whenever any finite positive value falls below 0.5.
 * @param {Iterable<number | null | undefined>} values
 */
export function relScaleFor(values) {
  let expanded = false;
  if (values) {
    for (const v of values) {
      if (typeof v === "number" && Number.isFinite(v) && v > 0 && v < 0.5) {
        expanded = true;
        break;
      }
    }
  }
  const minLog = expanded ? -2 : -1;
  const maxLog = 1;
  const span = maxLog - minLog;
  const pct = (logVal) => `${Number((((Math.max(minLog, Math.min(maxLog, logVal)) - minLog) / span) * 100).toFixed(4))}%`;
  const tickDefs = expanded
    ? [[0.25, "end"], [0.5, "sub"], [1, "base"], [2, "end"]]
    : [[0.5, "end"], [1, "base"], [2, "end"]];
  const ticks = Object.freeze(tickDefs.map(([value, role]) => Object.freeze({
    value,
    label: String(value),
    pos: pct(Math.log2(value)),
    role,
  })));
  return Object.freeze({
    expanded,
    min: expanded ? 0.25 : 0.5,
    max: 2,
    minLog,
    maxLog,
    zeroPct: pct(0),
    ticks,
    pos(rel) {
      if (!(rel > 0) || !Number.isFinite(rel)) return null;
      return pct(Math.log2(rel));
    },
    color(rel) {
      return relMapColor(rel, { expanded });
    },
  });
}

/**
 * The --score step for a coverage against its target: on target 5; intervals too narrow (under) warm,
 * 6..9; too wide (over) cool, 4..1. One step per 5 percentage points, the first after 2.5.
 * @param {number | null} cov percent
 * @param {number} target percent
 * @returns {number | null}
 */
/**
 * Bias as one number: WIS's overprediction against its underprediction, (over − under) / (over + under),
 * from +1 (every miss too high) through 0 (balanced) to −1 (every miss too low).
 * @param {{ over: number | null, under: number | null }} comp @returns {number | null}
 */
export function biasOf(comp) {
  const o = comp?.over, u = comp?.under;
  if (o == null || u == null || !(o + u > 0)) return null;
  return (o - u) / (o + u);
}
/** The --score step for a bias: 5 balanced (within ±0.1), one step warmer per 0.2 further either way. */
export function biasLevel(b) {
  if (b == null) return null;
  const a = Math.abs(b);
  return a <= 0.1 ? 5 : 5 + Math.min(4, Math.ceil((a - 0.1) / 0.2));
}
/** A bias, signed: "+0.42", "−0.31", "0.00". */
export function fmtBias(b) {
  if (b == null || !Number.isFinite(b)) return DASH;
  const t = Math.abs(b).toFixed(2);
  return t === "0.00" ? t : `${b > 0 ? "+" : "−"}${t}`;
}

export function coverageLevel(cov, target) {
  if (cov == null) return null;
  const d = cov - target, k = Math.min(4, Math.round(Math.abs(d) / 5));
  return d < 0 ? 5 + k : 5 - k;
}

/* ------------------------------------------------------------------ numbers */

const F0 = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
const F1 = new Intl.NumberFormat("en-US", { minimumFractionDigits: 1, maximumFractionDigits: 1 });
/** A score: integers from 100, one decimal from 10, else 3 significant figures. */
export function fmtScore(v) {
  if (v == null || !Number.isFinite(v)) return DASH;
  const a = Math.abs(v);
  if (a >= 100) return F0.format(v);
  if (a >= 10) return F1.format(v);
  if (a === 0) return "0";
  return String(Number(v.toPrecision(3)));
}
export const fmtRel = (v) => (v == null || !Number.isFinite(v) ? DASH : v.toFixed(3));
export const fmtPct = (v) => (v == null || !Number.isFinite(v) ? DASH : F0.format(v));
export const fmtCount = (v) => (v == null || !Number.isFinite(v) ? DASH : F0.format(v));

/* ------------------------------------------------------------------ the scope line's words */

const MON = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", timeZone: "UTC" });

/** "Nov 22 – Mar 7" for a week range in a season (the newest scoped one). */
export function weeksDates(seasonId, weeks) {
  const y = startYearOf(seasonId);
  if (!weeks || !Number.isFinite(y)) return "";
  return `${MON.format(seasonWeekEnd(y, weeks[0]))} – ${MON.format(seasonWeekEnd(y, weeks[1]))}`;
}

export const PHASE_LABEL = Object.freeze({ pre: "Pre-peak", peak: "Peak", post: "Post-peak" });

/**
 * The Dates fragment: "2025–26", "2025–26 · Nov 22 – Mar 7", "3 seasons · Peak", "All seasons", or
 * "Dec 12 round" (Selected date: the chart's round only).
 * @param {ReturnType<import("../scope.js").scopeOf>} scope
 * @param {(id: string) => string} seasonLabel
 * @param {number} seasonCount how many seasons exist
 */
export function datesLabel(scope, seasonLabel, seasonCount) {
  const n = scope.seasons.length;
  if (scope.round) return `${MON.format(Date.parse(`${scope.round}T00:00:00Z`))} round`;
  const parts = [n === 0 ? "No season" : n === 1 ? seasonLabel(scope.seasons[0]) : n === seasonCount ? "All seasons" : `${n} seasons`];
  if (scope.weeks) parts.push(weeksDates(scope.seasons[0], scope.weeks));
  if (scope.phase) parts.push(PHASE_LABEL[scope.phase]);
  return parts.join(" · ");
}

/** The Horizons fragment: "0–3 wk", "1–4 wk", "0, 2 wk", or "0–3 mo". */
export function horizonsLabel(horizons, availableHorizons = HORIZONS, unit = "wk") {
  const hs = horizons || availableHorizons;
  const run = hs.every((h, i) => i === 0 || h === hs[i - 1] + 1);
  if (hs.length === 1) return `${hs[0]} ${unit}`;
  return run ? `${hs[0]}–${hs.at(-1)} ${unit}` : `${hs.join(", ")} ${unit}`;
}

/* ------------------------------------------------------------------ exports */

/**
 * The export's rows, in table order with the table's ranks (old viz's columns, natural scale; on the log
 * scale the log columns the ranks follow are added).
 * @param {object} resp the /api/next/metrics response
 * @param {{ order: string[], ranks: Map<string, number>, scope: object, target: string, scopeLabel: string,
 *           sourceOf(id: string): string, full?: object | null, wins?: object | null }} o
 *   full, wins: as in rowsFrom (the h columns; weeks won among the selected models, as the table)
 * @returns {object[]}
 */
export function exportRows(resp, { order, ranks, scope, target, scopeLabel, sourceOf, full = null, wins = resp }) {
  const byId = new Map((resp?.rankings || []).map((r) => [r.model_id, r]));
  const winsById = new Map((wins?.rankings || []).map((r) => [r.model_id, r]));
  const isCat = !!resp?.is_categorical || (resp?.rankings || []).some((r) => r.has_data_in_scope && r.wis == null && (r.rps != null || r.log_score != null));
  const rankMetric = resp?.rank_metric || (resp?.ordinal === false ? "log_score" : "rps");
  const log = scope.scale === "log";
  const allH = full ? new Map((full.rankings || []).map((r) => [r.model_id, r])) : byId;
  const r2 = (v, d) => (typeof v === "number" && Number.isFinite(v) ? +v.toFixed(d) : null);
  const presentHorizons = [...new Set(
    [...allH.values()].flatMap((row) => Object.keys(row?.by_horizon || {}).map(Number)),
  )].filter(Number.isInteger).sort((a, b) => a - b);
  const csvHorizons = presentHorizons.length ? presentHorizons : [0, 1, 2, 3];
  const quantHKey = { 0: "h0_wis_nowcast", 1: "h1_wis_1wk", 2: "h2_wis_2wk", 3: "h3_wis_3wk" };
  return order.map((id) => {
    const r = byId.get(id) || {};
    if (isCat) {
      const bhCat = (h) => r2(allH.get(id)?.by_horizon?.[h]?.[rankMetric], 3);
      const horizonCols = Object.fromEntries(csvHorizons.map((h) => [`h${h}_score`, bhCat(h)]));
      return {
        rank: ranks.get(id) ?? null, model_id: id, model_type: sourceOf(id),
        tasks_evaluated: r.count ?? 0,
        relative_score: r2(r.relative_wis, 3),
        rps: r2(r.rps, 4),
        log_loss: r2(r.log_score, 4),
        brier_score: r2(r.brier, 4),
        mode_hit_pct: r2(r.hit_mode, 1),
        pct_diff_vs_baseline: r2(r.pct_diff_vs_baseline, 1),
        baseline_model: resp?.baseline_model ?? scope.baseline,
        ...horizonCols,
        target, evaluation_location: scope.location, evaluation_scope: scopeLabel,
        seasons: scope.seasons.join(","), weeks: scope.weeks ? scope.weeks.join("-") : "", phase: scope.phase || "",
        horizons: scope.horizons ? scope.horizons.join(",") : "", rank_among: scope.rank,
        common_tasks_fair: scope.fair ? "true" : "false", has_data_in_scope: !!r.has_data_in_scope, status_note: r.status_note || "",
      };
    }
    const bh = (h) => r2(allH.get(id)?.by_horizon?.[h]?.wis, 2);
    const horizonCols = Object.fromEntries(csvHorizons.map((h) => [quantHKey[h] || `h${h}_wis`, bh(h)]));
    const w = winsById.get(id) || {};
    return {
      rank: ranks.get(id) ?? null, model_id: id, model_type: sourceOf(id), quantiles: r.quantile_count ?? null,
      tasks_evaluated: r.count ?? 0, overall_wis: r2(r.wis, 2), relative_wis: r2(r.relative_wis, 3),
      ...(log ? { overall_wis_log: r2(r.wis_log, 4), relative_wis_log: r2(r.relative_wis_log, 3) } : {}),
      weeks_won: (log ? w.weeks_won_log : w.weeks_won) ?? null, weeks_competed: w.weeks_competed ?? null,
      pct_diff_vs_baseline: r2(r.pct_diff_vs_baseline, 1), wis_per_100k: r2(r.wis_per_100k, 2),
      baseline_model: resp?.baseline_model ?? scope.baseline, mae: r2(r.mae, 2),
      coverage_95_pct: r2(r.cov95, 1), coverage_50_pct: r2(r.cov50, 1), sharpness: r2(r.sharpness, 1),
      bias: r2(biasOf({ over: num(r[log ? "decomp_overpred_log" : "decomp_overpred"]), under: num(r[log ? "decomp_underpred_log" : "decomp_underpred"]) }), 3),
      ...horizonCols,
      target, evaluation_location: scope.location, evaluation_scope: scopeLabel,
      seasons: scope.seasons.join(","), weeks: scope.weeks ? scope.weeks.join("-") : "", phase: scope.phase || "",
      horizons: scope.horizons ? scope.horizons.join(",") : "", rank_among: scope.rank, scale: scope.scale,
      common_tasks_fair: scope.fair ? "true" : "false", has_data_in_scope: !!r.has_data_in_scope, status_note: r.status_note || "",
    };
  });
}

/**
 * Delimited text: CSV (quoted strings, "" escaping) or TSV (tabs and newlines become spaces). CRLF rows,
 * with a UTF-8 BOM so spreadsheets read accents; null is empty.
 * @param {object[]} rows
 * @param {"csv" | "tsv"} kind
 * @returns {string}
 */
export function delimited(rows, kind = "csv") {
  if (!rows.length) return "\ufeff";
  const cols = Object.keys(rows[0]);
  const cell = (v) => {
    if (v == null) return "";
    if (typeof v === "number" || typeof v === "boolean") return String(v);
    const s = String(v);
    return kind === "tsv" ? s.replace(/[\t\r\n]+/g, " ") : `"${s.replace(/"/g, '""')}"`;
  };
  const sep = kind === "tsv" ? "\t" : ",";
  return "\ufeff" + [cols.map((c) => cell(c)).join(sep), ...rows.map((r) => cols.map((c) => cell(r[c])).join(sep))].join("\r\n");
}

/** flusight_eval_{models}_{loc}_{scope}_{target}.{ext}, as old viz names it. */
export function exportName(ids, scope, target, ext) {
  const slug = (s) => String(s).replace(/[^A-Za-z0-9_-]/g, "_");
  const models = ids.length === 1 ? ids[0] : ids.length <= 3 ? ids.join("_") : `${ids.length}_models`;
  const tag = [scope.seasons.join("+"), scope.weeks && `wk${scope.weeks.join("-")}`, scope.phase].filter(Boolean).join("_") || "all";
  return `${slug(`flusight_eval_${models}_${scope.location}_${tag}`)}_${slug(String(target || "flusight").replace(/\s+/g, "_"))}.${ext}`;
}

/**
 * The command that reproduces these scores with viz/score_cli.py: the selected models and the baseline,
 * as the table's own selected-only request. Hub models are left out (the CLI scores repository and local
 * models only); with none left it scores `all`. What the CLI can't match (relative WIS ranked among
 * every model, a horizon subset, the log scale, hub models) is named in a trailing shell comment.
 * @param {{ ids: string[], scope: object, target: string, defaultTarget: string, isHub(id: string): boolean,
 *           hubBaseline: string, allSeasons: number }} o
 * @returns {string}
 */
export function cliCommand({ ids, scope, target, defaultTarget, isHub, hubBaseline, allSeasons }) {
  const wanted = [...new Set([...ids, scope.baseline].filter(Boolean))];
  const models = wanted.filter((id) => !isHub(id));
  const q = (s) => (/^[\w.,:+-]+$/.test(s) ? s : `"${s.replace(/(["\\$`])/g, "\\$1")}"`);
  const season = allSeasons > 1 && scope.seasons.length === allSeasons ? "all" : scope.seasons.join(",");
  const parts = ["python3 viz/score_cli.py", `--models ${models.length ? models.join(",") : "all"}`];
  if (season) parts.push(`--season ${season}`);
  if (scope.weeks) parts.push(`--weeks ${scope.weeks[0]}-${scope.weeks[1]}`);
  if (scope.phase) parts.push(`--phase ${scope.phase}`);
  parts.push(`--location ${q(scope.location)}`);
  if (target && target !== defaultTarget) parts.push(`--target ${q(target)}`);
  if (scope.baseline && scope.baseline !== hubBaseline) parts.push(`--baseline ${q(scope.baseline)}`);
  if (scope.fair) parts.push("--fair");
  const differs = [
    scope.rank === "all" && !scope.fair && "Rel. WIS among these only",
    scope.horizons && `${horizonsLabel(scope.horizons)} not in CLI`,
    scope.scale === "log" && "log scale not in CLI",
    models.length < wanted.length && "hub models left out",
  ].filter(Boolean);
  if (differs.length) parts.push(`# ${differs.join(" · ")}`);
  return parts.join(" ");
}
