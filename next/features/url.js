/* App state ⇄ URL (next/ARCHITECTURE.md, "App state (the store) and the URL").
 *
 *   target  loc  date  models (comma list, "none" = explicitly empty)  chart (ids by color slot, "" for a
 *   free slot)  all=1  base=0  pi (95 · 80 · 50 · none)  rulers=1  focus  lay (layer ids, comma list)
 *   scores' scope: ss (seasons) wk (a-b) ph (pre|peak|post) rd (chart: the chart's round only) hz (horizons) pl (US|current) fair=1 bl (baseline)
 *   rk=sel sc=log; the leaderboard: sort ("-" prefix reverses) cols (optional columns) open (expanded rows)
 *   the view sections (state.views; each section validates its own): hm (heatmap: rows,cols,metric,sort,
 *   scale,horizon,model) mp (map: layer,horizon) pk (peaks: sort,scope,layer)
 *
 * Values that equal the defaults are left out, so a default view has a clean URL. Parameters this page
 * doesn't know (old viz's view, scale, indicators…) are kept as they are. Invalid values are dropped:
 * unknown targets, places and models; a date that isn't a forecast round snaps to the nearest round.
 *
 * parseUrl() and writeUrl() are pure (node tests run them); readUrl() and syncUrl() add the browser. */
import { parseIso } from "../lib/scale.js";
import { targetHorizons, hasUsLocation } from "../sections/scope.js";
import { create, fromLists, chartedBySlot } from "./selection.js";
import { parseLayers } from "./chart/layers.js";

/** The parameters this module owns, in the order they are written. */
export const KEYS = Object.freeze(["z", "hub", "target", "loc", "date", "models", "chart", "all", "base", "pi", "rulers", "focus", "lay", "traj",
  "ss", "wk", "ph", "rd", "hz", "pl", "fair", "bl", "rk", "sc", "sort", "cols", "open", "hm", "mp", "pk"]);

export const COMPRESS_MIN_LEN = 200;

/** Normalizes `targetMeta.dimensions` (server dict or array) to `{ name, values, default }[]`. */
export function targetDimSpecs(targetMeta) {
  const raw = targetMeta?.dimensions;
  if (!raw) return [];
  if (Array.isArray(raw)) {
    return raw
      .map((d) => {
        const values = (d?.values || []).map(String);
        const def = d?.default != null ? String(d.default) : values[0] ?? null;
        return { name: String(d?.name || ""), label: d?.label || d?.name || "", values, default: def };
      })
      .filter((d) => d.name && d.values.length);
  }
  if (typeof raw === "object") {
    return Object.entries(raw)
      .map(([name, info]) => {
        const vals = Array.isArray(info) ? info : (info?.values || []);
        const values = vals.map(String);
        const def = info && !Array.isArray(info) && info.default != null ? String(info.default) : values[0] ?? null;
        const label = (info && !Array.isArray(info) && info.label) || name.replace(/_/g, " ");
        return { name, label, values, default: def };
      })
      .filter((d) => d.name && d.values.length);
  }
  return [];
}

/** Default dimension values map `{ [col]: value }` for `targetId` (empty object when none). */
export function defaultDims(manifest, targetId) {
  const specs = targetDimSpecs(manifest?.targetById?.get(targetId));
  const out = {};
  for (const d of specs) if (d.default != null) out[d.name] = d.default;
  return out;
}

/** True when a target produces categorical PMFs without quantile/sample intervals. */
export function isCategoricalTarget(targetMeta) {
  if (!targetMeta) return false;
  if (targetMeta.is_categorical) return true;
  const ot = targetMeta.output_types;
  return Array.isArray(ot) && ot.length > 0 && ot.includes("pmf") && !ot.includes("quantile") && !ot.includes("sample");
}
export const LEVELS = Object.freeze([0.95, 0.8, 0.5]);
const DEFAULT_LEVELS = Object.freeze([0.95]);
export const DEFAULT_LAYERS = Object.freeze(["asof"]);

/**
 * Valid interval levels, widest first, without duplicates ([] = medians only).
 * @param {unknown} v an array of levels (0.95 …)
 * @returns {number[]}
 */
export function parseLevels(v) {
  const set = new Set(Array.isArray(v) ? v : []);
  return LEVELS.filter((l) => set.has(l));
}

/**
 * The state a view has when nothing says otherwise (no URL, no storage): the manifest's default target,
 * the US, the first three recommended models (never the baseline), defaultDate() for `sel` (else for
 * that default selection), 95%, no rulers.
 * @param {import("../lib/api.js").Manifest} manifest
 * @param {{ selected: string[] }} [sel] the selection the view starts with, which picks the date
 * @returns {{ target: string, location: string, date: string, sel: object, levels: number[], rulers: boolean, focus: null }}
 */
export function defaults(manifest, sel) {
  const target = manifest.targetById.has(manifest.default_target) ? manifest.default_target : manifest.targets?.[0]?.id ?? "";
  const tMeta = manifest.targetById.get(target);
  const tLocs = Array.isArray(tMeta?.locations) && tMeta.locations.length ? new Set(tMeta.locations) : null;
  const okLoc = (id) => !!id && manifest.locationById.has(id) && (!tLocs || tLocs.has(id));
  const pref = manifest.geo?.default_location ?? manifest.default_location;
  const location = okLoc(pref)
    ? pref
    : okLoc(tMeta?.default_location)
      ? tMeta.default_location
      : okLoc("US")
        ? "US"
        : (tMeta?.locations?.find((id) => manifest.locationById.has(id)) ?? manifest.locations?.[0]?.id ?? "US");
  const base = manifest.baselineFor?.(target) ?? manifest.baseline;
  let picks = (manifest.recommended || []).filter((id) => id !== base && manifest.modelById.has(id)).slice(0, 3);
  if (!picks.length && Array.isArray(manifest.models)) {
    picks = manifest.models
      .filter((m) => m?.id && m.id !== base && !m.baseline && !( !(m.targets?.length) && m.peak_targets?.length ) && (!target || !Array.isArray(m.targets) || !m.targets.length || m.targets.includes(target)))
      .sort((a, b) => (b.designated ? 1 : 0) - (a.designated ? 1 : 0) || String(b.last || "").localeCompare(String(a.last || "")) || String(a.id).localeCompare(String(b.id)))
      .slice(0, 3)
      .map((m) => m.id);
  }
  const def = create({ selected: picks });
  return { target, location, date: defaultDate(manifest, sel ?? def), sel: def, levels: [...DEFAULT_LEVELS], layers: [...DEFAULT_LAYERS], rulers: false, focus: null };
}

/**
 * The date a view opens on when nothing names one: the latest round on which a selected model has a
 * forecast (the newest `last` among them, snapped to a round at or before it); with nothing selected, or
 * nothing selected that ever forecast, the latest round any model forecast; else the latest round.
 * Active months come from `manifest.calendar.active_months` when available (defaulting to Nov–Mar).
 * @param {import("../lib/api.js").Manifest} manifest
 * @param {{ selected: string[] }} sel
 * @returns {string} a round's ISO date ("" when there are no rounds)
 */
const DEFAULT_ACTIVE_MONTHS = [11, 12, 1, 2, 3];

export function defaultDate(manifest, sel) {
  const R = manifest.allRounds;
  if (!R.length) return "";
  const months = new Set(
    Array.isArray(manifest?.calendar?.active_months) && manifest.calendar.active_months.length
      ? manifest.calendar.active_months
      : DEFAULT_ACTIVE_MONTHS,
  );
  const inSeason = (iso) => months.has(+iso.slice(5, 7));
  const lastOf = (ids) => { let m = ""; for (const id of ids) { const l = manifest.modelById.get(id)?.last; if (typeof l === "string" && l > m) m = l; } return m; };
  const last = lastOf(sel?.selected ?? []) || lastOf(manifest.modelById.keys());
  if (!last) return R.at(-1).iso;
  let best = null, active = null;
  for (const r of R) if (r.iso <= last) { best = r; if (inSeason(r.iso)) active = r; }
  return (active ?? best ?? R[0]).iso;
}

/**
 * The forecast round nearest a date (ties go to the later round).
 * @param {string} iso
 * @param {import("../lib/api.js").Manifest} manifest
 * @returns {string | null} a round's ISO date, or null when `iso` isn't a date or there are no rounds
 */
export function nearestRound(iso, manifest) {
  const t = parseIso(iso), R = manifest.allRounds;
  if (!Number.isFinite(t) || !R.length) return null;
  let best = R[0];
  for (const r of R) if (Math.abs(r.t - t) <= Math.abs(best.t - t)) best = r;
  return best.iso;
}

const isModel = (manifest, id) => !!id && id !== manifest.baseline && manifest.modelById.has(id);

function modelSets(manifest) {
  const selectable = (manifest?.models || []).filter((m) => isModel(manifest, m.id));
  const sets = [["*", selectable.map((m) => m.id)]];
  const desig = selectable.filter((m) => m.designated).map((m) => m.id);
  if (desig.length) sets.push(["@designated", desig]);
  const srcOf = (m) => (typeof manifest.describeSource === "function" ? manifest.describeSource(m) : null);
  const local = selectable.filter((m) => (srcOf(m) ? srcOf(m).isLocal : (m.source === "local" || m.source === "synthetic"))).map((m) => m.id);
  if (local.length) sets.push(["@local", local]);
  const repo = selectable.filter((m) => (srcOf(m) ? srcOf(m).kind === "repo" : (!m.source || m.source === "repo"))).map((m) => m.id);
  if (repo.length) sets.push(["@repo", repo]);
  const byHub = new Map();
  for (const m of selectable) {
    const isHub = srcOf(m) ? srcOf(m).kind === "hub" : m.source === "hub";
    if (isHub && m.hub) {
      if (!byHub.has(m.hub)) byHub.set(m.hub, []);
      byHub.get(m.hub).push(m.id);
    }
  }
  for (const [hubId, ids] of byHub) sets.push([`@hub:${hubId}`, ids]);
  return new Map(sets);
}

function decodeModels(raw, manifest) {
  if (raw == null || raw.trim() === "none") return [];
  const sets = modelSets(manifest);
  const picked = new Set();
  for (const part of raw.split(",")) {
    const tok = part.trim();
    if (!tok) continue;
    if (isModel(manifest, tok)) { picked.add(tok); continue; }
    if (sets.has(tok)) { for (const id of sets.get(tok)) picked.add(id); continue; }
    if (tok.startsWith("-")) picked.delete(tok.slice(1));
  }
  return [...picked];
}

function encodeModels(selected, manifest) {
  if (!selected.length) return { param: "none", decoded: [] };
  const plain = selected.join(",");
  if (selected.length < 4 || plain.length < 40) return { param: plain, decoded: selected };
  const selSet = new Set(selected);
  let best = null;
  for (const [tok, ids] of modelSets(manifest)) {
    if (ids.length < 4) continue;
    const baseSet = new Set(ids);
    const missing = ids.filter((id) => !selSet.has(id));
    const extra = selected.filter((id) => !baseSet.has(id));
    const cand = [tok, ...missing.map((id) => `-${id}`), ...extra].join(",");
    const exact = missing.length === 0 && extra.length === 0 && cand.length < plain.length;
    const delta = cand.length <= plain.length - 24 && cand.length < plain.length * 0.75;
    if ((exact || delta) && (best == null || cand.length < best.length)) best = cand;
  }
  return best != null ? { param: best, decoded: decodeModels(best, manifest) } : { param: plain, decoded: selected };
}

/**
 * Reads the parameters this module owns. Pure.
 * @param {string | URLSearchParams} search a query string ("?a=b" or "a=b") or params
 * @param {import("../lib/api.js").Manifest} manifest
 * @returns {object} a partial state: any of target, location, date, sel, levels, rulers, focus, layers; plus
 *   `selFlags` ({ showAll?, baseline? }) when the URL sets all / base without a model list, to apply to
 *   whatever selection the page starts with. Invalid values are simply absent.
 */
export function parseUrl(search, manifest) {
  const q = search instanceof URLSearchParams ? search : new URLSearchParams(search);
  const out = {};
  const hub = q.get("hub")?.trim();
  if (hub) {
    if (Array.isArray(manifest.workspace_hubs)) {
      if (manifest.workspace_hubs.some((h) => h.id === hub)) out.hub = hub;
    } else if (!manifest.hub_id || manifest.hub_id === hub) {
      out.hub = hub;
    }
  }
  const target = q.get("target");
  if (target && manifest.targetById.has(target)) out.target = target;
  const loc = q.get("loc");
  if (loc && manifest.locationById.has(loc)) out.location = loc;
  const date = q.has("date") ? nearestRound(q.get("date"), manifest) : null;
  if (date) out.date = date;

  const showAll = q.has("all") ? q.get("all") === "1" : undefined;
  const baseline = q.has("base") ? q.get("base") !== "0" : undefined;
  if (q.has("models") || q.has("chart")) {
    const raw = q.get("models");
    const selected = decodeModels(raw, manifest);
    const flags = { showAll: !!showAll, baseline: !!baseline };
    if (q.has("chart")) {
      const charted = q.get("chart").split(",").map((s) => (isModel(manifest, s.trim()) ? s.trim() : null));
      out.sel = fromLists({ selected, charted, ...flags });
    } else out.sel = create({ selected, ...flags });
  } else if (showAll !== undefined || baseline !== undefined) {
    out.selFlags = {};
    if (showAll !== undefined) out.selFlags.showAll = showAll;
    if (baseline !== undefined) out.selFlags.baseline = baseline;
  }

  if (q.has("pi")) {
    const v = q.get("pi").trim().toLowerCase();
    if (v === "none" || v === "0") out.levels = [];
    else {
      const ls = parseLevels(v.split(",").map((s) => +s.trim() / 100));
      if (ls.length) out.levels = ls;
    }
  }
  if (q.has("rulers")) out.rulers = q.get("rulers") === "1";
  const focus = q.get("focus");
  if (focus && manifest.modelById.has(focus)) out.focus = focus;
  if (q.has("lay")) {
    const rawLay = q.get("lay").trim().toLowerCase();
    out.layers = (rawLay === "none" || rawLay === "0" || rawLay === "") ? [] : parseLayers(q.get("lay"));
  } else if (q.has("indicators")) { // an old viz link's signals, where they have a layer
    const OLD = { nssp: "nssp", ilinet: "ili", flusurvnet: "flusurv", unrevised: "asof", peak_forecasts: "peaks", prior_season: "seasons" };
    const ids = q.get("indicators").split(",").map((k) => OLD[k.trim()] ?? (k.trim().startsWith("season_") ? "seasons" : ""));
    if (ids.some(Boolean)) out.layers = parseLayers(ids);
  }
  if (q.has("traj")) out.trajectories = q.get("traj") === "1";
  const effectiveTarget = out.target ?? defaults(manifest).target;
  const dimSpecs = targetDimSpecs(manifest.targetById.get(effectiveTarget));
  if (dimSpecs.length) {
    const parsedDims = {};
    for (const spec of dimSpecs) {
      const pk = `dim_${spec.name}`;
      if (!q.has(pk)) continue;
      const val = q.get(pk);
      if (spec.values.includes(val)) parsedDims[spec.name] = val;
    }
    if (Object.keys(parsedDims).length) out.dims = { ...defaultDims(manifest, effectiveTarget), ...parsedDims };
  }
  const scope = parseScope(q, manifest, effectiveTarget);
  if (scope) out.scope = scope;
  const scores = parseScores(q, manifest);
  if (scores) out.scores = scores;
  const views = parseViews(q, manifest);
  if (views) out.views = views;
  return out;
}

/* the view sections' settings, read loosely (each section normalizes its own) */
function parseViews(q, manifest) {
  const v = {}, parts = (k) => (q.get(k) || "").split(",").map((s) => s.trim());
  if (q.get("hm")) {
    const [rows, cols, metric, sort, scale, hz, ...m] = parts("hm"), model = m.join(",");
    v.heatmap = { rows, cols, metric, sort, scale, horizon: +hz, model: model === "truth" || manifest.modelById.has(model) ? model : "truth" };
  }
  if (q.get("mp")) { const [layer, hz] = parts("mp"); v.map = { layer, horizon: +hz }; }
  if (q.get("pk")) {
    const [rawSort = "", scope = "", layer = ""] = parts("pk");
    const rev = rawSort.startsWith("-");
    const sort = rawSort.replace(/^-/, "") || "when";
    v.peaks = { sort, rev, scope, layer };
  }
  return Object.keys(v).length ? v : null;
}

function writeViews(p, v) {
  if (!v) return;
  const hm = v.heatmap, mp = v.map, pk = v.peaks;
  if (hm) p.push(["hm", [hm.rows, hm.cols, hm.metric, hm.sort, hm.scale, hm.horizon, hm.model].join(",")]);
  if (mp) p.push(["mp", [mp.layer, mp.horizon].join(",")]);
  if (pk) p.push(["pk", [`${pk.rev ? "-" : ""}${pk.sort || pk.table || "when"}`, pk.scope || "location", pk.layer || "week"].join(",")]);
}

const list = (q, k) => (q.get(k) || "").split(",").map((s) => s.trim()).filter(Boolean);
export const isHorizonKey = (k) => /^h-?\d+$/.test(String(k || ""));
export { hasUsLocation };

const VALID_SCORE_COLS = new Set(["wins", "winsLoc", "per100k", "sharp", "bias", "cov80", "horizons"]);
const QUANT_SORTS = new Set(["rel", "wis", "mae", "cov50", "cov80", "cov95", "per100k", "sharp", "bias", "wins", "winsLoc", "n", "name"]);
const CAT_SORTS = new Set(["rel", "rps", "logScore", "brier", "hitMode", "n", "name"]);
/** @returns {boolean} `c` is a leaderboard optional column (a fixed one or an `h<n>` horizon) */
export const isValidScoreCol = (c) => VALID_SCORE_COLS.has(c) || isHorizonKey(c);

/* every horizon the target declares (negative ones included) and every one its forecasts have */
function horizonsOfTarget(manifest, targetId) {
  const hMeta = manifest?.targetById?.get?.(targetId)?.horizons;
  const declared = hMeta ? [...(hMeta.required || []), ...(hMeta.optional || [])].map(Number).filter(Number.isInteger) : [];
  return new Set([...declared, ...targetHorizons(manifest, targetId)]);
}

/**
 * The leaderboard view (`state.scores`) made valid for a target: unknown columns are dropped, and a sort
 * the target can't use (another kind of target's metric, or a horizon it doesn't have) goes back to "rel".
 * @param {object | undefined} scores
 * @param {object} manifest an indexed manifest
 * @param {string} targetId
 * @returns {object | undefined}
 */
export function sanitizeScoresForTarget(scores, manifest, targetId) {
  if (!scores) return undefined;
  const cols = Array.isArray(scores.cols) ? scores.cols.filter((c) => isValidScoreCol(c)) : [];
  const tMeta = manifest?.targetById?.get?.(targetId);
  const allowedSorts = isCategoricalTarget(tMeta) ? CAT_SORTS : QUANT_SORTS;
  const sort = typeof scores.sort === "string" ? scores.sort : "";
  const keepSort = allowedSorts.has(sort)
    || (isHorizonKey(sort) && horizonsOfTarget(manifest, targetId).has(Number(sort.slice(1))));
  return {
    ...scores,
    sort: keepSort ? sort : "rel",
    rev: keepSort ? !!scores.rev : false,
    cols,
    open: Array.isArray(scores.open) ? scores.open : [],
  };
}
/* the evaluation scope (sections/scope.js), only what differs from its defaults */
function parseScope(q, manifest, targetId) {
  const sc = {};
  const ss = list(q, "ss").filter((s) => manifest.seasonById?.has(s));
  if (ss.length) sc.seasons = ss;
  const wk = /^(\d{1,2})[-:](\d{1,2})$/.exec(q.get("wk") || "");
  if (wk) { const a = Math.max(1, Math.min(53, +wk[1])), b = Math.max(1, Math.min(53, +wk[2])); sc.weeks = [Math.min(a, b), Math.max(a, b)]; }
  if (["pre", "peak", "post"].includes(q.get("ph"))) sc.phase = q.get("ph");
  if (q.get("rd") === "chart") sc.round = "chart";
  const defH = targetHorizons(manifest, targetId);
  const hz = [...new Set(list(q, "hz").map(Number))].filter((h) => Number.isInteger(h) && h >= -4 && h <= 53).sort((a, b) => a - b);
  if (hz.length && !sameList(hz, defH)) sc.horizons = hz;
  const pl = q.get("pl");
  if (pl === "current" || (pl === "US" && hasUsLocation(manifest))) sc.place = pl;
  if (q.get("fair") === "1") sc.fair = true;
  if (q.get("bl") && manifest.modelById.has(q.get("bl"))) sc.baseline = q.get("bl");
  if (q.get("rk") === "sel") sc.rank = "selected";
  if (q.get("sc") === "log") sc.scale = "log";
  return Object.keys(sc).length ? sc : null;
}

/* the leaderboard's view: sort, optional columns, expanded rows */
function parseScores(q, manifest) {
  const o = {};
  const sort = q.get("sort") || "";
  const bareSort = sort.replace(/^-/, "");
  if (QUANT_SORTS.has(bareSort) || CAT_SORTS.has(bareSort) || isHorizonKey(bareSort)) {
    o.sort = bareSort;
    o.rev = sort.startsWith("-");
  }
  const cols = list(q, "cols").filter((c) => isValidScoreCol(c));
  if (cols.length) o.cols = cols;
  const open = list(q, "open").filter((id) => manifest.modelById.has(id));
  if (open.length) o.open = open;
  return Object.keys(o).length ? o : null;
}

function writeScope(p, sc, manifest, targetId) {
  if (!sc) return;
  if (Array.isArray(sc.seasons) && sc.seasons.length) p.push(["ss", sc.seasons.join(",")]);
  if (Array.isArray(sc.weeks) && sc.weeks.length === 2) p.push(["wk", `${sc.weeks[0]}-${sc.weeks[1]}`]);
  if (sc.phase) p.push(["ph", sc.phase]);
  if (sc.round === "chart") p.push(["rd", "chart"]);
  const defH = targetHorizons(manifest, targetId);
  if (Array.isArray(sc.horizons) && sc.horizons.length && !sameList(sc.horizons, defH)) p.push(["hz", sc.horizons.join(",")]);
  if (sc.place === "current" || (sc.place === "US" && hasUsLocation(manifest))) p.push(["pl", sc.place]);
  if (sc.fair) p.push(["fair", "1"]);
  const base = manifest.baselineFor?.(targetId) ?? manifest.baseline;
  if (sc.baseline && sc.baseline !== base) p.push(["bl", sc.baseline]); // the target's own is the default
  if (sc.rank === "selected") p.push(["rk", "sel"]);
  if (sc.scale === "log") p.push(["sc", "log"]);
}

function writeScores(p, o) {
  if (!o) return;
  if (o.sort && (o.sort !== "rel" || o.rev)) p.push(["sort", `${o.rev ? "-" : ""}${o.sort}`]);
  if (o.cols?.length) p.push(["cols", o.cols.join(",")]);
  if (o.open?.length) p.push(["open", o.open.join(",")]);
}

const sameList = (a, b) => a.length === b.length && a.every((x, i) => x === b[i]);

/**
 * The query string for a state. Pure. Defaults are left out; parameters in `search` that this module
 * doesn't own are kept, after its own, in their original order.
 * @param {{ target: string, location: string, date: string, sel: object, levels: number[], rulers: boolean, focus: string | null }} state
 * @param {import("../lib/api.js").Manifest} manifest
 * @param {string | URLSearchParams} [search=""] the current query, for the parameters to keep
 * @returns {string} "" or "?a=b&…" (commas left readable)
 */
export function writeUrl(state, manifest, search = "") {
  const d = defaults(manifest, state.sel), p = [];
  const hubCount = manifest.workspace_hubs?.length || 0;
  if (state.hub && (hubCount > 1 || (manifest.hub_id && state.hub !== manifest.hub_id))) p.push(["hub", state.hub]);
  if (state.target && state.target !== d.target) p.push(["target", state.target]);
  if (state.location && state.location !== d.location) p.push(["loc", state.location]);
  if (state.date && state.date !== d.date) p.push(["date", state.date]);
  const sel = state.sel;
  if (sel) {
    const bySlot = chartedBySlot(sel);
    if (!sameList(sel.selected, d.sel.selected) || !sameList(bySlot, chartedBySlot(d.sel))) {
      const { param, decoded } = encodeModels(sel.selected, manifest);
      p.push(["models", param]);
      // the charted five only when they aren't what the decoded model list alone would give
      if (!sameList(bySlot, chartedBySlot(create({ selected: decoded })))) p.push(["chart", bySlot.map((id) => id ?? "").join(",")]);
    }
    if (sel.showAll) p.push(["all", "1"]);
    if (sel.baseline) p.push(["base", "1"]);
  }
  if (state.levels && !sameList(state.levels, DEFAULT_LEVELS)) p.push(["pi", state.levels.length ? state.levels.map((l) => Math.round(l * 100)).join(",") : "none"]);
  if (state.rulers) p.push(["rulers", "1"]);
  if (state.focus) p.push(["focus", state.focus]);
  const layers = state.layers ?? d.layers;
  if (layers && !sameList(layers, DEFAULT_LAYERS)) p.push(["lay", layers.length ? layers.join(",") : "none"]);
  if (state.trajectories) p.push(["traj", "1"]);
  const effectiveTarget = state.target || d.target;
  const dimSpecs = targetDimSpecs(manifest.targetById.get(effectiveTarget));
  if (dimSpecs.length) {
    const defDims = defaultDims(manifest, effectiveTarget);
    for (const spec of dimSpecs) {
      const val = state.dims?.[spec.name];
      if (val != null && spec.values.includes(String(val)) && String(val) !== String(defDims[spec.name] ?? "")) {
        p.push([`dim_${spec.name}`, String(val)]);
      }
    }
  }
  writeScope(p, state.scope, manifest, effectiveTarget);
  writeScores(p, state.scores);
  writeViews(p, state.views);
  const allDimKeys = new Set();
  for (const t of manifest.targets || []) for (const s of targetDimSpecs(t)) allDimKeys.add(`dim_${s.name}`);
  const q = search instanceof URLSearchParams ? search : new URLSearchParams(search);
  for (const [k, v] of q) if (!KEYS.includes(k) && !allDimKeys.has(k)) p.push([k, v]);
  return serializePairs(p);
}

const encParam = (s) => encodeURIComponent(s).replace(/%2C/gi, ",");
const serializePairs = (p) => (p.length ? `?${p.map(([k, v]) => `${encParam(k)}=${encParam(v)}`).join("&")}` : "");

function toBase64Url(bytes) {
  let bin = "";
  for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function fromBase64Url(str) {
  const pad = str.length % 4 === 0 ? "" : "=".repeat(4 - (str.length % 4));
  const bin = atob(str.replace(/-/g, "+").replace(/_/g, "/") + pad);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

async function runStream(stream, bytes) {
  const w = stream.writable.getWriter();
  const r = stream.readable.getReader();
  const chunks = [];
  let len = 0;
  const readAll = (async () => {
    while (true) {
      const { done, value } = await r.read();
      if (done) break;
      chunks.push(value);
      len += value.byteLength;
    }
  })();
  await w.write(bytes);
  await w.close();
  await readAll;
  const out = new Uint8Array(len);
  let off = 0;
  for (const c of chunks) { out.set(c, off); off += c.byteLength; }
  return out;
}

async function deflateRaw(text) {
  if (typeof CompressionStream !== "function") return null;
  try { return await runStream(new CompressionStream("deflate-raw"), new TextEncoder().encode(text)); }
  catch { return null; }
}

async function inflateRaw(bytes) {
  if (typeof DecompressionStream !== "function") return null;
  try { return new TextDecoder().decode(await runStream(new DecompressionStream("deflate-raw"), bytes)); }
  catch { return null; }
}

/**
 * Compresses owned Viz query parameters (excluding `hub`, which stays plaintext for synchronous
 * boot) into `z=<deflate-raw base64url>` whenever `search` exceeds `minLength` and shrinks.
 * @param {string} search
 * @param {import("../lib/api.js").Manifest | null} [manifest]
 * @param {{ minLength?: number }} [opts]
 * @returns {Promise<string>}
 */
export async function compressSearch(search, manifest = null, { minLength = COMPRESS_MIN_LEN } = {}) {
  if (!search || search.length <= minLength) return search || "";
  const allDimKeys = new Set();
  for (const t of manifest?.targets || []) for (const s of targetDimSpecs(t)) allDimKeys.add(`dim_${s.name}`);
  const isOwned = (k) => (k !== "hub" && k !== "z" && KEYS.includes(k)) || allDimKeys.has(k) || (!manifest && k.startsWith("dim_"));
  const q = new URLSearchParams(search);
  const hubs = [], inner = [], extra = [];
  for (const [k, v] of q) {
    if (k === "hub") hubs.push([k, v]);
    else if (isOwned(k)) inner.push([k, v]);
    else if (k !== "z") extra.push([k, v]);
  }
  if (!inner.length) return search;
  const deflated = await deflateRaw(serializePairs(inner).slice(1));
  if (!deflated) return search;
  const zVal = toBase64Url(deflated);
  const out = serializePairs([...hubs, ["z", zVal], ...extra]);
  return out.length < search.length - 8 ? out : search;
}

/**
 * Expands any `z=` parameter back into its query string, letting plaintext outer parameters win.
 * Falls back cleanly without throwing when `z=` is corrupt or unsupported.
 * @param {string} search
 * @returns {Promise<string>}
 */
export async function expandSearch(search) {
  if (!search) return "";
  const q = search instanceof URLSearchParams ? search : new URLSearchParams(search);
  if (!q.has("z")) return typeof search === "string" ? search : serializePairs([...q]);
  const outer = new URLSearchParams();
  for (const [k, v] of q) if (k !== "z") outer.set(k, v);
  try {
    const raw = fromBase64Url(q.get("z").trim());
    const inflated = await inflateRaw(raw);
    if (!inflated) return serializePairs([...outer]);
    const merged = new URLSearchParams(inflated);
    for (const [k, v] of outer) merged.set(k, v);
    return serializePairs([...merged]);
  } catch {
    return serializePairs([...outer]);
  }
}

/**
 * The page's URL, read once at startup.
 * @param {import("../lib/api.js").Manifest} manifest
 * @returns {object} see parseUrl
 */
export function readUrl(manifest) {
  return parseUrl(location.search, manifest);
}

const WATCHED = ["hub", "target", "location", "date", "sel", "levels", "rulers", "focus", "layers", "trajectories", "dims", "scope", "scores", "views"];

/**
 * Keeps the URL in step with the store: written with history.replaceState (no history entries),
 * debounced ~150 ms, compressed into `?z=` above 200 chars, and flushed synchronously when hidden.
 * @param {ReturnType<import("../lib/store.js").createStore>} store
 * @param {import("../lib/api.js").Manifest} manifest
 * @returns {() => void} stops (after a final write)
 */
export function syncUrl(store, manifest) {
  let timer = 0, seq = 0, dirty = false;
  const apply = (next) => {
    if (next !== location.search) history.replaceState(history.state, "", `${location.pathname}${next}${location.hash}`);
  };
  const write = ({ sync = false } = {}) => {
    clearTimeout(timer); timer = 0; dirty = false;
    const my = ++seq;
    const plain = writeUrl(store.get(), manifest, location.search);
    if (sync || plain.length <= COMPRESS_MIN_LEN) { apply(plain); return; }
    compressSearch(plain, manifest).then((next) => {
      if (my === seq && !dirty) apply(next);
    });
  };
  const offStore = store.select(WATCHED, () => { dirty = true; clearTimeout(timer); timer = setTimeout(() => write(), 150); });
  const onHide = () => { if (dirty || timer) write({ sync: true }); };
  addEventListener("pagehide", onHide);
  write();
  return ({ flush = true } = {}) => {
    const pending = dirty || !!timer;
    clearTimeout(timer);
    timer = 0;
    offStore();
    removeEventListener("pagehide", onHide);
    if (flush && pending) write({ sync: true });
  };
}
