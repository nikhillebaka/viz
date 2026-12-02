import { test } from "node:test";
import assert from "node:assert/strict";
import { indexManifest } from "../../lib/api.js";
import { parseUrl, writeUrl, defaults, defaultDate, nearestRound, compressSearch, expandSearch, COMPRESS_MIN_LEN } from "../../features/url.js";
import { create, fromLists, chart, unchart, chartedBySlot } from "../../features/selection.js";

const manifest = indexManifest({
  default_target: "wk inc flu hosp", baseline: "FluSight-baseline",
  recommended: ["FluSight-baseline", "UMass-flusion", "UMass-gbqr", "CMU-ar", "UMass-ar2"],
  targets: [{ id: "wk inc flu hosp", short: "Flu admissions" }, { id: "wk inc flu prop ed visits", short: "ED visits", scale: "proportion" }],
  locations: [{ id: "US", abbr: "US", name: "United States" }, { id: "25", abbr: "MA", name: "Massachusetts" }, { id: "56", abbr: "WY", name: "Wyoming" }],
  seasons: [
    { id: "2024-2025", rounds: ["2024-11-23", "2024-11-30", "2024-12-07"], start: "2024-07-28", end: "2025-07-26" },
    { id: "2025-2026", rounds: ["2025-10-18", "2025-11-22", "2025-11-29", "2025-12-27"], start: "2025-07-27", end: "2026-08-01" },
  ],
  models: ["FluSight-baseline", "UMass-flusion", "UMass-gbqr", "CMU-ar", "UMass-ar2", "X-a", "X-b", "X-c", "X-d"].map((id) => ({ id, abbr: id })),
});
const D = defaults(manifest);
const base = { ...D, outcome: true };
const state = (patch) => ({ ...base, ...patch });
const roundTrip = (s) => ({ ...base, ...parseUrl(writeUrl(s, manifest), manifest) });

test("defaults: manifest target, US, latest round, first three recommended without the baseline, As reported on", () => {
  assert.equal(D.target, "wk inc flu hosp");
  assert.equal(D.location, "US");
  assert.equal(D.date, "2025-12-27");
  assert.deepEqual(D.sel.selected, ["UMass-flusion", "UMass-gbqr", "CMU-ar"]);
  assert.equal(D.sel.baseline, false);
  assert.deepEqual(D.levels, [0.95]);
  assert.deepEqual(D.layers, ["asof"]);
});

test("default date: the latest round a selected model forecast, else any model's, else the latest", () => {
  const m = indexManifest({
    ...manifest, models: [{ id: "A", last: "2024-12-01" }, { id: "B", last: "2025-11-29" }, { id: "C" }],
  });
  assert.equal(defaultDate(m, create({ selected: ["A"] })), "2024-11-30", "snapped to a round at or before it");
  assert.equal(defaultDate(m, create({ selected: ["A", "B"] })), "2025-11-29");
  assert.equal(defaultDate(m, create({ selected: [] })), "2025-11-29", "nothing selected: any model's last");
  assert.equal(defaultDate(m, create({ selected: ["C"] })), "2025-11-29", "selected models never forecast");
  assert.equal(defaultDate(manifest, create({ selected: ["X-a"] })), "2025-12-27", "no `last` anywhere: the latest round");
  // the URL leaves out the date that the selection would open on anyway
  const sel = create({ selected: ["A"] });
  assert.equal(writeUrl({ ...defaults(m), sel, date: "2024-11-30" }, m), "?models=A");
});

test("a default view has a clean URL", () => {
  assert.equal(writeUrl(base, manifest), "");
  assert.deepEqual(parseUrl("", manifest), {});
});

test("round trips every key", () => {
  let sel = create({ selected: ["X-a", "X-b", "X-c", "X-d", "UMass-ar2", "CMU-ar"], showAll: true, baseline: true });
  sel = chart(sel, "CMU-ar");          // the queue: X-a comes off, CMU-ar takes slot 0
  sel = unchart(sel, "X-c");            // a free slot in the middle
  const s = state({ target: "wk inc flu prop ed visits", location: "56", date: "2025-11-22", sel, levels: [0.8, 0.5], rulers: true, focus: "CMU-ar", layers: [] });
  const q = writeUrl(s, manifest);
  assert.match(q, /^\?target=wk%20inc%20flu%20prop%20ed%20visits&loc=56&date=2025-11-22&models=X-a,X-b,X-c,X-d,UMass-ar2,CMU-ar&chart=CMU-ar,X-b,,X-d,UMass-ar2&all=1&base=1&pi=80,50&rulers=1&focus=CMU-ar&lay=none$/);
  const back = roundTrip(s);
  assert.equal(back.target, s.target);
  assert.equal(back.location, "56");
  assert.equal(back.date, "2025-11-22");
  assert.deepEqual(back.sel.selected, sel.selected);
  assert.deepEqual(chartedBySlot(back.sel), chartedBySlot(sel));
  assert.equal(back.sel.showAll, true);
  assert.equal(back.sel.baseline, true);
  assert.deepEqual(back.levels, [0.8, 0.5]);
  assert.equal(back.rulers, true);
  assert.equal(back.focus, "CMU-ar");
  assert.deepEqual(back.layers, []);
  assert.equal(writeUrl(back, manifest), q, "writes the same URL again");
});

test("the charted list is written only when the model list alone wouldn't give it", () => {
  const sel = create({ selected: ["X-a", "X-b"] });
  assert.equal(writeUrl(state({ sel }), manifest), "?models=X-a,X-b");
  const off = unchart(sel, "X-a");
  assert.equal(writeUrl(state({ sel: off }), manifest), "?models=X-a,X-b&chart=,X-b");
  const none = fromLists({ selected: ["X-a"], charted: [] });
  assert.equal(writeUrl(state({ sel: none }), manifest), "?models=X-a&chart=");
  assert.deepEqual(roundTrip(state({ sel: none })).sel.charted, []);
});

test("an explicitly empty selection is models=none", () => {
  const empty = create({ selected: [] });
  assert.equal(writeUrl(state({ sel: empty }), manifest), "?models=none");
  assert.deepEqual(parseUrl("?models=none", manifest).sel.selected, []);
});

test("show all and the baseline switch without a model list apply to the starting selection", () => {
  assert.equal(writeUrl(state({ sel: create({ selected: D.sel.selected, showAll: true }) }), manifest), "?all=1");
  assert.equal(writeUrl(state({ sel: create({ selected: D.sel.selected, baseline: true }) }), manifest), "?base=1");
  assert.deepEqual(parseUrl("?all=1&base=1", manifest).selFlags, { showAll: true, baseline: true });
  assert.deepEqual(parseUrl("?all=1&base=0", manifest).selFlags, { showAll: true, baseline: false });
  assert.equal(parseUrl("?all=1", manifest).sel, undefined);
});

test("layers URL round-trips default (asof), none, and custom combinations", () => {
  assert.equal(writeUrl(state({ layers: ["asof"] }), manifest), "");
  assert.equal(writeUrl(state({ layers: [] }), manifest), "?lay=none");
  assert.deepEqual(parseUrl("?lay=none", manifest).layers, []);
  assert.equal(writeUrl(state({ layers: ["asof", "seasons"] }), manifest), "?lay=asof,seasons");
  assert.deepEqual(parseUrl("?lay=asof,seasons", manifest).layers, ["asof", "seasons"]);
  assert.equal(writeUrl(state({ layers: ["seasons"] }), manifest), "?lay=seasons");
  assert.deepEqual(parseUrl("?lay=seasons", manifest).layers, ["seasons"]);
});

test("invalid values are dropped", () => {
  const p = parseUrl("?target=nope&loc=99&date=garbage&models=X-a,ghost,FluSight-baseline&chart=ghost,X-a&pi=33&focus=ghost", manifest);
  assert.equal(p.target, undefined);
  assert.equal(p.location, undefined);
  assert.equal(p.date, undefined);
  assert.deepEqual(p.sel.selected, ["X-a"], "unknown ids and the baseline are not selectable");
  assert.deepEqual(chartedBySlot(p.sel), [null, "X-a"]);
  assert.equal(p.levels, undefined);
  assert.equal(p.focus, undefined);
});

test("a date that isn't a round snaps to the nearest round", () => {
  assert.equal(parseUrl("?date=2025-12-20", manifest).date, "2025-12-27");
  assert.equal(parseUrl("?date=2025-11-08", manifest).date, "2025-11-22", "ties go to the later round");
  assert.equal(parseUrl("?date=2019-01-01", manifest).date, "2024-11-23");
  assert.equal(nearestRound("2030-01-01", manifest), "2025-12-27");
  assert.equal(nearestRound("x", manifest), null);
});

test("old viz links", () => {
  assert.equal(parseUrl("?loc=25", manifest).location, "25");
  assert.deepEqual(parseUrl("?pi=95,80", manifest).levels, [0.95, 0.8]);
  assert.deepEqual(parseUrl("?pi=50,95,33", manifest).levels, [0.95, 0.5], "sorted widest first; unknown levels dropped");
  assert.deepEqual(parseUrl("?pi=none", manifest).levels, []);
  assert.deepEqual(parseUrl("?pi=0", manifest).levels, []);
  assert.deepEqual(parseUrl("?models=none", manifest).sel.selected, []);
  assert.equal(parseUrl("?rulers=1", manifest).rulers, true);
  assert.equal(parseUrl("?rulers=yes", manifest).rulers, false);
  assert.equal(parseUrl("?target=wk+inc+flu+prop+ed+visits", manifest).target, "wk inc flu prop ed visits", "spaces as +");
  assert.equal(writeUrl(state({ levels: [] }), manifest), "?pi=none");
  assert.equal(writeUrl(state({ levels: [0.95] }), manifest), "", "the default stays out of the URL");
  assert.equal(writeUrl(state({ levels: [0.95, 0.8, 0.5] }), manifest), "?pi=95,80,50");
});

test("unknown parameters are preserved, after this module's own", () => {
  const q = writeUrl(state({ location: "25" }), manifest, "?view=heatmap&loc=US&hm_rows=model");
  assert.equal(q, "?loc=25&view=heatmap&hm_rows=model");
  assert.equal(writeUrl(base, manifest, "?view=peak"), "?view=peak");
});

test("the view sections' settings round-trip through hm, mp and pk", () => {
  const views = {
    heatmap: { rows: "model", cols: "date", metric: "wis", sort: "score", scale: "row", horizon: 2, model: "truth" },
    map: { layer: "error", horizon: 3 },
    peaks: { sort: "high", rev: true, scope: "states", layer: "size" },
  };
  const d = defaults(manifest);
  const qs = writeUrl({ ...d, views }, manifest);
  assert.match(qs, /hm=model,date,wis,score,row,2,truth/);
  assert.match(qs, /pk=-high,states,size/);
  assert.deepEqual(parseUrl(qs, manifest).views, views);
  assert.equal(writeUrl({ ...d, views: { heatmap: null } }, manifest), "");
});

test("hub URL parameter validates against workspace_hubs and stays omitted on single-hub defaults", () => {
  const single = indexManifest({
    ...manifest,
    hub_id: "flusight",
    workspace_hubs: [{ id: "flusight", label: "FluSight" }],
  });
  const multi = indexManifest({
    ...manifest,
    hub_id: "flusight",
    workspace_hubs: [{ id: "flusight", label: "FluSight" }, { id: "covid", label: "COVID-19" }],
  });

  assert.equal(parseUrl("?hub=flusight", single).hub, "flusight");
  assert.equal(parseUrl("?hub=unknown_hub", single).hub, undefined);
  assert.equal(parseUrl("?hub=covid", multi).hub, "covid");

  const dSingle = defaults(single);
  assert.equal(writeUrl({ ...dSingle, hub: "flusight" }, single), "", "single-hub default stays clean");

  const dMulti = defaults(multi);
  const qMulti = writeUrl({ ...dMulti, hub: "covid" }, multi);
  assert.equal(qMulti, "?hub=covid");
  assert.equal(parseUrl(qMulti, multi).hub, "covid");
});

test("defaults and defaultDate adapt to geo.default_location and calendar.active_months", () => {
  const eu = indexManifest({
    ...manifest,
    geo: { default_location: "DE" },
    calendar: { active_months: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12] },
    locations: [{ id: "DE", abbr: "DE", name: "Germany" }, { id: "FR", abbr: "FR", name: "France" }],
    seasons: [{ id: "2025-2026", rounds: ["2025-11-26", "2025-07-02"], start: "2025-07-28", end: "2026-07-26" }],
    models: [{ id: "EU-m", abbr: "m", last: "2025-07-02" }],
  });
  const d = defaults(eu);
  assert.equal(d.location, "DE");
  assert.equal(d.date, "2025-07-02", "year-round hub selects July round instead of jumping out of summer");
  assert.deepEqual(parseUrl("?hz=0,1,8,16", eu).scope.horizons, [0, 1, 8, 16]);
});

test("model-set shorthand compacts common selections cleanly while preserving slots", () => {
  const bigModels = [
    { id: "FluSight-baseline", abbr: "baseline" },
    ...Array.from({ length: 5 }, (_, i) => ({ id: `team-desig-${i}`, abbr: `d${i}`, designated: true, source: "repo" })),
    ...Array.from({ length: 4 }, (_, i) => ({ id: `team-repo-${i}`, abbr: `r${i}`, designated: false, source: "repo" })),
    ...Array.from({ length: 5 }, (_, i) => ({ id: `local-run-${i}`, abbr: `l${i}`, source: i === 4 ? "synthetic" : "local" })),
    ...Array.from({ length: 5 }, (_, i) => ({ id: `flusight:ext-${i}`, abbr: `e${i}`, source: "hub", hub: "flusight" })),
  ];
  const bigMan = indexManifest({
    ...manifest,
    workspace_hubs: [{ id: "flusight", label: "FluSight" }],
    models: bigModels,
  });
  const dBig = defaults(bigMan);
  const sOf = (sel) => ({ ...dBig, sel });

  // Exact sets: *, @designated, @local, @repo, @hub:flusight
  const allIds = bigModels.filter((m) => m.id !== "FluSight-baseline").map((m) => m.id);
  const allUrl = writeUrl(sOf(create({ selected: allIds })), bigMan);
  assert.equal(allUrl, "?models=*");
  assert.deepEqual(parseUrl(allUrl, bigMan).sel.selected, allIds);

  const desigIds = bigModels.filter((m) => m.designated).map((m) => m.id);
  const desigUrl = writeUrl(sOf(create({ selected: desigIds })), bigMan);
  assert.equal(desigUrl, "?models=%40designated");
  assert.deepEqual(parseUrl(desigUrl, bigMan).sel.selected, desigIds);

  const localIds = bigModels.filter((m) => m.source === "local" || m.source === "synthetic").map((m) => m.id);
  const localUrl = writeUrl(sOf(create({ selected: localIds })), bigMan);
  assert.equal(localUrl, "?models=%40local");
  assert.deepEqual(parseUrl(localUrl, bigMan).sel.selected, localIds);

  const repoIds = bigModels.filter((m) => m.source === "repo").map((m) => m.id);
  const repoUrl = writeUrl(sOf(create({ selected: repoIds })), bigMan);
  assert.equal(repoUrl, "?models=%40repo");
  assert.deepEqual(parseUrl(repoUrl, bigMan).sel.selected, repoIds);

  const hubIds = bigModels.filter((m) => m.source === "hub").map((m) => m.id);
  const hubUrl = writeUrl(sOf(create({ selected: hubIds })), bigMan);
  assert.equal(hubUrl, "?models=%40hub%3Aflusight");
  assert.deepEqual(parseUrl(hubUrl, bigMan).sel.selected, hubIds);

  // Delta/complement encoding (*,-m1,-m2) + non-default charted slot order preserved
  const exceptTwo = allIds.filter((id) => id !== "team-desig-0" && id !== "local-run-1");
  const customSel = fromLists({ selected: exceptTwo, charted: ["flusight:ext-4", null, "local-run-0", "team-desig-2", "flusight:ext-1"] });
  const deltaUrl = writeUrl(sOf(customSel), bigMan);
  assert.match(deltaUrl, /models=\*,-team-desig-0,-local-run-1/);
  assert.match(deltaUrl, /chart=flusight%3Aext-4,,local-run-0,team-desig-2,flusight%3Aext-1/);
  const back = parseUrl(deltaUrl, bigMan);
  assert.deepEqual(new Set(back.sel.selected), new Set(exceptTwo));
  assert.deepEqual(chartedBySlot(back.sel), chartedBySlot(customSel));

  // Graceful handling of unknown tokens + literal ID matching even if ID starts with '-'
  assert.deepEqual(parseUrl("?models=team-desig-0,missing-model,*,-local-run-0,bogus", bigMan).sel.selected.includes("local-run-0"), false);
});

test("compressSearch / expandSearch losslessly compact long queries and keep hub + unknown params in plaintext", async () => {
  const models = [
    { id: "FluSight-baseline", abbr: "baseline" },
    ...Array.from({ length: 30 }, (_, i) => ({ id: `long-modeling-team-model-variant-${String(i).padStart(2, "0")}`, abbr: `m${i}` })),
  ];
  const m = indexManifest({
    ...manifest,
    hub_id: "flusight",
    workspace_hubs: [{ id: "flusight", label: "FluSight" }, { id: "covid", label: "COVID" }],
    models,
  });
  const d = defaults(m);
  // Pick 25 non-contiguous models so shorthand won't trivially collapse it below 200 chars, plus scope & heatmap
  const subset = models.slice(1).filter((_, i) => i % 2 === 0 || i < 12).slice(0, 22).map((x) => x.id);
  const sel = fromLists({ selected: subset, charted: [subset[10], subset[3], null, subset[0], subset[19]] });
  const st = {
    ...d,
    hub: "covid",
    sel,
    scope: { seasons: ["2024-2025", "2025-2026"], weeks: [4, 18], phase: "peak", fair: true, rank: "selected", scale: "log" },
    views: { heatmap: { rows: "model", cols: "date", metric: "wis", sort: "score", scale: "row", horizon: 2, model: "truth" } },
  };
  const plain = writeUrl(st, m, "?utm=paper1");
  assert.ok(plain.length > COMPRESS_MIN_LEN, `expected plain query > ${COMPRESS_MIN_LEN}, got ${plain.length}`);

  const compact = await compressSearch(plain, m);
  assert.ok(compact.length < plain.length * 0.7, `expected significant shrink: ${compact.length} vs ${plain.length}`);
  const cq = new URLSearchParams(compact);
  assert.equal(cq.get("hub"), "covid", "hub stays plaintext for synchronous boot");
  assert.equal(cq.get("utm"), "paper1", "unknown third-party param stays plaintext");
  assert.ok(cq.has("z"), "owned state compacted into z=");

  const expanded = await expandSearch(compact);
  const back = parseUrl(expanded, m);
  assert.equal(back.hub, "covid");
  assert.deepEqual(back.sel.selected, sel.selected);
  assert.deepEqual(chartedBySlot(back.sel), chartedBySlot(sel));
  assert.deepEqual(back.scope, st.scope);
  assert.deepEqual(back.views.heatmap, st.views.heatmap);
  assert.equal(new URLSearchParams(expanded).get("utm"), "paper1");

  // Short queries stay untouched and human-readable
  assert.equal(await compressSearch("?loc=25&sc=log", m), "?loc=25&sc=log");

  // Corrupt z= falls back gracefully without throwing, keeping plaintext outer params
  const corrupt = await expandSearch("?hub=covid&z=!!!not_valid_base64!!!&utm=1");
  assert.equal(corrupt, "?hub=covid&utm=1");
});

test("defaults falls back to top non-baseline models when a hub has no ensemble (recommended is empty)", () => {
  const bdbv = indexManifest({
    default_target: "wk inc confirmed cases",
    baseline: "BDBV-baseline",
    recommended: [],
    targets: [{ id: "wk inc confirmed cases" }, { id: "wk R_t" }],
    locations: [{ id: "CD", abbr: "CD", name: "DR Congo" }],
    seasons: [{ id: "2026-2027", rounds: ["2026-12-05"] }],
    models: [
      { id: "BDBV-baseline", baseline: true, targets: ["wk inc confirmed cases"], last: "2026-12-05" },
      { id: "Team-older", designated: false, targets: ["wk inc confirmed cases"], last: "2026-11-21" },
      { id: "Team-other-target", designated: true, targets: ["wk R_t"], last: "2026-12-05" },
      { id: "Team-desig", designated: true, targets: ["wk inc confirmed cases"], last: "2026-11-28" },
      { id: "Team-recent", designated: false, targets: ["wk inc confirmed cases"], last: "2026-12-05" },
      { id: "Team-third", designated: false, targets: ["wk inc confirmed cases"], last: "2026-11-28" },
    ],
  });
  const d = defaults(bdbv);
  assert.deepEqual(d.sel.selected, ["Team-desig", "Team-recent", "Team-third"]);
});
