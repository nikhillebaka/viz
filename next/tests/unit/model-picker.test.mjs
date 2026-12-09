// The model picker's pure logic: typed search, filter values, variant lines, name parts, rail filters, sets, and the bottom section.
// Uses a small manifest shaped like the real one (core/next_api.py).
import { test } from "node:test";
import assert from "node:assert/strict";
import { indexManifest } from "../../lib/api.js";
import * as S from "../../features/selection.js";
import { browse, nameParts, linesOf, rowLine, designatedMarks, catalog, parseQuery, facetsOf, rankTopCharted } from "../../features/ModelPicker.js";
import { defaults } from "../../features/url.js";

const H = "wk inc flu hosp";
const model = (id, o = {}) => ({
  id, abbr: id.replace(/^.*?:/, "").replace(/^[^-]+-/, ""), team: id.replace(/^.*?:/, "").split("-")[0], team_name: "",
  family: "", source: "repo", hub: null, designated: false, seasons: ["2025-2026"], targets: [H], kind: "individual", inputs: [], ...o,
});
const M = indexManifest({
  hub: "test", default_target: H, baseline: "FluSight-baseline", recommended: ["UMass-gbqr_1src"],
  targets: [{ id: H }],
  seasons: [{ id: "2025-2026", label: "2025–26", rounds: ["2025-11-22"], start: "2025-08-01", end: "2026-07-31" }],
  hubs: [{ id: "flusight", label: "CDC FluSight", short_label: "FluSight" }],
  locations: [],
  models: [
    model("FluSight-baseline", { family: "Baseline" }),
    model("UMass-gbqr_1src", { family: "GBQR", inputs: ["NHSN admissions"], name: "GBQR with NHSN" }),
    model("UMass-gbqr_4src_spatial", { family: "GBQR", inputs: ["NHSN admissions", "NSSP ED visits"] }),
    model("UMass-gbqr_4src", { family: "GBQR", inputs: ["NHSN admissions", "NSSP ED visits"] }),
    model("UMass-gbqr_old", { family: "GBQR", seasons: ["2024-2025"] }),
    model("UMass-AR2", { family: "AR" }),
    model("flusight:CU-ensemble", { source: "hub", hub: "flusight", team: "CU", kind: "ensemble", designated: true }),
    model("flusight:CU-base", { source: "hub", hub: "flusight", team: "CU" }),
    model("flusight:ZTeam-alpha", { source: "hub", hub: "flusight", team: "ZTeam", designated: true }),
  ],
});
const items = (g) => g.groups.flatMap((x) => x.items);

test("name parts: split at _, without a leading part that is the family", () => {
  assert.deepEqual(nameParts({ abbr: "gbqr_4src_spatial", family: "GBQR" }), ["4src", "spatial"]);
  assert.deepEqual(nameParts({ abbr: "AR2_nc_none", family: "AR" }), ["AR2", "nc", "none"]);
  assert.deepEqual(nameParts({ abbr: "gbqr", family: "GBQR" }), ["gbqr"]);
});

test("lines: three or more of one team and family from one source", () => {
  const { lines } = linesOf(M, catalog(M, H));
  assert.deepEqual([...lines.values()].map((l) => [l.title, l.ids.length]), [["GBQR", 4]]);
});

test("browse: sections by source; a line holds its shown variants and the parts that tell them apart", () => {
  const g = browse(M, { target: H, season: "2025-2026" });
  assert.deepEqual(g.groups.map((x) => x.title), ["This repo", "FluSight"]);
  const line = items(g).find((x) => x.type === "line");
  assert.equal(line.all, 3, "the one not in season is not in the line");
  assert.deepEqual(line.parts.map((p) => p.part), ["4src", "1src", "spatial"]);
  assert.deepEqual(g.away.ids, ["UMass-gbqr_old"]);
  assert.equal(g.away.title, "Not in 2025–26");
});

test("browse: chosen parts narrow a line; rail filters any-of within, all-of across; counts skip their own filter", () => {
  const key = [...linesOf(M, catalog(M, H)).lines.keys()][0];
  const g = browse(M, { target: H, season: "2025-2026", parts: new Map([[key, new Set(["4src"])]]) });
  assert.deepEqual(items(g).find((x) => x.type === "line").ids.sort(), ["UMass-gbqr_4src", "UMass-gbqr_4src_spatial"]);
  const f = (o) => ({ source: new Set(), kind: new Set(), input: new Set(), family: new Set(), team: new Set(), ...o });
  const nssp = browse(M, { target: H, season: "2025-2026", filters: f({ input: new Set(["NSSP ED visits"]) }) });
  assert.equal(nssp.shown, 2);
  assert.equal(nssp.counts.input.get("NHSN admissions"), 3, "Data counts ignore the Data filter");
  assert.equal(browse(M, { target: H, season: "2025-2026", filters: f({ source: new Set(["FluSight"]), kind: new Set(["Ensemble"]) }) }).shown, 1);
});

test("sets: designated, recommended, selected", () => {
  const sel = S.create({ selected: ["UMass-AR2"] });
  const g = (set) => browse(M, { target: H, season: "2025-2026", set, sel }).ids;
  assert.deepEqual(g("designated").sort(), ["flusight:CU-ensemble", "flusight:ZTeam-alpha"]);
  assert.deepEqual(g("recommended"), ["UMass-gbqr_1src"]);
  assert.deepEqual(g("selected"), ["UMass-AR2"]);
});

test("rows: the readable name when there is one; designated marked only where it tells a team's models apart", () => {
  assert.equal(rowLine(M.modelById.get("UMass-gbqr_1src")), "GBQR with NHSN");
  assert.equal(rowLine(M.modelById.get("flusight:CU-ensemble")), "CU · ensemble");
  const d = designatedMarks(M);
  assert.ok(d.has("flusight:CU-ensemble"));
  assert.ok(!d.has("flusight:ZTeam-alpha"), "ZTeam's only model");
});

test("typed search: key:value; an unknown key is a word", () => {
  assert.deepEqual(parseQuery("team:umass gbqr data:nssp"), { words: ["gbqr"], tokens: [{ key: "team", value: "umass" }, { key: "input", value: "nssp" }] });
  assert.deepEqual(parseQuery("foo:bar").words, ["foo:bar"]);
  const ids = (q) => browse(M, { target: H, season: "2025-2026", query: q }).ids;
  assert.deepEqual(ids("team:cu").sort(), ["flusight:CU-base", "flusight:CU-ensemble"]);
  assert.ok(ids("team:u").length && !ids("team:u").some((id) => id.includes("CU-")), "from the start of a word: team:u is UMass, not CU");
});

test("filter values: source, a family of one is Other, kind, data or Not stated", () => {
  const f = facetsOf(M, M.modelById.get("flusight:CU-ensemble"));
  assert.deepEqual(f.source, ["FluSight"]);
  assert.deepEqual(f.kind, ["Ensemble"]);
  assert.deepEqual(f.input, ["Not stated"]);
  assert.deepEqual(catalog(M, H).facets.get("UMass-AR2").family, ["Other"], "AR has one model here");
});

test("peak-only models appear under matching weekly target, are searchable by 'peaks', and skipped by default 3 fan picks", () => {
  const mp = indexManifest({
    hub: "flusight-like",
    default_target: H,
    baseline: "FluSight-baseline",
    targets: [{ id: H }, { id: "wk flu hosp rate change", is_categorical: true }],
    seasons: [{ id: "2025-2026", label: "2025–26", rounds: ["2025-12-06"], start: "2025-08-01", end: "2026-07-31" }],
    models: [
      model("FluSight-baseline", { family: "Baseline" }),
      model("A-PeakOnly", { targets: [], peak_targets: ["peak inc flu hosp", "peak week inc flu hosp"], designated: true }),
      model("Z-Weekly", { targets: [H], last: "2025-12-06" }),
    ],
  });
  assert.ok(catalog(mp, H).ids.includes("A-PeakOnly"));
  assert.ok(!catalog(mp, "wk flu hosp rate change").ids.includes("A-PeakOnly"));
  assert.deepEqual(browse(mp, { target: H, season: "2025-2026", query: "peaks only" }).ids, ["A-PeakOnly"]);
  assert.equal(rowLine(mp.modelById.get("A-PeakOnly")), "A · Peaks only");
  // defaults() should pick Z-Weekly and skip A-PeakOnly (even though A-PeakOnly is designated and sorts first)
  assert.deepEqual(defaults(mp).sel.selected, ["Z-Weekly"]);
});

test("rankTopCharted picks top 5 by active Rel. WIS / Rel. Log WIS, categorical metrics, and fallbacks", () => {
  const mm = indexManifest({
    hub: "scores-test",
    default_target: H,
    baseline: "FluSight-baseline",
    recommended: ["Rec-Unscored"],
    targets: [{ id: H }],
    seasons: [{ id: "2025-2026", label: "2025–26", rounds: ["2025-12-06"], start: "2025-08-01", end: "2026-07-31" }],
    models: [
      model("FluSight-baseline", { family: "Baseline" }),
      model("M1", {}),
      model("M2", {}),
      model("M3", {}),
      model("M4", {}),
      model("M5", {}),
      model("M6", {}),
      model("Rec-Unscored", {}),
      model("PeakOnly", { targets: [], peak_targets: ["peak inc flu hosp"], designated: true }),
    ],
  });
  const candidates = ["FluSight-baseline", "M1", "M2", "M3", "M4", "M5", "M6", "Rec-Unscored", "PeakOnly"];
  const resp = {
    rankings: [
      { model_id: "FluSight-baseline", has_data_in_scope: true, count: 20, relative_wis: 1.0, relative_wis_log: 1.0, wis: 100, wis_log: 0.5 },
      { model_id: "M1", has_data_in_scope: true, count: 20, relative_wis: 0.40, relative_wis_log: 0.90, wis: 40, wis_log: 0.45 },
      { model_id: "M2", has_data_in_scope: true, count: 20, relative_wis: 0.50, relative_wis_log: 0.30, wis: 50, wis_log: 0.15 },
      { model_id: "M3", has_data_in_scope: true, count: 20, relative_wis: 0.60, relative_wis_log: 0.80, wis: 60, wis_log: 0.40 },
      { model_id: "M4", has_data_in_scope: true, count: 20, relative_wis: 0.70, relative_wis_log: 0.40, wis: 70, wis_log: 0.20 },
      { model_id: "M5", has_data_in_scope: true, count: 20, relative_wis: 0.80, relative_wis_log: 0.50, wis: 80, wis_log: 0.25 },
      { model_id: "M6", has_data_in_scope: true, count: 20, relative_wis: 0.85, relative_wis_log: 0.35, wis: 85, wis_log: 0.18 },
      { model_id: "Rec-Unscored", has_data_in_scope: false, count: 0 },
    ],
  };

  assert.deepEqual(
    rankTopCharted(candidates, resp, { scale: "natural", baseline: "FluSight-baseline", manifest: mm }),
    ["M1", "M2", "M3", "M4", "M5"],
  );
  assert.deepEqual(
    rankTopCharted(candidates, resp, { scale: "log", baseline: "FluSight-baseline", manifest: mm }),
    ["M2", "M6", "M4", "M5", "M3"],
  );

  // Fallback to absolute wis / wis_log when relative_wis is null (no baseline in scope)
  const noBaseResp = {
    rankings: [
      { model_id: "M1", has_data_in_scope: true, count: 10, relative_wis: null, relative_wis_log: null, wis: 90, wis_log: 0.1 },
      { model_id: "M2", has_data_in_scope: true, count: 10, relative_wis: null, relative_wis_log: null, wis: 10, wis_log: 0.9 },
    ],
  };
  assert.deepEqual(
    rankTopCharted(["M1", "M2", "Rec-Unscored", "PeakOnly"], noBaseResp, { scale: "natural", manifest: mm }),
    ["M2", "M1", "Rec-Unscored", "PeakOnly"],
  );
  assert.deepEqual(
    rankTopCharted(["M1", "M2", "Rec-Unscored", "PeakOnly"], noBaseResp, { scale: "log", manifest: mm }),
    ["M1", "M2", "Rec-Unscored", "PeakOnly"],
  );

  // Categorical PMF targets rank by relative_wis -> rps -> log_score
  const catResp = {
    is_categorical: true,
    ordinal: true,
    rankings: [
      { model_id: "M1", has_data_in_scope: true, count: 12, relative_wis: null, rps: 0.35, log_score: 1.2 },
      { model_id: "M2", has_data_in_scope: true, count: 12, relative_wis: null, rps: 0.15, log_score: 0.9 },
    ],
  };
  assert.deepEqual(rankTopCharted(["M1", "M2"], catResp, { manifest: mm }), ["M2", "M1"]);

  // Unscored fallback: active in round -> recommended -> designated -> non-peak-only
  const round = { has: (id) => id === "M4" };
  assert.deepEqual(
    rankTopCharted(["PeakOnly", "M1", "Rec-Unscored", "M4"], null, { manifest: mm, round }),
    ["M4", "Rec-Unscored", "M1", "PeakOnly"],
  );

  // Short filtered pool preserves existing charted models up to 5
  assert.deepEqual(
    rankTopCharted(["M6", "M5"], resp, {
      scale: "natural",
      baseline: "FluSight-baseline",
      manifest: mm,
      existingCharted: ["M1", "M5", "M2", "M3", "M4"],
      preferExistingOnShortPool: true,
    }),
    ["M5", "M6", "M1", "M2", "M3"],
  );
});
