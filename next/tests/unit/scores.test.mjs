import { test } from "node:test";
import assert from "node:assert/strict";
import { scopeOf, seasonWeekEnd, seasonWeekOf, horizonBands, isSeasonLong, targetHorizons } from "../../sections/scope.js";
import { groupWins, rankHistory, groupScoresQuery, biasOf, biasLevel, fmtBias } from "../../sections/scores/model.js";
import { metricsRequest, modelLocationsQuery, rowsFrom, sortRows, exportRows, fmtRel, relLevel, relMapColor, relScaleFor, coverageLevel, delimited, datesLabel, horizonsLabel, scoredHorizons, cliCommand } from "../../sections/scores/model.js";
import { parseUrl, writeUrl } from "../../features/url.js";

const iso = (ms) => new Date(ms).toISOString().slice(0, 10);
const manifest = {
  baseline: "B", seasons: [{ id: "2024-2025" }, { id: "2025-2026" }],
  seasonOf: (d) => (d >= "2025-07-27" ? "2025-2026" : "2024-2025"),
};

test("season weeks: week 1 is MMWR week 31", () => {
  assert.equal(iso(seasonWeekEnd(2025, 1)), "2025-08-02");
  assert.equal(iso(seasonWeekEnd(2024, 1)), "2024-08-03");
  assert.equal(seasonWeekOf(2025, Date.UTC(2025, 7, 2)), 1);
  assert.equal(seasonWeekOf(2025, Date.UTC(2025, 11, 27)), 22);
});

test("scopeOf follows the chart, normalizes, and resolves the location", () => {
  const s = scopeOf({ date: "2026-01-10", location: "06" }, manifest);
  assert.deepEqual(s.seasons, ["2025-2026"]);
  assert.equal(s.following, true);
  assert.equal(s.location, "states");
  assert.equal(s.baseline, "B");
  assert.equal(s.horizons, null);
  const p = scopeOf({ date: "2026-01-10", location: "06", scope: { seasons: ["2024-2025", "2025-2026", "x"], weeks: [20, 10], horizons: [0, 1, 2, 3], place: "current" } }, manifest);
  assert.deepEqual(p.seasons, ["2025-2026", "2024-2025"]);
  assert.deepEqual(p.weeks, [10, 20]);
  assert.equal(p.from, "2025-10-04");
  assert.equal(p.horizons, null, "all four horizons is no subset");
  assert.equal(p.location, "06");
  assert.equal(scopeOf({ date: "2026-01-10", scope: { weeks: [1, 53] } }, manifest).weeks, null);
});

test("metricsRequest: every model unless shared-only or rank among selected", () => {
  const sc = scopeOf({ date: "2026-01-10" }, manifest);
  const a = metricsRequest(sc, { target: "t", selected: ["m2", "m1"], allSeasons: ["2024-2025", "2025-2026"] });
  assert.equal(a.models, "all");
  assert.equal(new URLSearchParams(a.query).get("season"), "2025-2026");
  const b = metricsRequest({ ...sc, fair: true }, { target: "t", selected: ["m2", "m1"], allSeasons: ["2025-2026"] });
  assert.deepEqual(b.models, ["B", "m1", "m2"]);
  assert.equal(new URLSearchParams(b.query).get("fair"), "1");
  const c = metricsRequest({ ...sc, seasons: ["2025-2026", "2024-2025"], weeks: [3, 9], phase: "peak" }, { target: "t", selected: [], allSeasons: ["2024-2025", "2025-2026"] });
  const q = new URLSearchParams(c.query);
  assert.equal(q.get("season"), "all");
  assert.equal(q.get("weeks"), "3-9");
  assert.equal(q.get("phase"), "peak");
  assert.equal(c.full, null);
  assert.equal(q.get("horizons"), null);
  const d = metricsRequest({ ...sc, horizons: [1, 0] }, { target: "t", selected: [], allSeasons: ["2025-2026"] });
  assert.equal(new URLSearchParams(d.query).get("horizons"), "0,1");
  assert.equal(new URLSearchParams(d.full).get("horizons"), null);
  assert.equal(d.key, d.query);
  // the quick request: the full-pool scope on the selected models and the baseline
  assert.equal(new URLSearchParams(a.quick).get("models"), "B,m1,m2");
  assert.equal(new URLSearchParams(a.quick).get("season"), "2025-2026");
  assert.equal(b.quick, null, "already selected-only");
  assert.equal(new URLSearchParams(d.quick).get("horizons"), "0,1");
});

test("rowsFrom: the quick response stands in with relative WIS pending; Wins from the selected pool", () => {
  const H = (wis, n) => ({ wis, count: n });
  const pool = { baseline_model: "B", rankings: [
    { model_id: "B", has_data_in_scope: true, count: 20, wis: 100, relative_wis: 1, weeks_won: 0, weeks_competed: 2, by_horizon: { 0: H(50, 10) } },
    { model_id: "m1", has_data_in_scope: true, count: 20, wis: 80, relative_wis: 0.8, weeks_won: 0, weeks_competed: 2, by_horizon: { 0: H(25, 10) } },
  ] };
  const sel = { baseline_model: "B", rankings: pool.rankings.map((r) => ({ ...r, relative_wis: 0.7, weeks_won: r.model_id === "m1" ? 9 : 1, weeks_competed: 10 })) };
  const o = { ids: ["m1"], baseline: "B", scale: "natural", label: (id) => id };
  const wait = rowsFrom(sel, { ...o, wins: sel, pending: true });
  assert.equal(wait[0].rel, null);
  assert.equal(wait[1].rel, null, "the baseline is not ranked first while the others wait");
  assert.equal(wait[0].wis, 80);
  const done = rowsFrom(pool, { ...o, wins: sel });
  assert.equal(done[0].rel, 0.8);
  assert.deepEqual([done[0].wins, done[0].competed], [9, 10]);
  assert.equal(rowsFrom(pool, { ...o, wins: null })[0].wins, null);
});

const H = (wis, count, comp = [1, 1, 1]) => ({ wis, wis_log: wis / 100, count, cov50: 50, cov95: 90, sharpness_component: comp[0], overprediction_penalty: comp[1], underprediction_penalty: comp[2], calibration: { "0.5": 50 } });
const resp = {
  baseline_model: "B",
  rankings: [
    { model_id: "B", has_data_in_scope: true, count: 20, wis: 100, relative_wis: 1, by_horizon: { 0: H(50, 10), 1: H(150, 10) } },
    { model_id: "m1", has_data_in_scope: true, count: 20, wis: 80, relative_wis: 0.8, cov95: 93, by_horizon: { 0: H(25, 10), 1: H(135, 10) } },
    { model_id: "m2", has_data_in_scope: true, count: 4, wis: 80, relative_wis: 0.8, by_horizon: {} },
    { model_id: "m3", has_data_in_scope: false, count: 0, wis: null, status_note: "x", active_seasons: ["2023-2024"] },
  ],
};
const opts = { ids: ["m1", "m2", "m3"], baseline: "B", scale: "natural", label: (id) => id };

test("rowsFrom: overall, then a horizon-subset response with by-horizon from the full one", () => {
  const rows = rowsFrom(resp, opts);
  assert.deepEqual(rows.map((r) => r.id), ["m1", "m2", "m3", "B"]);
  assert.equal(rows[0].rel, 0.8);
  assert.equal(rows[0].byH[0].rel, 0.5);
  assert.equal(rows[2].active, false);
  assert.equal(rows[3].rel, 1);
  // the server scored horizon 0 alone: its numbers are used as they are (relative WIS from the server)
  const h0 = {
    baseline_model: "B",
    rankings: [
      { model_id: "B", has_data_in_scope: true, count: 10, wis: 50, relative_wis: 1, by_horizon: { 0: H(50, 10) } },
      { model_id: "m1", has_data_in_scope: true, count: 10, wis: 25, relative_wis: 0.47, by_horizon: { 0: H(25, 10) } },
      { model_id: "m2", has_data_in_scope: false, count: 0, wis: null },
    ],
  };
  const sub = rowsFrom(h0, { ...opts, full: resp });
  assert.equal(sub[0].wis, 25);
  assert.equal(sub[0].rel, 0.47);
  assert.equal(sub[0].n, 10);
  assert.equal(sub[0].byH[1].wis, 135, "by-horizon columns read the full response");
  assert.equal(sub[0].byH[1].rel, 0.9);
  assert.equal(sub[1].active, false, "no forecasts at that horizon");
});

test("sortRows: ties share a rank, unranked last, ranks only for scores", () => {
  const { ranked, unranked, ranks } = sortRows(rowsFrom(resp, opts), "rel");
  assert.deepEqual(ranked.map((r) => r.id), ["m1", "m2", "B"]);
  assert.deepEqual(unranked.map((r) => r.id), ["m3"]);
  assert.equal(ranks.get("m1"), 1);
  assert.equal(ranks.get("m2"), 1);
  assert.equal(ranks.get("B"), 3);
  assert.equal(sortRows(rowsFrom(resp, opts), "rel", true).ranked[0].id, "B");
  assert.equal(sortRows(rowsFrom(resp, opts), "name").ranks.size, 0);
});

test("score colors", () => {
  assert.equal(relLevel(1), 5);
  assert.equal(relLevel(0.5), 1);
  assert.equal(relLevel(0.1), 1);
  assert.equal(relLevel(3), 9);
  assert.equal(relLevel(null), null);
  assert.equal(coverageLevel(95, 95), 5);
  assert.equal(coverageLevel(80, 95), 8, "too narrow is warm");
  assert.equal(coverageLevel(99, 95), 4, "too wide is cool");

  assert.equal(relMapColor(null), null);
  assert.equal(relMapColor(0), null);
  assert.equal(relMapColor(-0.5), null);
  assert.equal(relMapColor(0.25), "var(--score-cool-2)");
  assert.equal(relMapColor(0.1), "var(--score-cool-2)");
  assert.equal(relMapColor(0.5), "var(--score-1)");
  assert.equal(relMapColor(1), "var(--score-5)");
  assert.equal(relMapColor(2), "var(--score-9)");
  assert.equal(relMapColor(4), "var(--score-9)");
  const subHalf = [0.3, 0.4, 0.48, 0.5, 0.54].map((x) => relMapColor(x));
  assert.equal(new Set(subHalf).size, 5, "distinct colors across 0.30..0.54");
  assert.match(subHalf[0], /^color-mix\(in srgb, var\(--score-cool-1\) \d+%, var\(--score-cool-2\)\)$/);
  assert.match(subHalf[1], /^color-mix\(in srgb, var\(--score-1\) \d+%, var\(--score-cool-1\)\)$/);
  assert.match(subHalf[2], /^color-mix\(in srgb, var\(--score-1\) \d+%, var\(--score-cool-1\)\)$/);
  assert.match(subHalf[4], /^color-mix\(in srgb, var\(--score-2\) \d+%, var\(--score-1\)\)$/);

  assert.equal(fmtRel(1), "1.000");
  assert.equal(fmtRel(0.5834), "0.583");
  assert.equal(fmtRel(null), "–");

  const std = relScaleFor([0.5, 0.75, 1.0, 1.5]);
  assert.equal(std.expanded, false);
  assert.equal(std.zeroPct, "50%");
  assert.deepEqual(std.ticks.map((t) => t.label), ["0.5", "1", "2"]);
  assert.equal(std.pos(0.5), "0%");
  assert.equal(std.pos(1), "50%");
  assert.equal(std.pos(2), "100%");
  assert.equal(std.color(0.4), "var(--score-1)");

  const exp = relScaleFor([0.48, 0.75, 1.0]);
  assert.equal(exp.expanded, true);
  assert.equal(exp.zeroPct, "66.6667%");
  assert.deepEqual(exp.ticks.map((t) => t.label), ["0.25", "0.5", "1", "2"]);
  assert.equal(exp.pos(0.25), "0%");
  assert.equal(exp.pos(0.5), "33.3333%");
  assert.equal(exp.pos(1), "66.6667%");
  assert.equal(exp.pos(2), "100%");
  assert.match(exp.color(0.48), /^color-mix\(in srgb, var\(--score-1\) \d+%, var\(--score-cool-1\)\)$/);
  assert.notEqual(exp.color(0.48), exp.color(0.5));

  assert.equal(relScaleFor([null, 0, -1, 0.6]).expanded, false);
});

test("labels, CSV, command", () => {
  const sc = scopeOf({ date: "2026-01-10" }, manifest);
  assert.equal(datesLabel(sc, (id) => id.slice(2, 4) + "–" + id.slice(-2), 2), "25–26");
  assert.equal(datesLabel({ ...sc, seasons: ["a", "b"], phase: "peak" }, (x) => x, 2), "All seasons · Peak");
  assert.equal(horizonsLabel(null), "0–3 wk");
  assert.equal(horizonsLabel([0, 2]), "0, 2 wk");
  assert.equal(delimited([{ a: 'x"y', b: 1, c: null }]), '﻿"a","b","c"\r\n"x""y",1,');
  assert.equal(delimited([{ a: "x\ty" }], "tsv"), "﻿a\r\nx y");
  const cmd = cliCommand({ ids: ["m1", "hub:x"], scope: { ...sc, fair: true, weeks: [2, 5] }, target: "wk inc flu hosp", defaultTarget: "wk inc flu hosp", isHub: (id) => id.startsWith("hub:"), hubBaseline: "B", allSeasons: 2 });
  assert.equal(cmd, "python3 viz/score_cli.py --models m1,B --season 2025-2026 --weeks 2-5 --location states --fair # hub models left out");
  const ranked = cliCommand({ ids: ["m1"], scope: { ...sc, horizons: [0, 1] }, target: "t", defaultTarget: "t", isHub: () => false, hubBaseline: "B", allSeasons: 2 });
  assert.match(ranked, /--models m1,B .* # Rel\. WIS among these only · 0–1 wk not in CLI$/);
});

test("URL: scope and leaderboard keys round-trip; defaults stay out", () => {
  const m = {
    ...manifest, seasonById: new Map([["2024-2025", {}], ["2025-2026", {}]]),
    modelById: new Map([["B", {}], ["m1", {}]]), targetById: new Map([["t", {}]]), locationById: new Map([["US", {}]]),
    default_target: "t", targets: [{ id: "t" }], locations: [{ id: "US" }], recommended: [], allRounds: [{ iso: "2026-01-10", t: Date.UTC(2026, 0, 10) }],
  };
  const out = parseUrl("ss=2024-2025,zz&wk=10-4&ph=peak&hz=1,2&pl=US&fair=1&bl=m1&rk=sel&sc=log&sort=-wis&cols=wins,bogus&open=m1", m);
  assert.deepEqual(out.scope, { seasons: ["2024-2025"], weeks: [4, 10], phase: "peak", horizons: [1, 2], place: "US", fair: true, baseline: "m1", rank: "selected", scale: "log" });
  assert.deepEqual(out.scores, { sort: "wis", rev: true, cols: ["wins"], open: ["m1"] });
  const q = writeUrl({ target: "t", location: "US", date: "2026-01-10", scope: out.scope, scores: out.scores }, m);
  assert.equal(q, "?ss=2024-2025&wk=4-10&ph=peak&hz=1,2&pl=US&fair=1&bl=m1&rk=sel&sc=log&sort=-wis&cols=wins&open=m1");
  assert.equal(writeUrl({ target: "t", location: "US", date: "2026-01-10", scope: {}, scores: { sort: "rel", rev: false, cols: [], open: [] } }, m), "");
});

test("rowsFrom and horizonsLabel support extended RespiCast horizons (-1, 4 wk)", () => {
  const euResp = {
    rankings: [
      {
        model_id: "euEns", has_data_in_scope: true, count: 100, wis: 110, mae: 140, relative_wis: 0.85,
        by_horizon: { "-1": { wis: 50, count: 20 }, 1: { wis: 100, count: 25 }, 2: { wis: 120, count: 25 }, 3: { wis: 130, count: 25 }, 4: { wis: 150, count: 25 } },
      },
      {
        model_id: "quantileBaseline", has_data_in_scope: true, count: 100, wis: 130, mae: 170, relative_wis: 1,
        by_horizon: { 1: { wis: 110, count: 25 }, 2: { wis: 130, count: 25 }, 3: { wis: 140, count: 25 }, 4: { wis: 180, count: 25 } },
      },
    ],
  };
  const rs = rowsFrom(euResp, { ids: ["euEns"], baseline: "quantileBaseline", scale: "natural", label: (x) => x });
  const r = rs.find((x) => x.id === "euEns");
  assert.equal(r.byH[-1]?.wis, 50);
  assert.equal(r.byH[4]?.wis, 150);
  assert.ok(Math.abs(r.byH[4].rel - 150 / 180) < 1e-9);
  assert.equal(horizonsLabel(null, [1, 2, 3, 4]), "1–4 wk");
  assert.equal(horizonsLabel(null, [-1, 0, 1, 2, 3, 4]), "-1–4 wk");
});

test("modelLocationsQuery mirrors metricsRequest across seasons, window, horizons, rank, and fair", () => {
  const sc = scopeOf({ date: "2026-01-10" }, manifest);
  const q1 = new URLSearchParams(modelLocationsQuery("m1", sc, { target: "t", selected: ["m2"], allSeasons: ["2024-2025", "2025-2026"] }));
  assert.equal(q1.get("model"), "m1");
  assert.equal(q1.get("target"), "t");
  assert.equal(q1.get("season"), "2025-2026");
  assert.equal(q1.get("models"), "all");
  assert.equal(q1.get("fair"), "0");
  assert.equal(q1.get("baseline"), "B");
  assert.equal(q1.get("horizons"), null);

  // all-seasons + window + horizon subset
  const qAll = new URLSearchParams(modelLocationsQuery("m1", {
    ...sc, seasons: ["2025-2026", "2024-2025"], weeks: [4, 12], phase: "pre", horizons: [2, 1],
  }, { target: "t", selected: [], allSeasons: ["2024-2025", "2025-2026"], availableHorizons: [1, 2, 3, 4] }));
  assert.equal(qAll.get("season"), "all");
  assert.equal(qAll.get("weeks"), "4-12");
  assert.equal(qAll.get("phase"), "pre");
  assert.equal(qAll.get("horizons"), "1,2");

  // rank among selected OR fair=1 constrains models list and ensures queried model is present
  const qSel = new URLSearchParams(modelLocationsQuery("m3", { ...sc, rank: "selected" }, {
    target: "t", selected: ["m2", "m1"], allSeasons: ["2024-2025", "2025-2026"], baseline: "B_eff",
  }));
  assert.equal(qSel.get("models"), "B_eff,m1,m2,m3");
  assert.equal(qSel.get("baseline"), "B_eff");
  assert.equal(qSel.get("fair"), "0");

  const qFair = new URLSearchParams(modelLocationsQuery("m1", { ...sc, fair: true }, {
    target: "t", selected: ["m2"], allSeasons: ["2025-2026"],
  }));
  assert.equal(qFair.get("fair"), "1");
  assert.equal(qFair.get("models"), "B,m1,m2");
});

test("rowsFrom, sortRows, and exportRows support categorical PMF evaluations (RPS, Log loss, Brier, Mode hit)", () => {
  const pmfResp = {
    is_categorical: true,
    ordinal: true,
    rank_metric: "rps",
    baseline_model: "B-cat",
    rankings: [
      {
        model_id: "B-cat", has_data_in_scope: true, count: 40, rps: 0.40, log_score: 1.15, brier: 0.72, hit_mode: 42.5,
        relative_wis: 1.0, pct_diff_vs_baseline: 0.0,
        by_horizon: { 0: { rps: 0.30, log_score: 1.0, count: 20 }, 1: { rps: 0.50, log_score: 1.3, count: 20 } },
      },
      {
        model_id: "M-good", has_data_in_scope: true, count: 40, rps: 0.20, log_score: 0.70, brier: 0.40, hit_mode: 75.0,
        relative_wis: 0.52, pct_diff_vs_baseline: -50.0,
        by_horizon: { 0: { rps: 0.15, log_score: 0.6, count: 20 }, 1: { rps: 0.25, log_score: 0.8, count: 20 } },
      },
    ],
  };
  const rs = rowsFrom(pmfResp, { ids: ["M-good"], baseline: "B-cat", scale: "natural", label: (id) => id });
  const good = rs.find((r) => r.id === "M-good");
  assert.equal(good.isCategorical, true);
  assert.equal(good.active, true);
  assert.equal(good.rps, 0.20);
  assert.equal(good.logScore, 0.70);
  assert.equal(good.brier, 0.40);
  assert.equal(good.hitMode, 75.0);
  assert.equal(good.rel, 0.52);
  assert.equal(good.byH[0].rel, 0.5);
  assert.equal(good.byH[1].rel, 0.5);

  const byRps = sortRows(rs, "rps").ranked;
  assert.deepEqual(byRps.map((r) => r.id), ["M-good", "B-cat"]);
  const byHit = sortRows(rs, "hitMode").ranked;
  assert.deepEqual(byHit.map((r) => r.id), ["M-good", "B-cat"]);

  const sc = scopeOf({ date: "2026-01-10" }, manifest);
  const exp = exportRows(pmfResp, {
    order: byRps.map((r) => r.id),
    ranks: sortRows(rs, "rps").ranks,
    scope: sc,
    target: "wk flu hosp rate change",
    scopeLabel: "All states",
    sourceOf: () => "hub",
  });
  assert.equal(exp[0].rps, 0.2);
  assert.equal(exp[0].log_loss, 0.7);
  assert.equal(exp[0].mode_hit_pct, 75);
});

test("scopeOf and URL adapt dynamically to target-specific horizon lists", () => {
  const eu = {
    baseline: "B",
    default_target: "ili",
    seasonOf: (d) => (d >= "2025-07-27" ? "2025-2026" : "2024-2025"),
    seasonById: new Map([["2025-2026", {}]]),
    modelById: new Map([["B", {}], ["m1", {}]]),
    locationById: new Map([["DE", {}]]),
    targetById: new Map([["ili", { id: "ili", horizons: { required: [1, 2, 3, 4], optional: [-1] } }]]),
    targets: [{ id: "ili", horizons: { required: [1, 2, 3, 4], optional: [-1] } }],
    locations: [{ id: "DE" }],
    seasons: [{ id: "2025-2026" }],
    recommended: [],
    allRounds: [{ iso: "2026-01-10", t: Date.UTC(2026, 0, 10) }],
  };
  assert.equal(scopeOf({ target: "ili", date: "2026-01-10", scope: { horizons: [1, 2, 3, 4] } }, eu, [1, 2, 3, 4]).horizons, null);
  assert.deepEqual(scopeOf({ target: "ili", date: "2026-01-10", scope: { horizons: [0, 1, 2] } }, eu, [1, 2, 3, 4]).horizons, [1, 2]);
  assert.equal(parseUrl("hz=1,2,3,4", eu).scope, undefined, "target default [1..4] stays omitted");
  assert.deepEqual(parseUrl("hz=0,1,2,3", eu).scope.horizons, [0, 1, 2, 3], "subset matching another hub is preserved");
  assert.equal(writeUrl({ target: "ili", location: "DE", date: "2026-01-10", scope: { horizons: [1, 2, 3] } }, eu), "?hz=1,2,3");
  assert.equal(writeUrl({ target: "ili", location: "DE", date: "2026-01-10", scope: { horizons: [1, 2, 3, 4] } }, eu), "");
});

test("scoredHorizons and rowsFrom omit un-scored baseline horizons (RespiCast h=0) and adapt when baseline changes", () => {
  const euResp = {
    baseline_model: "respicast-quantileBaseline",
    rankings: [
      {
        model_id: "respicast-hubEnsemble", has_data_in_scope: true, count: 400, wis: 130, relative_wis: 0.80,
        by_horizon: { 0: { wis: 80, count: 80 }, 1: { wis: 110, count: 80 }, 2: { wis: 130, count: 80 }, 3: { wis: 140, count: 80 }, 4: { wis: 170, count: 80 } },
      },
      {
        model_id: "respicast-quantileBaseline", has_data_in_scope: true, count: 320, wis: 165, relative_wis: 1.0,
        by_horizon: { 1: { wis: 120, count: 80 }, 2: { wis: 150, count: 80 }, 3: { wis: 170, count: 80 }, 4: { wis: 210, count: 80 } },
      },
    ],
  };
  const rsBase = rowsFrom(euResp, { ids: ["respicast-hubEnsemble"], baseline: "respicast-quantileBaseline", scale: "natural", label: (x) => x });
  assert.equal(rsBase.find((r) => r.id === "respicast-quantileBaseline").byH[0], null);
  assert.equal(rsBase.find((r) => r.id === "respicast-hubEnsemble").byH[0].rel, null);
  assert.deepEqual(scoredHorizons(rsBase, [0, 1, 2, 3, 4]), [1, 2, 3, 4]);

  // Export uses scored/present horizons when no model has h=0 (e.g. baseline-only or 1-4 wk response)
  const expNo0 = exportRows({
    baseline_model: "respicast-quantileBaseline",
    rankings: [euResp.rankings[1]],
  }, {
    order: ["respicast-quantileBaseline"],
    ranks: new Map([["respicast-quantileBaseline", 1]]),
    scope: { location: "states", seasons: ["2025-2026"], rank: "all", scale: "natural", fair: false, baseline: "respicast-quantileBaseline" },
    target: "ILI incidence",
    scopeLabel: "All countries",
    sourceOf: () => "repo",
  });
  assert.equal("h0_wis_nowcast" in expNo0[0], false);
  assert.equal(expNo0[0].h1_wis_1wk, 120);
  assert.equal(expNo0[0].h4_wis, 210);

  // Switching baseline to hubEnsemble (which does have h=0) expands scoredHorizons to [0, 1, 2, 3, 4]
  const rsEns = rowsFrom(
    { ...euResp, baseline_model: "respicast-hubEnsemble" },
    { ids: ["respicast-quantileBaseline"], baseline: "respicast-hubEnsemble", scale: "natural", label: (x) => x },
  );
  assert.equal(rsEns.find((r) => r.id === "respicast-hubEnsemble").byH[0].rel, 1);
  assert.deepEqual(scoredHorizons(rsEns, [0, 1, 2, 3, 4]), [0, 1, 2, 3, 4]);
});

test("URL ?cols=horizons round-trips and keeps legacy ?cols=h0,h1 parsing intact", () => {
  const m = {
    ...manifest, seasonById: new Map([["2024-2025", {}], ["2025-2026", {}]]),
    modelById: new Map([["B", {}], ["m1", {}]]), targetById: new Map([["t", {}]]), locationById: new Map([["US", {}]]),
    default_target: "t", targets: [{ id: "t" }], locations: [{ id: "US" }], recommended: [], allRounds: [{ iso: "2026-01-10", t: Date.UTC(2026, 0, 10) }],
  };
  const parsed = parseUrl("cols=wins,horizons", m);
  assert.deepEqual(parsed.scores?.cols, ["wins", "horizons"]);
  assert.equal(writeUrl({ target: "t", location: "US", date: "2026-01-10", scores: parsed.scores }, m), "?cols=wins,horizons");
  const legacy = parseUrl("cols=h0,h1", m);
  assert.deepEqual(legacy.scores?.cols, ["h0", "h1"]);
});

test("season-long and short-range models: data horizons, bands, and the long glyph", () => {
  const m = {
    targets: [{ id: "t", horizons: [-1, 0, 1, 2, 3, 4], data_horizons: [0, 1, 2, 3, 4, 5, 6, 7, 8] }],
    models: [
      { id: "short", horizons: { t: [0, 1, 2, 3, 4] }, horizons_latest: { t: [0, 1, 2, 3, 4] } },
      { id: "long", horizons: { t: [0, 1, 2, 3, 4, 5, 6, 7, 8] }, horizons_latest: { t: [0, 1, 2, 3, 4, 5, 6, 7, 8] } },
    ],
  };
  m.targetById = new Map(m.targets.map((t) => [t.id, t]));
  m.modelById = new Map(m.models.map((x) => [x.id, x]));
  assert.deepEqual(targetHorizons(m, "t"), [0, 1, 2, 3, 4, 5, 6, 7, 8]);
  assert.equal(isSeasonLong(m, "long", "t"), true);
  assert.equal(isSeasonLong(m, "short", "t"), false);
  assert.deepEqual(horizonBands(m, "t", [1, 2, 3, 4, 5, 6, 7, 8]), { shortMax: 4, short: [1, 2, 3, 4], long: [5, 6, 7, 8] });
  m.models.pop();
  assert.equal(horizonBands(m, "t", [1, 2, 3, 4]), null);
});

test("selected date: the chart's round alone, its season, and a date on the requests", () => {
  const st = { date: "2025-12-06", target: "t", location: "US", sel: { selected: [] }, scope: { round: "chart", seasons: ["2024-2025"] } };
  const sc = scopeOf(st, manifest);
  assert.equal(sc.round, "2025-12-06");
  assert.deepEqual(sc.seasons, ["2025-2026"]);
  assert.match(metricsRequest(sc, { target: "t", selected: ["A"], allSeasons: ["2024-2025", "2025-2026"] }).query, /date=2025-12-06/);
  assert.match(groupScoresQuery("location", sc, { target: "t", models: ["A", "B"] }), /date=2025-12-06/);
  assert.equal(datesLabel(sc, (x) => x, 2), "Dec 6 round");
  const m = {
    ...manifest, seasonById: new Map([["2024-2025", {}], ["2025-2026", {}]]),
    modelById: new Map([["B", {}]]), targetById: new Map([["t", {}]]), locationById: new Map([["US", {}]]),
    default_target: "t", targets: [{ id: "t" }], locations: [{ id: "US" }], recommended: [], allRounds: [{ iso: "2025-12-06", t: Date.UTC(2025, 11, 6) }],
  };
  const qs = writeUrl({ target: "t", location: "US", date: "2025-12-06", scope: { round: "chart" }, scores: { sort: "rel", rev: false, cols: [], open: [] } }, m);
  assert.equal(qs, "?rd=chart");
  assert.equal(parseUrl(qs, m).scope?.round, "chart");
});

test("place wins: lowest Relative WIS per group among the models, only where two or more compete", () => {
  const resp = { models: {
    A: { MA: { rel_wis: 0.8, rel_wis_log: 0.9, n: 4 }, CA: { rel_wis: 1.2, rel_wis_log: 0.7, n: 4 }, TX: { rel_wis: 0.5, n: 4 } },
    B: { MA: { rel_wis: 1.1, rel_wis_log: 1.0, n: 4 }, CA: { rel_wis: 0.9, rel_wis_log: 1.1, n: 4 } },
  } };
  const w = groupWins(resp, ["A", "B"], false);
  assert.deepEqual(w.get("A"), { won: 1, competed: 2, groups: ["MA"] });
  assert.deepEqual(w.get("B"), { won: 1, competed: 2, groups: ["CA"] });
  assert.deepEqual(groupWins(resp, ["A", "B"], true).get("A").won, 2);
});

test("rank over time: each round's own rank, and the season-to-date tournament's", () => {
  const resp = {
    models: {
      A: { "2025-01-04": { rel_wis: 0.5, rel_wis_log: 0.6, n: 4 }, "2025-01-11": { rel_wis: 2, rel_wis_log: 1.9, n: 1 } },
      B: { "2025-01-04": { rel_wis: 1, rel_wis_log: 1, n: 4 }, "2025-01-11": { rel_wis: 1, rel_wis_log: 1, n: 1 } },
      C: { "2025-01-11": { rel_wis: 0.8, rel_wis_log: 0.7, n: 1 } },
    },
    // the leaderboard's tournament after each round: A stays ahead on the season despite one bad round
    cumulative: { "2025-01-04": { A: [0.5, 0.6], B: [1, 1] }, "2025-01-11": { A: [0.7, 1.2], B: [1, 1], C: [0.9, 0.8] } },
  };
  assert.deepEqual(rankHistory(resp, "A").map((p) => [p.rank, p.of, p.cum, p.cumOf]), [[1, 2, 1, 2], [3, 3, 1, 3]]);
  assert.deepEqual(rankHistory(resp, "A", { log: true }).map((p) => p.cum), [1, 3]);
  // among the leaderboard's rows only (C not selected): C's scores still count in the tournament, not in the rank
  assert.deepEqual(rankHistory(resp, "A", { log: true, among: ["B"] }).map((p) => [p.rank, p.of, p.cum, p.cumOf]), [[1, 2, 1, 2], [2, 2, 2, 2]]);
});

test("bias: overprediction against underprediction, one signed number", () => {
  assert.equal(biasOf({ over: 3, under: 1 }), 0.5);
  assert.equal(biasOf({ over: 0, under: 2 }), -1);
  assert.equal(biasOf({ over: 0, under: 0 }), null);
  assert.equal(biasOf({ over: null, under: 1 }), null);
  assert.deepEqual([fmtBias(0.5), fmtBias(-0.314), fmtBias(0.001), fmtBias(null)], ["+0.50", "−0.31", "0.00", "–"]);
  assert.deepEqual([0.05, -0.2, 0.5, -1].map(biasLevel), [5, 6, 7, 9]);
});
