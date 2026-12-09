"""Unit tests for peak math (`core/peaks.py`) and PeakService caching/scoring (`core/peak_data.py`)."""

from datetime import date, timedelta
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import polars as pl

import conftest  # noqa: F401
from viz.core.overlay import OverlayModel, RequestOverlay, request_overlay_scope
from viz.core.peaks import (
    LOG_SCORE_FLOOR,
    extract_peak_rows,
    score_size,
    score_timing,
    summarize_size,
    summarize_timing,
    week_index,
)
from viz.core.workspace import HubManager


def _build_peak_hub(root: Path, *, include_timing_on_b: bool = False) -> Path:
    hub = root / "peak_hub"
    (hub / "auxiliary-data").mkdir(parents=True)
    (hub / "model-output" / "model-a").mkdir(parents=True)
    (hub / "model-output" / "model-b").mkdir(parents=True)
    (hub / "model-output" / "no-peaks").mkdir(parents=True)
    (hub / "target-data").mkdir(parents=True)

    pl.DataFrame([
        {"location": "US", "location_name": "United States", "abbreviation": "US", "population": 330000000},
        {"location": "01", "location_name": "Alabama", "abbreviation": "AL", "population": 5000000},
        {"location": "06", "location_name": "California", "abbreviation": "CA", "population": 39000000},
    ]).write_csv(hub / "auxiliary-data" / "locations.csv")

    d0 = date(2025, 10, 4)
    truth_dates = [(d0 + timedelta(days=7 * w)).isoformat() for w in range(36)]
    truth_rows = []
    for loc, peak_w, peak_v in (("US", 13, 40000.0), ("01", 12, 800.0), ("06", 14, 5000.0)):
        for w, d_str in enumerate(truth_dates):
            val = round(peak_v * max(0.05, 1.0 - abs(w - peak_w) / 10.0), 1)
            truth_rows.append({
                "as_of": "2026-06-15",
                "location": loc,
                "target_end_date": d_str,
                "target": "wk inc flu hosp",
                "value": val,
            })
    pl.DataFrame(truth_rows).write_csv(hub / "target-data" / "oracle-output.csv")

    cand_dates = truth_dates[:25]
    ref_dates = ["2025-12-06", "2025-12-13"]
    q_levels = [0.025, 0.05, 0.25, 0.5, 0.75, 0.95, 0.975]

    for ref in ref_dates:
        rows_a = []
        rows_b = []
        for loc, base_val in (("US", 38000.0), ("01", 750.0), ("06", 4800.0)):
            for q in q_levels:
                val = base_val * (0.6 + 0.8 * q)
                rows_a.append({
                    "reference_date": ref,
                    "target": "peak inc flu hosp",
                    "horizon": "",
                    "target_end_date": "",
                    "location": loc,
                    "output_type": "quantile",
                    "output_type_id": str(q),
                    "value": val,
                })
                rows_b.append({
                    "reference_date": ref,
                    "target": "peak inc flu hosp",
                    "horizon": "",
                    "target_end_date": "",
                    "location": loc,
                    "output_type": "quantile",
                    "output_type_id": str(q),
                    "value": val * 1.05,
                })
            for idx, cw in enumerate(cand_dates):
                p = 0.5 if idx == 13 else 0.5 / (len(cand_dates) - 1)
                rows_a.append({
                    "reference_date": ref,
                    "target": "peak week inc flu hosp",
                    "horizon": "",
                    "target_end_date": "",
                    "location": loc,
                    "output_type": "pmf",
                    "output_type_id": cw,
                    "value": p,
                })
                if include_timing_on_b:
                    rows_b.append({
                        "reference_date": ref,
                        "target": "peak week inc flu hosp",
                        "horizon": "",
                        "target_end_date": "",
                        "location": loc,
                        "output_type": "pmf",
                        "output_type_id": cw,
                        "value": p,
                    })
        pl.DataFrame(rows_a).write_csv(hub / "model-output" / "model-a" / f"{ref}-model-a.csv")
        pl.DataFrame(rows_b).write_csv(hub / "model-output" / "model-b" / f"{ref}-model-b.csv")

    pl.DataFrame([{
        "reference_date": "2025-12-06",
        "target": "wk inc flu hosp",
        "horizon": 0,
        "target_end_date": "2025-12-06",
        "location": "US",
        "output_type": "quantile",
        "output_type_id": "0.5",
        "value": 1234.0,
    }]).write_csv(hub / "model-output" / "no-peaks" / "2025-12-06-no-peaks.csv")
    return hub


class TestPeakMath(unittest.TestCase):
    def test_summarize_timing_unsorted_and_presorted_parity(self):
        dates = ["2026-01-17", "2026-01-03", "2026-01-10", "2025-12-27"]
        probs = [0.2, 0.6, 1.0, 0.2]  # total = 2.0 (renormalized); NaN/neg filtered
        s_unsorted = summarize_timing(
            dates + ["2026-01-24", "2026-01-31"],
            probs + [float("nan"), -0.5],
            data_cutoff="2026-01-03",
        )
        pairs = sorted(zip(dates, probs))
        s_presorted = summarize_timing(
            [d for d, _ in pairs] + ["2026-01-24"],
            [p for _, p in pairs] + [0.0],
            data_cutoff="2026-01-03",
            _presorted=True,
        )
        self.assertIsNotNone(s_unsorted)
        self.assertIsNotNone(s_presorted)
        self.assertEqual(s_unsorted["raw_sum"], 2.0)
        self.assertEqual(s_unsorted["mode"], "2026-01-10")
        self.assertEqual(s_unsorted["mode_prob"], 0.5)
        self.assertEqual(s_unsorted["median"], "2026-01-10")
        self.assertEqual(s_unsorted["p_passed"], 0.4)
        for key in ("raw_sum", "mode", "mode_prob", "median", "i50", "i90", "p_passed"):
            self.assertEqual(s_unsorted[key], s_presorted[key])

    def test_summarize_size_crossing_duplicate_and_out_of_range_quantiles(self):
        # Crossing quantiles repaired monotonically; 0.025/0.975 out of [0.1, 0.9] -> None
        s = summarize_size(
            [0.9, 0.5, 0.25, 0.25, 0.75, 0.1],
            [500.0, 200.0, 300.0, 280.0, 400.0, 100.0],
        )
        self.assertIsNotNone(s)
        self.assertEqual(s["median"], 300.0)
        self.assertEqual(s["i50"], [280.0, 400.0])  # duplicate 0.25 picks first monotone value (280)
        self.assertIsNone(s["i95"][0])
        self.assertIsNone(s["i95"][1])

        # Exact _presorted parity on non-standard levels needing interpolation
        levels = [0.01, 0.1, 0.4, 0.6, 0.9, 0.99]
        vals = [10.0, 50.0, 200.0, 300.0, 500.0, 800.0]
        s_plain = summarize_size(list(reversed(levels)), list(reversed(vals)))
        s_pre = summarize_size(levels, vals, _presorted=True)
        self.assertEqual(s_plain, s_pre)
        self.assertAlmostEqual(s_pre["median"], 250.0)

    def test_score_timing_rps_missing_week_and_ties(self):
        timing = summarize_timing(["2026-01-03", "2026-01-17"], [0.5, 0.5])  # 2026-01-10 skipped
        sc = score_timing(timing, ["2026-01-10", "2026-01-17"])  # obs = earliest tie = 2026-01-10
        self.assertIsNotNone(sc)
        self.assertEqual(sc["p_observed"], 0.5)
        self.assertAlmostEqual(sc["log_score"], -math.log(0.5))
        # Week 0 (Jan 3): cdf=0.5, truth=0 -> 0.25; Week 1 (Jan 10): cdf=0.5, truth=1 -> 0.25; Week 2 (Jan 17): cdf=1, truth=1 -> 0
        self.assertAlmostEqual(sc["rps"], 0.5)
        self.assertEqual(week_index("2026-01-17", "2026-01-03"), 2)

        sc_miss = score_timing(summarize_timing(["2026-01-03"], [1.0]), ["2026-01-10"])
        self.assertAlmostEqual(sc_miss["log_score"], -math.log(LOG_SCORE_FLOOR))
        self.assertAlmostEqual(sc_miss["rps"], 1.0)

    def test_score_size_and_extract_peak_rows(self):
        sz = summarize_size([0.25, 0.5, 0.75], [100.0, 200.0, 300.0])
        sc = score_size(sz, 250.0)
        self.assertIsNotNone(sc)
        self.assertEqual(sc["error"], -50.0)
        self.assertAlmostEqual(sc["pct_error"], -20.0)
        self.assertTrue(sc["in50"])

        raw = pl.DataFrame({
            "reference_date": ["2025-12-06", "2025-12-06"],
            "location": ["1", "US"],
            "target": ["peak inc flu hosp", "peak week inc flu hosp"],
            "output_type": ["quantile", "pmf"],
            "output_type_id": ["0.5", "2026-01-03"],
            "value": [123.0, 1.0],
        })
        ext = extract_peak_rows(raw, pad_single_digit_fips=True)
        self.assertEqual(sorted(ext["location"].to_list()), ["01", "US"])


class TestPeakService(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_season_view_scopes_common_and_size_only_counts(self):
        hub = _build_peak_hub(self.tmp, include_timing_on_b=False)
        mgr = HubManager(data_dir=hub, mode="local", cli_hubs=[hub])
        ctx = mgr.get_context(None)
        models = ["model-a", "model-b", "no-peaks"]
        for mid in models:
            ctx.loader.cache_mgr.get_model_peak_parquet(mid)

        v_loc = ctx.loader.peaks.season_view("wk inc flu hosp", "US", "2025-12-06", models, skill_scope="location")
        self.assertTrue(v_loc["available"])
        self.assertEqual(v_loc["missing"], ["no-peaks"])
        self.assertTrue(v_loc["skill"]["final"])
        by_id = {m["model_id"]: m for m in v_loc["skill"]["models"]}
        self.assertEqual(by_id["model-a"]["n_timing"], 2)
        self.assertEqual(by_id["model-a"]["n_size"], 2)
        self.assertIsNotNone(by_id["model-a"]["rps"])
        # Size-only model has n_timing == 0, n_size == 2, and rps == None
        self.assertEqual(by_id["model-b"]["n_timing"], 0)
        self.assertEqual(by_id["model-b"]["n_size"], 2)
        self.assertIsNone(by_id["model-b"]["rps"])
        self.assertIsNotNone(by_id["model-b"]["size_wis_pct"])

        v_st = ctx.loader.peaks.season_view("wk inc flu hosp", "US", "2025-12-06", models, skill_scope="states", common=True)
        self.assertEqual(v_st["missing"], ["no-peaks"])
        st_by_id = {m["model_id"]: m for m in v_st["skill"]["models"]}
        # 2 state locations ("01", "06") * 2 rounds = 4
        self.assertEqual(st_by_id["model-a"]["n_timing"], 4)
        self.assertEqual(st_by_id["model-b"]["n_size"], 4)
        self.assertIsNone(st_by_id["model-b"]["rps"])

    def test_caches_invalidation_map_reuse_and_non_peak_skip_order(self):
        hub = _build_peak_hub(self.tmp, include_timing_on_b=True)
        mgr = HubManager(data_dir=hub, mode="local", cli_hubs=[hub])
        ctx = mgr.get_context(None)
        peaks = ctx.loader.peaks

        # Cold states call warms _all_summary_cache & _score_cache
        v1 = peaks.season_view("wk inc flu hosp", "US", "2025-12-06", ["model-a", "no-peaks", "model-b"], skill_scope="states")
        self.assertEqual(v1["missing"], ["no-peaks"])
        self.assertGreater(len(peaks._all_summary_cache), 0)
        self.assertGreater(len(peaks._score_cache), 0)

        # Warm repeat, common toggle, and map_layer reuse cached summaries without re-reading parquets
        with patch.object(pl, "scan_parquet", side_effect=AssertionError("should not scan parquet on warm hit")):
            v2 = peaks.season_view("wk inc flu hosp", "US", "2025-12-06", ["model-a", "no-peaks", "model-b"], skill_scope="states", common=True)
            v3 = peaks.season_view("wk inc flu hosp", "01", "2025-12-13", ["model-a", "model-b"], skill_scope="location")
            ml = peaks.map_layer("wk inc flu hosp", "2025-12-06", "model-a")
        self.assertEqual(v2["skill"]["models"][0]["n_timing"], 4)
        self.assertEqual(v3["location"], "01")
        self.assertIn("06", ml["locations"])

        # Updating a cached peak parquet invalidates stale summaries automatically via (mtime_ns, size)
        pq_b = ctx.loader.cache_mgr.get_model_peak_parquet("model-b")
        self.assertIsNotNone(pq_b)
        df_b = pl.read_parquet(pq_b)
        df_b_mod = df_b.with_columns(
            pl.when(pl.col("output_type") == "quantile").then(pl.col("value") * 2.0).otherwise(pl.col("value")).alias("value")
        )
        df_b_mod.write_parquet(pq_b)
        st = pq_b.stat()
        os.utime(pq_b, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        v4 = peaks.season_view("wk inc flu hosp", "US", "2025-12-06", ["model-b"], skill_scope="states")
        self.assertNotEqual(
            v4["skill"]["models"][0]["size_wis"],
            next(m for m in v1["skill"]["models"] if m["model_id"] == "model-b")["size_wis"],
        )

        # Authoritative peak_targets=[] skips scanning without adding extra scans
        ctx.loader.scan_models()["no-peaks"]["peak_targets"] = []
        fake_snap = dict(ctx.loader.scan_models())
        fake_snap["no-peaks"] = {**fake_snap["no-peaks"], "peak_targets": []}
        with patch.object(ctx.loader, "scan_models", return_value=fake_snap):
            v5 = peaks.season_view("wk inc flu hosp", "US", "2025-12-06", ["no-peaks", "model-a"], skill_scope="location")
            self.assertEqual(v5["missing"], ["no-peaks"])

        peaks.clear_cache()
        self.assertEqual(len(peaks._all_summary_cache), 0)
        self.assertEqual(len(peaks._loc_summary_cache), 0)
        self.assertEqual(len(peaks._score_cache), 0)

    def test_uploaded_model_visitor_isolation(self):
        hub = _build_peak_hub(self.tmp)
        mgr = HubManager(data_dir=hub, mode="local", cli_hubs=[hub])
        ctx = mgr.get_context(None)

        pq1 = self.tmp / "visitor1" / "peak.parquet"
        pq2 = self.tmp / "visitor2" / "peak.parquet"
        pq1.parent.mkdir(parents=True)
        pq2.parent.mkdir(parents=True)

        def _make_peak_pq(dest: Path, median_val: float, peak_week: str):
            pl.DataFrame([
                {"reference_date": "2025-12-06", "location": "US", "target": "peak inc flu hosp", "output_type": "quantile", "output_type_id": "0.25", "value": median_val * 0.8},
                {"reference_date": "2025-12-06", "location": "US", "target": "peak inc flu hosp", "output_type": "quantile", "output_type_id": "0.5", "value": median_val},
                {"reference_date": "2025-12-06", "location": "US", "target": "peak inc flu hosp", "output_type": "quantile", "output_type_id": "0.75", "value": median_val * 1.2},
                {"reference_date": "2025-12-06", "location": "US", "target": "peak week inc flu hosp", "output_type": "pmf", "output_type_id": peak_week, "value": 1.0},
            ]).write_parquet(dest)

        _make_peak_pq(pq1, 11111.0, "2025-12-27")
        _make_peak_pq(pq2, 99999.0, "2026-01-17")

        meta_common = {
            "dates": ["2025-12-06"],
            "seasons": ["2025-2026"],
            "targets": ["wk inc flu hosp"],
            "peak_targets": ["peak inc flu hosp", "peak week inc flu hosp"],
            "peak_dates": ["2025-12-06"],
        }
        ov1 = RequestOverlay(
            owner_key="sid:v1",
            hub_id=ctx.hub_id,
            models={"shared-upload-name": OverlayModel(model_id="shared-upload-name", hub_id=ctx.hub_id, meta=meta_common, peak_parquet=pq1)},
        )
        ov2 = RequestOverlay(
            owner_key="sid:v2",
            hub_id=ctx.hub_id,
            models={"shared-upload-name": OverlayModel(model_id="shared-upload-name", hub_id=ctx.hub_id, meta=meta_common, peak_parquet=pq2)},
        )

        with request_overlay_scope(ov1):
            r1 = ctx.loader.peaks.season_view("wk inc flu hosp", "US", "2025-12-06", ["shared-upload-name"], skill_scope="location")
        with request_overlay_scope(ov2):
            r2 = ctx.loader.peaks.season_view("wk inc flu hosp", "US", "2025-12-06", ["shared-upload-name"], skill_scope="location")

        self.assertEqual(r1["models"][0]["size"]["median"], 11111.0)
        self.assertEqual(r1["models"][0]["timing"]["median"], "2025-12-27")
        self.assertEqual(r2["models"][0]["size"]["median"], 99999.0)
        self.assertEqual(r2["models"][0]["timing"]["median"], "2026-01-17")

    def test_peak_only_remote_manifest_model_supported_end_to_end(self):
        hub = _build_peak_hub(self.tmp, include_timing_on_b=True)
        # Create a synced remote-hub-style peak-only model (peak-output/*.parquet only, no weekly files)
        pk_rel = "peak-output/peaks-only-model/2025-12-06-peaks-only-model.parquet"
        pk_file = hub / pk_rel
        pk_file.parent.mkdir(parents=True)
        d0 = date(2025, 10, 4)
        cand_dates = [(d0 + timedelta(days=7 * w)).isoformat() for w in range(25)]
        pk_rows = []
        for loc, base_val in (("US", 40000.0), ("01", 800.0), ("06", 5000.0)):
            for q in (0.25, 0.5, 0.75):
                pk_rows.append({
                    "reference_date": "2025-12-06",
                    "location": loc,
                    "target": "peak inc flu hosp",
                    "output_type": "quantile",
                    "output_type_id": str(q),
                    "value": base_val * (0.8 + 0.4 * q),
                })
            for idx, cw in enumerate(cand_dates):
                pk_rows.append({
                    "reference_date": "2025-12-06",
                    "location": loc,
                    "target": "peak week inc flu hosp",
                    "output_type": "pmf",
                    "output_type_id": cw,
                    "value": 1.0 if idx == 13 else 0.0,
                })
        pl.DataFrame(pk_rows).write_parquet(pk_file)

        # Write standalone remote manifest.json with both weekly+peak and peak-only entries
        weekly_pq_rel = "model-output/model-a/2025-12-06-model-a.parquet"
        (hub / weekly_pq_rel).parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame([
            {"reference_date": "2025-12-06", "target": "wk inc flu hosp", "horizon": 0, "target_end_date": "2025-12-06",
             "location": "US", "output_type": "quantile", "output_type_id": 0.5, "value": 30000.0},
        ]).write_parquet(hub / weekly_pq_rel)
        pk_a_rel = "peak-output/model-a/2025-12-06-model-a.parquet"
        (hub / pk_a_rel).parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame(pk_rows).write_parquet(hub / pk_a_rel)

        man = {
            "seasons": ["2025-2026"],
            "files": {
                "model-a/2025-12-06": {
                    "model": "model-a",
                    "reference_date": "2025-12-06",
                    "path": weekly_pq_rel,
                    "samples_path": "",
                    "pmf_path": "",
                    "peak_path": pk_a_rel,
                    "targets": ["wk inc flu hosp"],
                    "output_types": ["quantile", "pmf"],
                    "peak_targets": ["peak inc flu hosp", "peak week inc flu hosp"],
                },
                "peaks-only-model/2025-12-06": {
                    "model": "peaks-only-model",
                    "reference_date": "2025-12-06",
                    "path": "",
                    "samples_path": "",
                    "pmf_path": "",
                    "peak_path": pk_rel,
                    "targets": [],
                    "output_types": ["quantile", "pmf"],
                    "peak_targets": ["peak inc flu hosp", "peak week inc flu hosp"],
                },
            },
        }
        (hub / "manifest.json").write_text(json.dumps(man))

        mgr = HubManager(data_dir=hub, mode="local", cli_hubs=[hub], include_enclosing=False)
        ctx = mgr.get_context(None)
        ctx.loader.include_remote = False
        models = ctx.loader.scan_models(force_refresh=True)

        self.assertIn("peaks-only-model", models)
        po = models["peaks-only-model"]
        self.assertEqual(po["targets"], [])
        self.assertEqual(po["peak_targets"], ["peak inc flu hosp", "peak week inc flu hosp"])
        self.assertEqual(po["seasons"], ["2025-2026"])

        next_man = ctx.next_data.manifest()
        next_po = next(m for m in next_man["models"] if m["id"] == "peaks-only-model")
        self.assertEqual(next_po["targets"], [])
        self.assertEqual(next_po["peak_targets"], ["peak inc flu hosp", "peak week inc flu hosp"])

        # Weekly prescore & evaluation skip peak-only model cleanly
        oracle = ctx.loader.get_oracle(as_polars=True)
        prescored = ctx.loader.prescore.get_model_task_scores("wk inc flu hosp", ["peaks-only-model"], models, oracle, non_negative=True)
        self.assertEqual(prescored, {})
        from viz.core.evaluation import EvaluationParams
        ev = ctx.eval_engine.evaluate(EvaluationParams(models=["model-a", "peaks-only-model"], location="US", season="2025-2026"))
        by_ev = {r["model_id"]: r for r in ev.rankings}
        self.assertFalse(by_ev["peaks-only-model"]["has_data_in_scope"])

        # PeakService scores peak-only model normally
        pv = ctx.loader.peaks.season_view("wk inc flu hosp", "US", "2025-12-06", ["model-a", "peaks-only-model"], skill_scope="states")
        by_pk = {m["model_id"]: m for m in pv["skill"]["models"]}
        self.assertIn("peaks-only-model", by_pk)
        self.assertEqual(by_pk["peaks-only-model"]["n_timing"], 2)
        self.assertIsNotNone(by_pk["peaks-only-model"]["rps"])
        self.assertAlmostEqual(by_pk["peaks-only-model"]["rps"], by_pk["model-a"]["rps"])

        # Model details inspect peak-output/ and avoid falling back to weekly default target
        det = ctx.loader.get_model_details("peaks-only-model")
        self.assertIsNotNone(det)
        self.assertEqual(det["specs"]["targets"], [])
        self.assertEqual(det["specs"]["horizons"], [])
        self.assertEqual(det["specs"]["peak_targets"], ["peak inc flu hosp", "peak week inc flu hosp"])
        self.assertEqual(det["specs"]["peak_rounds"], 1)
        self.assertGreater(det["specs"]["total_disk_bytes"], 0)
        self.assertEqual(det["specs"]["total_predictions_est"], 0)


if __name__ == "__main__":
    unittest.main()
