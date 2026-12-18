/* The evaluation scope: what the scores, heatmap, map and peaks are computed over. Stored as
 * `state.scope` (partial; anything missing takes its default). By default the scope follows the
 * chart: its season, every week, every horizon, every state.
 *
 * Read it only through scopeOf(); write it with setScope(). Pure apart from setScope (node tests run it). */

export const DEFAULT_SCOPE = Object.freeze({
  seasons: null,   // null: follow the chart's season. Else an array of season ids
  weeks: null,     // null: every week. Else [a, b], season weeks 1..53 (week 1 = MMWR week 31), applied to each season
  phase: null,     // null (full) | "pre" | "peak" | "post"
  round: null,     // null: every forecast round in scope | "chart": only the round the fan chart shows
  horizons: null,  // null: all. Else an array of horizons (as the target's forecasts have them)
  place: "all",    // "all" (every state, pooled) | "US" | "current" (the chart's location)
  fair: false,     // score only the forecasts every selected model shares
  baseline: null,  // null: the hub's baseline. Else a model id
  rank: "all",     // "all": relative WIS among every model with forecasts in scope | "selected"
  scale: "natural",// "natural" | "log"
});

export const PHASES = Object.freeze(["pre", "peak", "post"]);
export const HORIZONS = Object.freeze([0, 1, 2, 3]);
const DAY = 864e5, WEEK = 7 * DAY;

/** Whether the manifest includes the US national aggregate location (returns true for minimal test mocks lacking location metadata). */
export function hasUsLocation(manifest) {
  if (!manifest) return true;
  const hasMap = manifest.locationById && typeof manifest.locationById.has === "function";
  const hasArr = Array.isArray(manifest.locations);
  if (!hasMap && !hasArr) return true;
  if (hasMap && manifest.locationById.has("US")) return true;
  return hasArr ? manifest.locations.some((loc) => (loc?.id ?? loc) === "US") : false;
}

const tMetaOf = (manifest, targetId) => {
  const id = targetId || manifest?.default_target || manifest?.targets?.[0]?.id;
  return manifest?.targetById?.get?.(id) || manifest?.targets?.find?.((t) => t.id === id) || null;
};
const ints = (xs) => [...new Set((xs || []).map(Number).filter((n) => Number.isInteger(n) && n >= -4))].sort((a, b) => a - b);

/**
 * The horizons `targetId`'s forecasts contain: the manifest's `data_horizons` (read from the models'
 * own tables), else the hub's declared task horizons, else `[0, 1, 2, 3]`. Non-negative ones only when
 * there are any.
 * @param {object} manifest
 * @param {string} [targetId]
 * @returns {number[]}
 */
export function targetHorizons(manifest, targetId) {
  const t = tMetaOf(manifest, targetId);
  const data = ints(t?.data_horizons);
  const hMeta = t?.horizons;
  const all = data.length ? data : ints([...(hMeta?.required || []), ...(hMeta?.optional || [])]);
  if (!all.length) return HORIZONS;
  const nonNeg = all.filter((n) => n >= 0);
  return nonNeg.length ? nonNeg : all;
}

function hasManifestHorizons(manifest, targetId) {
  const t = tMetaOf(manifest, targetId);
  if (!t) return false;
  return ints(t.data_horizons).length > 0 || ints([...(t.horizons?.required || []), ...(t.horizons?.optional || [])]).length > 0;
}

/** A model whose newest season reaches this many weeks ahead forecasts the whole season. */
export const SEASON_LONG_MIN = 8;

/**
 * The horizons a model has forecast for a target (the manifest's per-model `horizons`; `latest`: its
 * newest season's only). Empty when unknown.
 * @param {object} manifest
 * @param {string} id
 * @param {string} targetId
 * @param {{ latest?: boolean }} [o]
 * @returns {number[]}
 */
export function modelHorizons(manifest, id, targetId, { latest = false } = {}) {
  const m = manifest?.modelById?.get?.(id) || manifest?.models?.find?.((x) => x.id === id);
  return ints((latest ? m?.horizons_latest : m?.horizons)?.[targetId]);
}

/** Whether a model forecasts the whole season (weekly targets only), from its newest season's horizons. */
export function isSeasonLong(manifest, id, targetId) {
  if (tMetaOf(manifest, targetId)?.time_unit === "month") return false;
  const hs = modelHorizons(manifest, id, targetId, { latest: true });
  return hs.length > 0 && hs[hs.length - 1] >= SEASON_LONG_MIN;
}

/**
 * Short- and long-term horizon bands for a target whose hub mixes season-long and short-range models
 * (MetroCast): short is what the short-range models forecast (0–4 wk), long everything past it. Null
 * when the models don't mix, or either band would be empty in `avail`.
 * @param {object} manifest
 * @param {string} targetId
 * @param {number[]} avail the horizons on offer
 * @returns {{ shortMax: number, short: number[], long: number[] } | null}
 */
export function horizonBands(manifest, targetId, avail) {
  let shortMax = -Infinity, anyLong = false;
  for (const m of manifest?.models || []) {
    const hs = modelHorizons(manifest, m.id, targetId, { latest: true });
    if (!hs.length) continue;
    if (isSeasonLong(manifest, m.id, targetId)) anyLong = true;
    else shortMax = Math.max(shortMax, hs[hs.length - 1]);
  }
  if (!anyLong || !Number.isFinite(shortMax)) return null;
  const short = (avail || []).filter((h) => h <= shortMax), long = (avail || []).filter((h) => h > shortMax);
  return short.length && long.length ? { shortMax, short, long } : null;
}

/**
 * The Saturday ending a season week. Season week 1 is MMWR week 31 of the season's first year (the
 * backend's rule, core/data_loader.py), so week 1 of 2025–26 ends Aug 2, 2025.
 * @param {number} startYear the season's first year (2025 for "2025-2026")
 * @param {number} w season week, 1..53
 * @returns {number} UTC ms
 */
export function seasonWeekEnd(startYear, w) {
  const jan4 = Date.UTC(startYear, 0, 4);
  const sunday = jan4 - new Date(jan4).getUTCDay() * DAY;
  return sunday + 30 * WEEK + 6 * DAY + (w - 1) * WEEK;
}

/** The season week (1..53, clamped) a date falls in, for a season starting in `startYear`. */
export function seasonWeekOf(startYear, ms) {
  return Math.min(53, Math.max(1, Math.round((ms - seasonWeekEnd(startYear, 1)) / WEEK) + 1));
}

/** "2025-2026" → 2025 (NaN when the id has no leading year). */
export const startYearOf = (seasonId) => parseInt(String(seasonId), 10);

const iso = (ms) => new Date(ms).toISOString().slice(0, 10);

/**
 * The scope in force, every field resolved.
 * @param {{ scope?: object, date?: string, location?: string }} state
 * @param {{ seasonOf(iso: string): string | null, baseline?: string, seasons?: { id: string }[] }} manifest
 * @returns {{ seasons: string[], following: boolean, weeks: [number, number] | null, from: string | null,
 *   to: string | null, phase: string | null, round: string | null, horizons: number[] | null, place: string, location: string,
 *   fair: boolean, baseline: string, rank: string, scale: string }}
 *   seasons newest first; round: the one forecast round scored (the chart's date, "Selected date"), else
 *   null; horizons null when all; `location` is what /api/metrics takes
 *   ("states", "US" or a location id); from / to are the window's dates in the newest scoped season
 *   (null for an open end).
 */
export function scopeOf(state, manifest, availableHorizons = null) {
  const sc = { ...DEFAULT_SCOPE, ...(state.scope || {}) };
  const known = new Set((manifest.seasons || []).map((s) => s.id));
  const pinned = Array.isArray(sc.seasons) ? sc.seasons.filter((s) => !known.size || known.has(s)) : [];
  const chartSeason = manifest.seasonOf(state.date);
  // "Selected date": the chart's round alone, so its season alone
  const round = sc.round === "chart" && state.date && chartSeason ? state.date : null;
  const following = !pinned.length || !!round;
  const seasons = (round ? [chartSeason] : following ? (chartSeason ? [chartSeason] : []) : [...new Set(pinned)]).sort().reverse();
  const weeks = Array.isArray(sc.weeks) && sc.weeks.length === 2 && !(sc.weeks[0] <= 1 && sc.weeks[1] >= 53)
    ? [Math.max(1, Math.min(sc.weeks[0], sc.weeks[1])), Math.min(53, Math.max(sc.weeks[0], sc.weeks[1]))] : null;
  const y = startYearOf(seasons[0]);
  const target = state.target || manifest.default_target || manifest.targets?.[0]?.id || "";
  const hasExplicitH = (Array.isArray(availableHorizons) && availableHorizons.length > 0)
    || hasManifestHorizons(manifest, target);
  const availH = Array.isArray(availableHorizons) && availableHorizons.length
    ? availableHorizons
    : targetHorizons(manifest, target);
  const availSet = new Set(availH);
  const hsRaw = Array.isArray(sc.horizons)
    ? [...new Set(sc.horizons.map(Number))].filter((h) => Number.isInteger(h) && h >= -4).sort((a, b) => a - b)
    : [];
  const hs = hasExplicitH ? hsRaw.filter((h) => availSet.has(h)) : hsRaw;
  const sameAsAvail = hs.length === availH.length && hs.every((h, i) => h === availH[i]);
  const place = sc.place === "current" ? "current" : (sc.place === "US" && hasUsLocation(manifest)) ? "US" : "all";
  const defaultLoc = manifest.geo?.default_location ?? manifest.default_location ?? (hasUsLocation(manifest) ? "US" : manifest.locations?.[0]?.id ?? "");
  const location = place === "US" ? "US" : place === "current" ? state.location || defaultLoc : "states";
  const defaultBaseline = typeof manifest.baselineFor === "function"
    ? manifest.baselineFor(target, seasons.length === 1 ? seasons[0] : null)
    : manifest.baseline;
  return {
    seasons, following, weeks,
    from: weeks && Number.isFinite(y) ? iso(seasonWeekEnd(y, weeks[0])) : null,
    to: weeks && Number.isFinite(y) ? iso(seasonWeekEnd(y, weeks[1])) : null,
    phase: PHASES.includes(sc.phase) ? sc.phase : null,
    round,
    horizons: hs.length && (hasExplicitH ? hs.length < availH.length : !sameAsAvail) ? hs : null,
    place, location,
    fair: !!sc.fair,
    baseline: sc.baseline || defaultBaseline || "",
    rank: sc.rank === "selected" ? "selected" : "all",
    scale: sc.scale === "log" ? "log" : "natural",
  };
}

/** Merge a change into the stored scope. */
export function setScope(store, patch) {
  store.set({ scope: { ...(store.get().scope || {}), ...patch } });
}
