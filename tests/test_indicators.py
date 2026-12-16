"""The indicator store: registries, places, build/versioning, statistics, search, adapters and API."""

from datetime import date, timedelta
import http.client
import json
import os
from pathlib import Path
import shutil
import socketserver
import tempfile
import threading
import unittest
from unittest import mock

import polars as pl

import conftest  # noqa: F401
from viz.core.briefing_feeds import BriefingFeedStore
from viz.core.indicators import api
from viz.core.indicators import registry as R
from viz.core.indicators import schema as S
from viz.core.indicators.adapters import FeedAdapter, HubTruthAdapter
from viz.core.indicators.places import Place, PlaceIndex, reference_index
from viz.core.indicators.search import EntityIndex, build_records
from viz.core.indicators.stats import series_stats
from viz.core.indicators.store import KEEP_SNAPSHOTS, Batch, IndicatorStore, Plan

from test_briefings import _build_us_and_eu_workspace, _fixture_router


def _src(sid="test_src", **kw):
    return R.SOURCE_BY_ID.get(sid) or R.Source(id=sid, label=sid, publisher="test", url="", **kw)


def _weekly(n, start=date(2026, 1, 3), value=lambda i: float(i), **cols):
    ends = [start + timedelta(weeks=i) for i in range(n)]
    df = pl.DataFrame({"end": ends, "v": [value(i) for i in range(n)]})
    return S.raw_frame(df, period_start=pl.col("end") - timedelta(days=6), period_end=pl.col("end"), value=pl.col("v"), **cols)


class FakeAdapter:
    """Serves whatever batches the test puts in `self.batches` ({source_id: (fingerprint, Batch)})."""

    def __init__(self, name="fake"):
        self.name = name
        self.batches = {}
        self.fail_plan = False
        self.built = []

    def plan(self):
        if self.fail_plan:
            raise RuntimeError("upstream listing failed")
        out = []
        for sid, (fp, batch) in self.batches.items():
            def build(sid=sid, batch=batch):
                self.built.append(sid)
                if isinstance(batch, Exception):
                    raise batch
                return batch
            out.append(Plan(sid, fp, build))
        return out


# --------------------------------------------------------------------------------------- registry


class TestRegistry(unittest.TestCase):
    def test_static_registry_is_valid_and_consistent(self):
        R.validate(R.PATHOGENS, R.INDICATORS, R.SOURCES)
        for cid, (ind, pid, _strata) in R.CONCEPT_MAP.items():
            self.assertIn(ind, R.INDICATOR_BY_ID, cid)
            if pid:
                self.assertIn(pid, R.PATHOGEN_BY_ID, cid)
        for key, pid in R.CATALOG_PATHOGENS.items():
            self.assertIn(pid, R.PATHOGEN_BY_ID, key)
        self.assertEqual(R.pathogen_ancestors("flu.a.h3n2"), ("flu.a.h3n2", "flu.a", "flu"))

    def test_validation_rejects_malformed_entries(self):
        ok_p, ok_i, ok_s = list(R.PATHOGENS), list(R.INDICATORS), list(R.SOURCES)
        with self.assertRaises(R.RegistryError):
            R.validate(ok_p + [R.Pathogen("flu", "dup")], ok_i, ok_s)
        with self.assertRaises(R.RegistryError):
            R.validate(ok_p + [R.Pathogen("orphan.child", "x")], ok_i, ok_s)
        with self.assertRaises(R.RegistryError):  # proportions change in percentage points
            R.validate(ok_p, ok_i + [R.Indicator("bad_share", "x", "proportion", "%", "pct")], ok_s)
        with self.assertRaises(R.RegistryError):
            R.validate(ok_p, ok_i + [R.Indicator("Bad Id", "x", "count", "", "pct")], ok_s)
        with self.assertRaises(R.RegistryError):
            R.validate(ok_p, ok_i, ok_s + [R.Source("s", "x", "p", "", redistribution="maybe")])

    def test_strata_labels(self):
        self.assertEqual(R.strata_label("setting=sentinel_primary_care;quantile=p50"), "sentinel primary care, p50")
        self.assertEqual(S.canonical_strata("b=2;a=1;a=1"), "a=1;b=2")
        self.assertEqual(S.parse_series_key("s|i|p|CA:atlantic|k=v;x=y")["strata"], "k=v;x=y")


# ----------------------------------------------------------------------------------------- places


class TestPlaces(unittest.TestCase):
    def setUp(self):
        self.ix = reference_index()

    def test_resolution_across_schemes(self):
        cases = {
            ("fips", "25"): "25", ("fips", "6"): "06", ("usps", "ma"): "25", ("iso2", "FR"): "FR", ("iso2", "UK"): "GB",
            ("iso2", "EL"): "GR", ("iso2", "EU"): "EU/EEA", ("iso2", "XE"): "GB-ENG", ("iso2", "XS"): "GB-SCT",
            ("iso2", "XK"): "XK", ("iso3", "X09"): "GB-ENG", ("iso3", "X12"): "GB-SCT", ("iso3", "MDR"): "PT-30", ("iso2", "PR"): "72", ("iso3", "DEU"): "DE", ("hhs", "hhs3"): "HHS:3", ("hhs", "Region 10"): "HHS:10",
            ("hhs", "US"): "US", ("who_region", "EUR"): "WHO:EUR", ("nextstrain", "North America"): "REGION:north-america",
            ("nextstrain", "Europe"): "UN:europe", ("ca_postal", "on"): "CA-ON", ("iso3166_2", "cd-nk"): "CD-NK",
            ("name", "Nord Kivu"): "CD-NK", ("key", "CA:atlantic"): "CA:atlantic",
        }
        for (scheme, code), want in cases.items():
            self.assertEqual(self.ix.resolve(scheme, code), want, (scheme, code))
        for scheme, code in (("iso2", "ZZ"), ("fips", "99"), ("key", "nowhere"), ("iso2", ""), ("iso2", None)):
            self.assertIsNone(self.ix.resolve(scheme, code))
        with self.assertRaises(ValueError):
            self.ix.resolve("postcode", "01002")

    def test_ambiguous_names_need_a_parent(self):
        self.assertIsNone(self.ix.resolve("name", "Georgia"))  # the country and the US state
        self.assertEqual(self.ix.resolve("name", "Georgia", within="US"), "13")
        self.assertEqual(self.ix.resolve("name", "Georgia", within="WHO:EUR"), "GE")
        # a reference place outranks a source-added place with the same name
        ix = self.ix.with_extra([Place("CD-HZ:X1", "Ituri", "subnational2", parent="CD", origin="source:x")])
        self.assertEqual(ix.resolve("name", "Ituri", within="CD"), "CD-IT")

    def test_worldwide_subdivisions(self):
        ix = self.ix
        cases = {("iso3166_2", "DE-BY"): "DE-BY", ("hasc", "de.by"): "DE-BY", ("name", "Bayern"): "DE-BY", ("name", "Bavière"): "DE-BY",
                 ("name", "Catalunya"): "ES-CT", ("iso3166_2", "ES-M"): "ES-MD", ("name", "Madrid"): "ES-MD", ("name", "Lombardia"): "IT-25",
                 ("name", "Île-de-France"): "FR-IDF", ("iso3166_2", "FR-75"): "FR-75", ("name", "London"): "GB-ENG:london",
                 ("name", "Kent"): "GB-KEN", ("iso3166_2", "CN-GD"): "CN-GD", ("name", "Sao Paulo"): "BR-SP", ("iso3166_2", "FR-GF"): "GF"}
        for (scheme, code), want in cases.items():
            self.assertEqual(ix.resolve(scheme, code), want, (scheme, code))
        # countries and built-in places keep their names; repeated subdivision names need a parent
        for name, want in (("Mexico", "MX"), ("Luxembourg", "LU"), ("Panama", "PA"), ("Tshopo", "CD-TO"), ("Massachusetts", "25")):
            self.assertEqual(ix.resolve("name", name), want, name)
        self.assertIsNone(ix.resolve("name", "Punjab"))
        self.assertEqual((ix.resolve("name", "Punjab", within="IN"), ix.resolve("name", "Punjab", within="PK")), ("IN-PB", "PK-PB"))
        # the real first level sits between a country and Natural Earth's finer units
        self.assertEqual(ix.ancestors("FR-75")[:2], ("FR-IDF", "FR"))
        self.assertEqual(ix.ancestors("GB-KEN")[:3], ("GB-ENG:south-east", "GB-ENG", "GB"))
        self.assertEqual(ix.get("FR-IDF").level, "subnational1")
        self.assertIn("EU/EEA", ix.ancestors("IT-25"))
        self.assertEqual([k for k, p in ix.by_key.items() if p.parent and p.parent not in ix.by_key], [])
        self.assertGreater(sum(p.level == "subnational1" for p in ix.by_key.values()), 3800)
        countries_with_subdivisions = {p.parent for p in ix.by_key.values() if p.level == "subnational1" and ix.get(p.parent).level == "country"}
        self.assertGreater(len(countries_with_subdivisions), 200)

    def test_populations(self):
        ix = reference_index()
        for key, source in (("25", "census"), ("BR-SP", "ibge"), ("DE-BY", "eurostat"), ("DE", "worldbank"), ("IN-UP", "wikidata"),
                            ("66", "worldbank")):
            p = ix.by_key[key]
            self.assertEqual(p.population_source, source, key)
            self.assertGreater(p.population, 10_000, key)
            self.assertGreaterEqual(p.population_year or 2020, 2015, key)
        self.assertGreater(sum(1 for p in ix.by_key.values() if p.population), 3500)
        self.assertEqual(ix.by_key["CA-ON"].population_source, "")  # Wikidata never overrides a built-in population
        # a Eurostat region matched by name to a much smaller place loses to Wikidata's figure
        self.assertLess(ix.by_key["SI-067"].population, 10_000)
        self.assertEqual(ix.frame().schema["population_year"], pl.Int64)

    def test_membership(self):
        anc = self.ix.ancestors("25")
        for a in ("US", "HHS:1", "WHO:AMR", "REGION:north-america", "WORLD"):
            self.assertIn(a, anc)
        self.assertIn("EU/EEA", self.ix.ancestors("FR"))
        self.assertIn("UN:europe", self.ix.ancestors("FR"))
        self.assertIn("REGION:north-america", self.ix.ancestors("MX"))
        self.assertNotIn("EU/EEA", self.ix.ancestors("CH"))
        self.assertEqual(self.ix.get("US").name, "United States")
        f = self.ix.frame()
        self.assertEqual(f["place_key"].n_unique(), f.height)
        self.assertGreater(f.filter(pl.col("level") == "country").height, 240)


# ------------------------------------------------------------------------------------------ store


class StoreTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="viz_indicators_test_"))
        self.ad = FakeAdapter()
        self.store = IndicatorStore(self.tmp, [self.ad])

    def tearDown(self):
        self.store.stop_maintenance()
        self.store.wait_idle(10)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def put(self, sid, fp, batch):
        self.ad.batches[sid] = (fp, batch)

    def obs(self, sid):
        snap = self.store.snapshot()
        return pl.read_parquet(snap.root / "obs" / f"{sid}.parquet")


class TestStoreBuild(StoreTestBase):
    def test_standardise_flags_dedupe_and_hold(self):
        base = dict(indicator_id="lab_positivity", pathogen_id="flu", place_scheme="iso2")
        rows = pl.concat([
            _weekly(3, place_code=pl.lit("FR"), num=pl.lit(5.0), den=pl.lit(10.0), **base),
            # value 120% and num > den
            S.raw_frame(pl.DataFrame({"x": [1]}), period_start=date(2026, 1, 31), period_end=date(2026, 2, 6), value=120.0,
                        num=12.0, den=10.0, place_code="FR", **base),
            # small denominator
            S.raw_frame(pl.DataFrame({"x": [1]}), period_start=date(2026, 2, 7), period_end=date(2026, 2, 13), value=50.0,
                        num=1.0, den=2.0, place_code="FR", **base),
            # duplicate period: the later publication wins
            S.raw_frame(pl.DataFrame({"x": [1, 2]}), period_start=date(2026, 2, 14), period_end=date(2026, 2, 20),
                        value=pl.Series([10.0, 11.0]), as_of=pl.Series([date(2026, 2, 21), date(2026, 2, 28)]), place_code="FR", **base),
            # unplaceable, bad period, NaN, and empty rows
            _weekly(2, place_code=pl.lit("ZZ"), **base),
            S.raw_frame(pl.DataFrame({"x": [1]}), period_start=date(2026, 3, 9), period_end=date(2026, 3, 1), value=1.0, place_code="FR", **base),
            S.raw_frame(pl.DataFrame({"x": [1]}), period_start=date(2026, 3, 1), period_end=date(2026, 3, 7), value=float("nan"),
                        value_text="x", place_code="FR", **base),
            S.raw_frame(pl.DataFrame({"x": [1]}), period_start=date(2026, 3, 8), period_end=date(2026, 3, 14), place_code="FR", **base),
            # unknown category for a level indicator; cumulative decrease
            S.raw_frame(pl.DataFrame({"x": [1]}), indicator_id="rt_trend", pathogen_id="flu", place_scheme="fips", place_code="25",
                        period_start=date(2026, 1, 1), period_end=date(2026, 1, 1), value_text="Exploding"),
            S.raw_frame(pl.DataFrame({"v": [5.0, 4.0]}), indicator_id="cases_cumulative", pathogen_id="ebola.bdbv", place_scheme="iso2",
                        place_code="CD", period_start=pl.Series([date(2026, 1, 1), date(2026, 1, 2)]),
                        period_end=pl.Series([date(2026, 1, 1), date(2026, 1, 2)]), value=pl.col("v"), strata="b=2;a=1"),
        ])
        self.put("test_src", "fp1", Batch(source=_src(), obs=rows))
        m = self.store.build()
        h = m["sources"]["test_src"]
        self.assertTrue(h["ok"], h)
        self.assertEqual((h["held_rows"], h["bad_period_rows"], h["duplicate_rows"], h["empty_rows"]), (2, 1, 1, 1))
        for flag in ("out_of_range", "num_gt_den", "small_n", "nonfinite", "unknown_category", "cum_decrease"):
            self.assertIn(flag, h["flags"], flag)
        o = self.obs("test_src")
        fr = o.filter(pl.col("series_key") == "test_src|lab_positivity|flu|FR|")
        self.assertEqual(fr.filter(pl.col("period_end") == date(2026, 2, 20))["value"].item(), 11.0)
        self.assertEqual(o.filter(pl.col("indicator_id") == "cases_cumulative")["strata"].unique().to_list(), ["a=1;b=2"])
        held = self.store.snapshot().held()
        self.assertEqual(held.row(0, named=True)["place_code"], "ZZ")
        self.assertEqual(set(o["updated_v"].unique()), {1})

    def test_noop_rebuild_and_incremental_versions(self):
        a = Batch(source=_src("a"), obs=_weekly(10, indicator_id="hosp_admissions", pathogen_id="flu", place_scheme="fips", place_code=pl.lit("25")))
        b = Batch(source=_src("b"), obs=_weekly(10, indicator_id="hosp_admissions", pathogen_id="rsv", place_scheme="fips", place_code=pl.lit("25")))
        self.put("a", "a1", a)
        self.put("b", "b1", b)
        self.assertEqual(self.store.build()["version"], 1)
        self.assertEqual(self.store.build()["version"], 1)  # nothing changed: no new snapshot
        self.assertEqual(sorted(self.ad.built), ["a", "b"])

        # Change one week of source a: only a is rebuilt; b's file is carried forward untouched.
        a2 = Batch(source=_src("a"), obs=_weekly(11, value=lambda i: 99.0 if i == 4 else float(i), indicator_id="hosp_admissions",
                                                pathogen_id="flu", place_scheme="fips", place_code=pl.lit("25")))
        self.put("a", "a2", a2)
        m = self.store.build()
        self.assertEqual(m["version"], 2)
        self.assertEqual(sorted(self.ad.built), ["a", "a", "b"])
        s1, s2 = self.tmp / "indicators/snapshots/v000001", self.tmp / "indicators/snapshots/v000002"
        if os.name == "posix":
            self.assertEqual((s1 / "obs/b.parquet").stat().st_ino, (s2 / "obs/b.parquet").stat().st_ino)
        o = self.obs("a").sort("period_end")
        self.assertEqual(o.filter(pl.col("updated_v") == 2).height, 2)  # the changed week and the new one
        self.assertEqual(o.filter(pl.col("updated_v") == 1).height, 9)
        ch = self.store.changes_since(1)
        self.assertEqual(ch.select("source_id", "change", "rows").rows(), [("a", "changed", 2)])

        # Source b disappears from its (healthy) adapter: removed, logged.
        del self.ad.batches["b"]
        m = self.store.build()
        self.assertNotIn("b", m["sources"])
        self.assertIn(("b", "source_removed"), self.store.changes_since(2).select("source_id", "change").rows())

    def test_rejected_batches_keep_previous_data(self):
        good = _weekly(300, indicator_id="hosp_admissions", pathogen_id="flu", place_scheme="fips", place_code=pl.lit("25"))
        self.put("a", "a1", Batch(source=_src("a"), obs=good))
        self.store.build()
        # unknown indicator: rejected, previous rows kept, reason recorded
        bad = good.with_columns(pl.lit("made_up").alias("indicator_id"))
        self.put("a", "a2", Batch(source=_src("a"), obs=bad))
        m = self.store.build()
        self.assertFalse(m["sources"]["a"]["ok"])
        self.assertIn("unknown indicators", m["sources"]["a"]["error"])
        self.assertEqual(self.obs("a").height, 300)
        v = m["version"]
        # the same failing inputs are not retried every cycle
        self.assertEqual(self.store.build()["version"], v)
        # a sharp unexplained shrink is rejected too
        self.put("a", "a3", Batch(source=_src("a"), obs=good.head(20)))
        m = self.store.build()
        self.assertIn("previously 300", m["sources"]["a"]["error"])
        self.assertEqual(self.obs("a").height, 300)
        # an exception in the adapter's build is contained
        self.put("a", "a4", RuntimeError("parse error"))
        m = self.store.build()
        self.assertIn("parse error", m["sources"]["a"]["error"])
        self.assertEqual(self.obs("a").height, 300)
        # recovery: good inputs again
        self.put("a", "a5", Batch(source=_src("a"), obs=good.head(299)))
        m = self.store.build()
        self.assertTrue(m["sources"]["a"]["ok"])
        self.assertIsNone(m["sources"]["a"]["error"])

    def test_review_regressions_in_the_build(self):
        # rows whose pathogen the adapter couldn't map are counted and dropped; the rest of the source still lands
        raw = _weekly(4, indicator_id="cases", pathogen_id="dengue", place_scheme="iso2", place_code=pl.lit("BR"))
        raw = raw.with_columns(pl.when(pl.col("period_end") == pl.col("period_end").max()).then(None)
                               .otherwise(pl.col("pathogen_id")).alias("pathogen_id"))
        self.put("a", "a1", Batch(source=_src("a"), obs=raw))
        m = self.store.build()
        self.assertTrue(m["sources"]["a"]["ok"])
        self.assertEqual(m["sources"]["a"]["unmapped_rows"], 1)
        self.assertEqual(self.obs("a").height, 3)
        # a series that only lost rows is still logged as changed
        self.put("a", "a2", Batch(source=_src("a"), obs=raw.head(2)))
        v = self.store.build()["version"]
        self.assertEqual(self.store.changes_since(v - 1).select("change", "rows").rows(), [("changed", 1)])
        # a snapshot directory left by a crashed build doesn't block the next one
        (self.tmp / "indicators/snapshots" / f"v{v + 1:06d}").mkdir()
        self.put("a", "a3", Batch(source=_src("a"), obs=raw.head(3)))
        m = self.store.build()
        self.assertEqual(m["version"], v + 2)
        self.assertEqual(self.store.current_version(), v + 2)

    def test_a_store_format_change_rebuilds_everything(self):
        self.put("a", "a1", Batch(source=_src("a"), obs=_weekly(5, indicator_id="cases", pathogen_id="dengue", place_scheme="iso2", place_code=pl.lit("BR"))))
        self.store.build()
        with mock.patch.object(S, "STORE_SCHEMA_VERSION", S.STORE_SCHEMA_VERSION + 1):
            self.store.build()
        self.assertEqual(self.ad.built.count("a"), 2)

    def test_unexpected_errors_retry_rejections_wait(self):
        self.put("a", "a1", Batch(source=_src("a"), obs=_weekly(5, indicator_id="cases", pathogen_id="dengue", place_scheme="iso2", place_code=pl.lit("BR"))))
        self.store.build()
        self.put("a", "a2", RuntimeError("disk hiccup"))
        self.store.build()
        n = self.ad.built.count("a")
        self.store.build()
        self.assertEqual(self.ad.built.count("a"), n)  # not straight away
        from viz.core.indicators import store as store_mod
        with mock.patch.object(store_mod, "TRANSIENT_RETRY_S", -1):
            self.store.build()
            self.assertEqual(self.ad.built.count("a"), n + 1)  # but after the retry interval
            self.put("a", "a3", Batch(source=_src("a"), obs=_weekly(5, indicator_id="nope", pathogen_id="dengue", place_scheme="iso2", place_code=pl.lit("BR"))))
            self.store.build()
            self.store.build()
            self.assertEqual(self.ad.built.count("a"), n + 2)  # a rejection waits for new inputs

    def test_failed_or_absent_adapters_keep_their_sources(self):
        self.put("a", "a1", Batch(source=_src("a"), obs=_weekly(5, indicator_id="cases", pathogen_id="dengue", place_scheme="iso2", place_code=pl.lit("BR"))))
        self.store.build()
        self.ad.fail_plan = True
        m = self.store.build(force=True)
        self.assertIn("a", m["sources"])
        self.assertIn("fake", m["adapter_errors"])
        # a store opened without that adapter (another process, a misconfiguration) removes nothing
        m = IndicatorStore(self.tmp, []).build(force=True)
        self.assertIn("a", m["sources"])
        self.assertEqual(m["totals"]["series"], 1)

    def test_snapshots_are_pruned_and_readable(self):
        for i in range(KEEP_SNAPSHOTS + 2):
            self.put("a", f"a{i}", Batch(source=_src("a"), obs=_weekly(3 + i, indicator_id="cases", pathogen_id="dengue",
                                                                         place_scheme="iso2", place_code=pl.lit("BR"))))
            self.store.build()
        snaps = sorted(p.name for p in (self.tmp / "indicators/snapshots").glob("v*"))
        self.assertEqual(len(snaps), KEEP_SNAPSHOTS)
        snap = self.store.snapshot()
        self.assertEqual(snap.version, KEEP_SNAPSHOTS + 2)
        key = "a|cases|dengue|BR|"
        self.assertEqual(snap.observations([key]).height, 3 + KEEP_SNAPSHOTS + 1)
        self.assertEqual(snap.observations([key], start=date(2026, 1, 10), end=date(2026, 1, 17)).height, 2)
        self.assertEqual(snap.observations(["nope|x|y|z|"]).height, 0)

    def test_background_rebuild_coalesces(self):
        self.put("a", "a1", Batch(source=_src("a"), obs=_weekly(3, indicator_id="cases", pathogen_id="dengue", place_scheme="iso2", place_code=pl.lit("BR"))))
        for _ in range(5):
            self.store.request_rebuild()
        self.assertTrue(self.store.wait_idle(20))
        self.assertEqual(self.store.current_version(), 1)
        self.assertLessEqual(self.ad.built.count("a"), 2)


# ------------------------------------------------------------------------------------------ stats


class TestStats(unittest.TestCase):
    def _obs(self, raw, sid="s"):
        ix = reference_index()
        from viz.core.indicators.store import standardize
        obs, _, _ = standardize(Batch(source=_src(sid), obs=raw), ix, 1, None)
        return obs

    def test_change_semantics_follow_the_registry(self):
        pos = _weekly(8, value=lambda i: 10.0 + i, indicator_id="lab_positivity", pathogen_id="flu", place_scheme="iso2", place_code=pl.lit("FR"))
        cnt = _weekly(8, value=lambda i: 100.0 * (i + 1), indicator_id="hosp_admissions", pathogen_id="flu", place_scheme="fips", place_code=pl.lit("25"))
        st = series_stats(self._obs(pl.concat([pos, cnt]))).sort("indicator_id")
        h = st.filter(pl.col("indicator_id") == "hosp_admissions").row(0, named=True)
        p = st.filter(pl.col("indicator_id") == "lab_positivity").row(0, named=True)
        self.assertEqual((p["change_unit"], p["change_7"], p["change_28"]), ("pp", 1.0, 4.0))
        self.assertEqual(h["change_unit"], "pct")
        self.assertAlmostEqual(h["change_7"], (800 - 700) / 700 * 100)
        self.assertEqual((h["trend"], p["trend"]), ("rising", "rising"))
        self.assertEqual(p["cadence_days"], 7.0)
        self.assertEqual((p["y_lo"], p["y_hi"]), (0.0, 17.0))

    def test_daily_series_compare_by_date_and_gaps_give_no_reference(self):
        days = [date(2026, 3, 1) + timedelta(days=i) for i in range(30)]
        rt = S.raw_frame(pl.DataFrame({"d": days, "v": [1.0 + i * 0.01 for i in range(30)]}), indicator_id="rt", pathogen_id="flu",
                         place_scheme="fips", place_code="25", period_start=pl.col("d"), period_end=pl.col("d"), value=pl.col("v"))
        gap = S.raw_frame(pl.DataFrame({"d": [date(2026, 1, 3), date(2026, 3, 28)], "v": [1.0, 2.0]}), indicator_id="hosp_admissions",
                          pathogen_id="flu", place_scheme="fips", place_code="06", period_start=pl.col("d"), period_end=pl.col("d"), value=pl.col("v"))
        st = series_stats(self._obs(pl.concat([rt, gap])))
        r = st.filter(pl.col("indicator_id") == "rt").row(0, named=True)
        self.assertAlmostEqual(r["ref_7_value"], 1.22)  # the value exactly 7 days before 2026-03-30
        self.assertAlmostEqual(r["change_7"], 0.07)
        g = st.filter(pl.col("indicator_id") == "hosp_admissions").row(0, named=True)
        self.assertIsNone(g["ref_7_value"])  # 12 weeks back is too far to stand for "a week ago"
        self.assertEqual(g["trend"], "unknown")

    def test_a_flagged_latest_value_is_reported_not_used(self):
        raw = _weekly(10, value=lambda i: 900.0 if i == 9 else 10.0 + i, indicator_id="lab_positivity", pathogen_id="flu",
                      place_scheme="iso2", place_code=pl.lit("FR"))
        st = series_stats(self._obs(raw)).row(0, named=True)
        self.assertTrue(st["latest_flagged"])
        self.assertEqual(st["last_value"], 18.0)
        self.assertEqual(st["last_value_period"], st["last_period"] - timedelta(days=7))
        self.assertEqual(st["change_7"], 1.0)
        self.assertLessEqual(st["y_hi"], 100.0)

    def test_season_percentile_ignores_the_current_season(self):
        # weekly to 2026-01-03; last December is part of this season, not "an earlier year"
        n = 160
        raw = _weekly(n, start=date(2026, 1, 3) - timedelta(weeks=n - 1), value=lambda i: 50.0 if i == n - 1 else 60.0 if i >= n - 3 else 10.0,
                      indicator_id="hosp_admissions", pathogen_id="flu", place_scheme="fips", place_code=pl.lit("25"))
        st = series_stats(self._obs(raw)).row(0, named=True)
        self.assertEqual(st["pctile_season"], 100.0)  # the higher December weeks of this season don't count
        self.assertLess(st["pctile_hist"], 100.0)

    def test_history_and_season_percentiles(self):
        # three years of a weekly wave peaking each January; the last point is a record high
        start = date(2023, 1, 7)
        n = 160
        vals = [10.0 + 5.0 * ((i % 52) < 6) for i in range(n - 1)] + [100.0]
        raw = _weekly(n, start=start, value=lambda i: vals[i], indicator_id="hosp_admissions", pathogen_id="flu",
                      place_scheme="fips", place_code=pl.lit("25"))
        st = series_stats(self._obs(raw)).row(0, named=True)
        self.assertEqual(st["pctile_hist"], 100.0)
        self.assertGreater(st["z_hist"], 10)
        self.assertGreaterEqual(st["season_n"], 3)
        self.assertEqual(st["pctile_season"], 100.0)
        self.assertEqual((st["max_52w"], st["days_since_max_52w"]), (100.0, 0))


# ----------------------------------------------------------------------------------------- search


class TestSearch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ix = reference_index()
        from viz.core.indicators.store import standardize
        frames = []
        for sid, ind, pid, scheme, code, strata in (
            ("cdc_nhsn", "hosp_admissions", "flu", "fips", "25", ""),
            ("hub:flusight", "hosp_admissions", "flu", "fips", "25", ""),
            ("cdc_nwss", "wastewater_level", "covid19", "fips", "25", ""),
            ("cdc_nwss", "wastewater_level", "covid19", "fips", "23", ""),
            ("who_flunet", "lab_positivity", "flu", "iso2", "FR", ""),
            ("ukhsa_resp", "lab_positivity", "covid19", "iso3166_2", "GB-ENG", "smoothing=7d_rolling"),
        ):
            obs, _, _ = standardize(Batch(source=_src(sid), obs=_weekly(6, start=date.today() - timedelta(weeks=6),
                                                                             indicator_id=ind, pathogen_id=pid, place_scheme=scheme,
                                                                             place_code=pl.lit(code), strata=strata)), ix, 1, None)
            frames.append(obs)
        series = series_stats(pl.concat(frames))
        cls.records = build_records(series, ix.frame(), R.registry_snapshot([_src("hub:flusight")]))
        cls.index = EntityIndex(cls.records)

    def titles(self, q, **kw):
        return [(h.type, h.title) for h in self.index.search(q, **kw)]

    def test_exact_and_typo_place_names_rank_the_place_first(self):
        self.assertEqual(self.titles("massachusetts")[0], ("place", "Massachusetts"))
        self.assertEqual(self.titles("massachusets")[0], ("place", "Massachusetts"))
        self.assertEqual(self.titles("germny")[0], ("place", "Germany"))

    def test_words_combine_across_components(self):
        self.assertEqual(self.titles("covid wastewater ma")[0], ("series", "COVID-19 wastewater viral activity, Massachusetts"))
        self.assertEqual(self.titles("covid wastewater ma ")[0], ("series", "COVID-19 wastewater viral activity, Massachusetts"))
        self.assertEqual(self.titles("flu hosp mass")[0], ("series", "Influenza hospital admissions, Massachusetts"))
        self.assertEqual(self.titles("england covid", types=["series"]), [("series", "COVID-19 test positivity, England (7-day average)")])
        self.assertEqual(self.titles("bird flu")[0], ("pathogen", "Avian influenza A(H5)"))
        self.assertEqual(self.titles("zzzz"), [])

    def test_a_whole_alias_in_the_query_beats_shared_words(self):
        self.assertEqual(self.titles("valley fever")[0], ("pathogen", "Coccidioidomycosis"))
        self.assertEqual(self.titles("rift valley fever")[0], ("pathogen", "Rift Valley fever"))
        pieces = self.titles("valley fever arizona", types=["pathogen", "place"])
        self.assertEqual(pieces[0], ("pathogen", "Coccidioidomycosis"))
        self.assertIn(("place", "Arizona"), pieces[:3])

    def test_a_place_without_that_data_still_yields_its_pieces(self):
        hits = self.titles("catalonia flu")
        self.assertIn(("place", "Catalonia"), hits[:3])
        self.assertIn(("pathogen", "Influenza"), hits[:3])
        self.assertFalse(any(t == "series" for t, _ in hits))  # flu elsewhere is not an answer
        self.assertEqual(self.titles("zzzz qqqq"), [])

    def test_same_series_from_several_sources_collapses(self):
        hits = [h for h in self.index.search("influenza hospital admissions massachusetts") if h.type == "series"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].also, 1)

    def test_records_carry_versioned_text_for_later_embedding(self):
        r = self.records.filter(pl.col("type") == "series").row(0, named=True)
        self.assertEqual(r["text_version"], 1)
        self.assertEqual(len(r["text_hash"]), 20)
        self.assertTrue(r["text"].startswith("Series: "))
        self.assertIn("US", r["place_ancestors"])
        again = build_records(series_stats(pl.DataFrame(schema=S.OBS_SCHEMA)), reference_index().frame(), R.registry_snapshot())
        self.assertEqual(again.filter(pl.col("type") == "series").height, 0)


# --------------------------------------------------------------------------- adapters, API, server


class TestAdaptersAndApi(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="viz_indicators_int_"))
        self.data_dir = self.tmp / "data"
        self.data_dir.mkdir(parents=True)
        self.feeds = BriefingFeedStore(self.data_dir, fetcher=_fixture_router())
        self.feeds.refresh_sync(force=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_every_briefing_feed_maps_cleanly(self):
        store = IndicatorStore(self.data_dir, [FeedAdapter(self.feeds)])
        self.assertEqual(api.handle(store, "series", {})[1], 503)  # before the first build
        store.wait_idle(20)
        m = store.build()
        for sid, meta in m["sources"].items():
            self.assertTrue(meta["ok"], (sid, meta.get("error")))
        self.assertEqual(m["sources"]["who_don"]["docs"], store.snapshot().documents().height)
        self.assertGreater(m["sources"]["who_don"]["docs"], 0)
        snap = store.snapshot()
        nl = snap.observations(["who_flunet|lab_positivity|flu|NL|"])
        latest = nl.sort("period_end").row(-1, named=True)
        self.assertEqual((latest["num"], latest["den"]), (22.0, 68.0))  # only reports with a tested denominator
        self.assertAlmostEqual(latest["value"], 22 / 68 * 100)
        nwss = snap.series.filter(pl.col("series_key") == "cdc_nwss|wastewater_level|flu|US|").row(0, named=True)
        self.assertEqual(nwss["last_value"], 3.10)
        # who_flunet reports England as XE: it lands on GB-ENG, nothing is held
        self.assertEqual(snap.held().filter(pl.col("source_id") == "who_flunet").height, 0)

    def test_new_sources_map(self):
        store = IndicatorStore(self.data_dir, [FeedAdapter(self.feeds)])
        m = store.build()
        for sid in ("who_fluid", "who_dengue", "rki_resp"):
            self.assertTrue(m["sources"][sid]["ok"], (sid, m["sources"][sid].get("error")))
            self.assertEqual(m["sources"][sid]["held_rows"], 0, sid)
        s = store.snapshot().series.select("series_key", "last_value", "last_text")
        val = dict(s.select("series_key", "last_value").iter_rows())
        txt = dict(s.select("series_key", "last_text").iter_rows())
        # FluID: rates per 100k from the population covered, shares from the denominator, WHO's levels as categories
        self.assertAlmostEqual(val["who_fluid|primary_care_rate|resp.ili|FR|"], 900 / 60_000_000 * 1e5)
        self.assertAlmostEqual(val["who_fluid|primary_care_rate|resp.ili|FR|age=0-4"], 200 / 3_000_000 * 1e5)
        self.assertAlmostEqual(val["who_fluid|inpatient_share|resp.sari|FR|"], 4.0)
        self.assertAlmostEqual(val["who_fluid|outpatient_visit_share|resp.ili|GB-ENG|"], 1.0)
        self.assertEqual(txt["who_fluid|resp_intensity|resp|FR|"], "High")
        self.assertEqual(txt["who_fluid|resp_trend|resp|FR|"], "Increasing")
        self.assertNotIn("who_fluid|geographic_spread|flu|FR|", txt)
        # dengue: weekly and monthly reports are separate series; a column a country never fills is left out
        self.assertEqual(val["who_dengue|cases|dengue|BR|"], 5642)
        self.assertAlmostEqual(val["who_dengue|case_rate|dengue|BR|"], 5642 / 213_000_000 * 1e5)
        self.assertEqual(val["who_dengue|deaths|dengue|BR|"], 2)
        self.assertEqual(val["who_dengue|cases|dengue|IN|cadence=month"], 4000)
        self.assertNotIn("who_dengue|deaths|dengue|IN|cadence=month", val)
        self.assertNotIn("who_dengue|case_rate|dengue|IN|cadence=month", val)  # no population
        # RKI: states by their ISO codes, with age groups
        self.assertAlmostEqual(val["rki_resp|case_rate|flu|DE-BY|"], 3.86)
        self.assertEqual(val["rki_resp|cases|flu|DE-BY|age=unknown"], 3)
        self.assertEqual(val["rki_resp|primary_care_rate|resp.ari|DE|"], 1450)
        hits = api.handle(store, "search", {"q": ["bavaria flu"]})[0]["results"]
        self.assertTrue(any("Bavaria" in h["title"] and h["type"] == "series" for h in hits), hits)

    def test_notifiable_diseases_measles_and_cities_map(self):
        store = IndicatorStore(self.data_dir, [FeedAdapter(self.feeds)])
        m = store.build()
        for sid in ("cdc_nndss", "who_measles", "infodengue_br"):
            self.assertTrue(m["sources"][sid]["ok"], (sid, m["sources"][sid].get("error")))
        self.assertEqual(m["sources"]["cdc_nndss"]["unmapped_rows"], 1)  # the unknown label is counted, not guessed
        self.assertEqual(m["sources"]["cdc_nndss"]["held_rows"], 0)
        val = dict(store.snapshot().series.select("series_key", "last_value").iter_rows())
        txt = dict(store.snapshot().series.select("series_key", "last_text").iter_rows())
        self.assertEqual(val["cdc_nndss|cases|pertussis|36|"], 15)  # New York State = "New York" + New York City
        self.assertEqual(val["cdc_nndss|cases|pertussis|36:nyc|"], 6)
        self.assertEqual(val["cdc_nndss|cases|pertussis|US|"], 410)
        self.assertEqual(val["cdc_nndss|cases|pertussis|78|"], 0)
        self.assertEqual(val["cdc_nndss|cases|measles|25|origin=indigenous"], 2)
        self.assertEqual(val["cdc_nndss|cases|measles|25|"], 2)  # imported + indigenous (no imported row that week)
        self.assertEqual(val["cdc_nndss|cases|hepatitis.b|13|case_status=confirmed;form=acute"], 3)
        ny = store.snapshot().observations(["cdc_nndss|cases|pertussis|36|"]).row(0, named=True)
        self.assertIn("derived", ny["flags"])
        self.assertEqual(val["who_measles|cases|measles|AF|"], 200)
        self.assertEqual(val["who_measles|cases|measles|AF|case_status=confirmed"], 80)
        self.assertNotIn("who_measles|cases|rubella|RO|", val)  # an empty cell is no report, not 0
        self.assertEqual(val["infodengue_br|cases|dengue|BR-SP:3509502|"], 428)
        self.assertEqual(val["infodengue_br|cases|dengue|BR-SP:3509502|method=nowcast"], 515)
        self.assertEqual(val["infodengue_br|rt|dengue|BR-SP:3509502|"], 1.15)
        self.assertNotIn("infodengue_br|rt|chikungunya|BR-SP:3509502|", val)  # Rt 0 means no estimate
        self.assertEqual(txt["infodengue_br|alert_level|dengue|BR-SP:3509502|"], "Red")
        places = store.snapshot().places
        city = places.filter(pl.col("place_key") == "BR-SP:3509502").row(0, named=True)
        self.assertEqual((city["name"], city["parent"], city["population"]), ("Campinas", "BR-SP", 1140066))
        hits = api.handle(store, "search", {"q": ["campinas dengue"]})[0]["results"]
        self.assertEqual(hits[0]["type"], "series")
        self.assertIn("Campinas", hits[0]["title"])

        # per 100k: counts divide by the place's population; a rate or a place without one is left alone
        keys = ["cdc_nndss|cases|pertussis|25|", "infodengue_br|rt|dengue|BR-SP:3509502|", "who_measles|cases|measles|AF|"]
        body, status = api.handle(store, "observations", {"series": keys, "per": ["100k"]})
        self.assertEqual(status, 200)
        ma = body["per_100k"]["cdc_nndss|cases|pertussis|25|"]
        self.assertEqual(ma["population_source"], "census")
        latest = body["series"]["cdc_nndss|cases|pertussis|25|"]["rows"][-1]
        self.assertAlmostEqual(latest[2], 12 / ma["population"] * 1e5, places=6)
        self.assertIn("infodengue_br|rt|dengue|BR-SP:3509502|", body["not_scaled"])
        self.assertEqual(api.handle(store, "observations", {"series": keys, "per": ["1m"]})[1], 400)

    def test_hospital_wastewater_gho_and_canada_map(self):
        store = IndicatorStore(self.data_dir, [FeedAdapter(self.feeds)])
        m = store.build()
        for sid in ("cdc_nhsn_hrd", "cdc_respnet", "cdc_ww_targeted", "who_gho", "phac_rvdss"):
            self.assertTrue(m["sources"][sid]["ok"], (sid, m["sources"][sid].get("error")))
            self.assertEqual(m["sources"][sid]["held_rows"], 0, sid)
        val = dict(store.snapshot().series.select("series_key", "last_value").iter_rows())
        self.assertEqual(val["cdc_nhsn_hrd|hosp_admissions|flu|25|"], 294)
        self.assertEqual(val["cdc_nhsn_hrd|hosp_admissions|flu|HHS:1|age=0-4"], 41)
        self.assertEqual(val["cdc_nhsn_hrd|icu_occupancy|covid19|US|"], 1200)
        self.assertEqual(val["cdc_nhsn_hrd|inpatient_bed_share|flu|25|"], 2.51)
        self.assertEqual(val["cdc_respnet|hosp_rate|flu|US|catchment=flusurv_net"], 2.4)  # observed, not age-adjusted
        self.assertEqual(val["cdc_respnet|hosp_rate|covid19|06|age=<1;catchment=covid_net"], 5.5)
        self.assertAlmostEqual(val["cdc_ww_targeted|wastewater_detection|measles|US|"], 100 / 3)
        self.assertEqual(val["cdc_ww_targeted|wastewater_detection|mpox|06|clade=i"], 100)
        ww = store.snapshot().observations(["cdc_ww_targeted|wastewater_detection|measles|48|"]).row(0, named=True)
        self.assertEqual((ww["num"], ww["den"]), (1, 2))
        self.assertIn("small_n", ww["flags"])  # two sites is too few to read as a share
        self.assertEqual(val["who_gho|cases|measles|NG|cadence=year"], 1000)
        for pid in ("pertussis", "diphtheria", "tetanus"):  # DTP3 is filed under each disease it covers
            self.assertEqual(val[f"who_gho|vaccination_coverage|{pid}|IN|vaccine=dtp3"], 93)
        tb = store.snapshot().observations(["who_gho|case_rate|tuberculosis|ZA|method=estimate"]).row(0, named=True)
        self.assertEqual((tb["lower"], tb["upper"], str(tb["period_start"]), str(tb["period_end"])),
                         (300, 570, "2024-01-01", "2024-12-31"))
        self.assertEqual(val["phac_rvdss|lab_positivity|covid19|CA-AB|"], 3)
        self.assertEqual(val["phac_rvdss|lab_detections|flu.a|CA:prairies|"], 900)
        self.assertEqual(val["phac_rvdss|lab_positivity|rsv|CA|"], 5)
        prairies = store.snapshot().places.filter(pl.col("place_key") == "CA:prairies").row(0, named=True)
        self.assertEqual((prairies["parent"], prairies["level"]), ("CA", "region"))
        titles = {h["series_key"]: h["title"] for h in api.handle(store, "search", {"q": ["covid icu"]})[0]["results"] if h.get("series_key")}
        self.assertEqual(titles.get("cdc_nhsn_hrd|icu_occupancy|covid19|US|"), "COVID-19 ICU patients, United States")
        hits = api.handle(store, "search", {"q": ["hospitalization rate children"]})[0]["results"]
        self.assertEqual(hits[0].get("series_key"), "cdc_respnet|hosp_rate|resp.covid_flu_rsv|US|age=0-17;catchment=resp_net")
        self.assertEqual(hits[0]["title"], "COVID-19, flu and RSV combined hospitalization rate, United States "
                                           "(children (0-17), RESP-NET catchment)")

    def test_covid_deaths_sentinelles_and_swiss_map(self):
        store = IndicatorStore(self.data_dir, [FeedAdapter(self.feeds)])
        m = store.build()
        for sid in ("who_covid", "nchs_deaths", "sentinelles_fr", "foph_ch"):
            self.assertTrue(m["sources"][sid]["ok"], (sid, m["sources"][sid].get("error")))
            self.assertEqual(m["sources"][sid]["held_rows"], 0, sid)
        snap = store.snapshot()
        val = dict(snap.series.select("series_key", "last_value").iter_rows())
        self.assertEqual(val["who_covid|cases|covid19|JP|"], 4500)
        self.assertEqual(val["who_covid|deaths|covid19|JP|"], 12)  # the week WHO has no deaths for is skipped, not 0
        self.assertEqual(val["nchs_deaths|deaths|covid19|36|"], 35)  # New York State = "New York" + New York City
        self.assertEqual(val["nchs_deaths|deaths|covid19|36:nyc|"], 15)
        self.assertNotIn("nchs_deaths|deaths|covid19|25|", val)  # suppressed
        self.assertEqual(val["nchs_deaths|deaths|all_causes|US|"], 40000)
        recent = snap.observations(["nchs_deaths|deaths|flu|25|"]).row(0, named=True)
        self.assertIn("partial", recent["flags"])  # death certificates for recent weeks are still arriving
        ny = snap.observations(["nchs_deaths|deaths|resp.pneumonia|36|"]).row(0, named=True)
        self.assertEqual(ny["flags"], ["derived"])  # September is settled, both parts present
        ili = snap.observations(["sentinelles_fr|primary_care_rate|resp.ili|FR|"]).row(0, named=True)
        self.assertEqual((ili["value"], ili["lower"], ili["upper"], str(ili["period_start"])), (317, 296, 338, "2026-11-30"))
        self.assertEqual(val["sentinelles_fr|primary_care_rate|varicella|FR-IDF|"], 120)  # an unchanged region keeps today's key
        alsace = snap.places.filter(pl.col("place_key") == "FR:old-42").row(0, named=True)
        self.assertEqual((alsace["name"], alsace["parent"]), ("Alsace", "FR-GES"))
        self.assertEqual(val["foph_ch|cases|flu|CH-ZH|"], 300)
        self.assertEqual(val["foph_ch|cases|flu.a|CH|"], 1000)
        self.assertEqual(val["foph_ch|cases|measles|CH:chfl|cadence=month"], 3)
        self.assertEqual(val["foph_ch|primary_care_rate|resp.ili|CH:sentinella-1|age=0-4"], 90.5)
        zh = snap.observations(["foph_ch|cases|flu|CH-ZH|"]).row(0, named=True)
        self.assertIn("partial", zh["flags"])
        hits = api.handle(store, "search", {"q": ["ili alsace"]})[0]["results"]  # ILI is a syndrome, not lab-confirmed flu
        self.assertEqual(hits[0].get("series_key"), "sentinelles_fr|primary_care_rate|resp.ili|FR:old-42|")
        hits = api.handle(store, "search", {"q": ["all cause deaths"]})[0]["results"]
        self.assertTrue(any(h.get("title") == "All-cause deaths, United States" for h in hits), [h["title"] for h in hits[:4]])

    def test_ukhsa_hong_kong_and_fluvax_map(self):
        store = IndicatorStore(self.data_dir, [FeedAdapter(self.feeds)])
        m = store.build()
        for sid in ("ukhsa_more", "chp_hk", "cdc_fluvax"):
            self.assertTrue(m["sources"][sid]["ok"], (sid, m["sources"][sid].get("error")))
            self.assertEqual(m["sources"][sid]["held_rows"], 0, sid)
        snap = store.snapshot()
        val = dict(snap.series.select("series_key", "last_value").iter_rows())
        self.assertEqual(val["ukhsa_more|lab_positivity|hmpv|GB-ENG|"], 6.1)
        self.assertEqual(val["ukhsa_more|hosp_rate|flu|GB-ENG:london|age=85+"], 30.0)  # "85+" beats UKHSA's duplicate "85"
        self.assertEqual(val["ukhsa_more|hosp_rate|flu|GB-ENG:london|age=0-4"], 1.1)
        london = snap.places.filter(pl.col("place_key") == "GB-ENG:london").row(0, named=True)
        self.assertEqual((london["name"], london["parent"]), ("London", "GB-ENG"))
        measles = snap.observations(["ukhsa_more|cases|measles|GB-ENG|"]).sort("period_start")
        self.assertEqual(measles["flags"].to_list(), [[], ["partial"]])  # still inside UKHSA's reporting-delay window
        deaths = snap.observations(["ukhsa_more|deaths|covid19|GB-ENG|"]).row(0, named=True)
        self.assertEqual((str(deaths["period_start"]), str(deaths["period_end"])), ("2026-11-21", "2026-11-27"))
        self.assertEqual(val["chp_hk|outpatient_visit_share|resp.ili|HK|setting=public_clinics"], 1.0)  # 10 per 1,000 -> 1%
        self.assertAlmostEqual(val["chp_hk|lab_positivity|flu.a.h1n1pdm09|HK|"], 5.03)
        self.assertAlmostEqual(val["chp_hk|hosp_rate|flu|HK|"], 3.49)  # per 10,000 -> per 100,000
        self.assertEqual(val["chp_hk|cases|flu|HK|age=65+;severity=severe"], 15)
        self.assertEqual(val["chp_hk|cases|rickettsiosis.scrub_typhus|HK|cadence=month"], 4)
        self.assertEqual(val["chp_hk|cases|rubella|HK|cadence=month;form=congenital"], 1)
        self.assertFalse(any(k.startswith("chp_hk|cases|food_poisoning") for k in val))  # outbreak counts are not people
        self.assertEqual(val["cdc_fluvax|vaccination_coverage|flu|25|vaccine=flu_seasonal"], 45.1)
        self.assertEqual(val["cdc_fluvax|vaccination_coverage|flu|25|age=18-49;vaccine=flu_seasonal"], 30.2)
        self.assertEqual(val["cdc_fluvax|vaccination_coverage|flu|36:nyc|vaccine=flu_seasonal"], 40.0)
        self.assertEqual(val["cdc_fluvax|vaccination_coverage|flu|HHS:1|age=65+;vaccine=flu_seasonal"], 70.5)
        self.assertNotIn("cdc_fluvax|vaccination_coverage|flu|36|vaccine=flu_seasonal", val)  # "rest of state" is not the state
        hits = api.handle(store, "search", {"q": ["scrub typhus hong kong"]})[0]["results"]
        self.assertEqual(hits[0].get("series_key"), "chp_hk|cases|rickettsiosis.scrub_typhus|HK|cadence=month")
        hits = api.handle(store, "search", {"q": ["flu admission rate london"]})[0]["results"]
        self.assertEqual(hits[0].get("series_key"), "ukhsa_more|hosp_rate|flu|GB-ENG:london|")

    def test_scotland_and_japan_map(self):
        store = IndicatorStore(self.data_dir, [FeedAdapter(self.feeds)])
        m = store.build()
        for sid in ("phs_scot", "jihs_idwr"):
            self.assertTrue(m["sources"][sid]["ok"], (sid, m["sources"][sid].get("error")))
            self.assertEqual(m["sources"][sid]["held_rows"], 0, sid)
        snap = store.snapshot()
        val = dict(snap.series.select("series_key", "last_value").iter_rows())
        self.assertEqual(val["phs_scot|cases|flu|GB-SCT:lothian|"], 300)
        self.assertEqual(val["phs_scot|case_rate|flu|GB-SCT:lothian|"], 32.1)
        self.assertEqual(val["phs_scot|hosp_admissions|rsv|GB-SCT|age=<1"], 25)
        self.assertEqual(val["phs_scot|lab_positivity|flu|GB-SCT|age=75+"], 6.3)
        self.assertEqual(val["phs_scot|icu_admissions|flu|GB-SCT|"], 46)
        self.assertEqual(val["phs_scot|hosp_occupancy|covid19|GB-SCT|"], 210)
        self.assertEqual(val["phs_scot|cases|mycoplasma|GB-SCT|"], 40)
        board = snap.places.filter(pl.col("place_key") == "GB-SCT:greater-glasgow-and-clyde").row(0, named=True)
        self.assertEqual((board["name"], board["parent"]), ("NHS Greater Glasgow and Clyde", "GB-SCT"))
        self.assertEqual(val["jihs_idwr|sentinel_rate|flu|JP-01|"], 30.93)
        self.assertEqual(val["jihs_idwr|sentinel_cases|hfmd|JP-13|"], 12)
        self.assertEqual(val["jihs_idwr|sentinel_rate|resp.ari|JP|"], 66.66)
        self.assertEqual(val["jihs_idwr|cases|sfts|JP|"], 3)
        self.assertFalse(any("|ebola|" in k and k.startswith("jihs_idwr") for k in val))  # never a case: no flat lines
        self.assertFalse(any("|herpangina|" in k and k.startswith("jihs_idwr") for k in val))
        self.assertTrue(snap.places.filter(pl.col("place_key").str.contains("_")).filter(
            pl.col("place_key").str.starts_with("GB-ENG")).is_empty())  # UKHSA regions reuse the place table's keys
        self.assertIn("ukhsa_more|lab_positivity|hmpv|GB-ENG|", val)
        hits = api.handle(store, "search", {"q": ["flu per sentinel hokkaido"]})[0]["results"]
        self.assertEqual(hits[0].get("series_key"), "jihs_idwr|sentinel_rate|flu|JP-01|")
        hits = api.handle(store, "search", {"q": ["flu lothian"]})[0]["results"]
        self.assertEqual(hits[0].get("series_key").split("|")[2], "flu")  # flu before its subtypes on a tie

    def test_gisaid_clades_stay_out_of_the_store(self):
        store = IndicatorStore(self.data_dir, [FeedAdapter(self.feeds)])
        store.build()
        snap = store.snapshot()
        clades = snap.series.filter(pl.col("indicator_id") == "clade_share")["pathogen_id"].unique().to_list()
        self.assertTrue(clades)
        self.assertEqual(clades, ["covid19"])  # influenza clades are GISAID-derived: briefing only, never the API
        self.assertEqual(R.SOURCE_BY_ID["nextstrain_clades"].redistribution, "restricted")

    def test_feed_refresh_paths_notify(self):
        fired = []
        done = threading.Event()
        self.feeds.on_refreshed.append(lambda: (fired.append(1), done.set()))
        self.feeds.on_refreshed.append(lambda: 1 / 0)  # a failing listener is logged, not raised
        self.feeds.refresh_sync(force=True)
        self.assertEqual(len(fired), 1)
        done.clear()
        self.assertTrue(self.feeds.start_refresh(force=True))
        self.assertTrue(done.wait(20))
        self.assertEqual(len(fired), 2)

    def test_api_endpoints(self):
        store = IndicatorStore(self.data_dir, [FeedAdapter(self.feeds)])
        store.build()
        self.assertEqual(api.handle(store, "search", {"q": ["   "]})[0]["results"], [])
        body, st = api.handle(store, "search", {"q": ["flu nl"]})
        self.assertEqual(st, 200)
        self.assertTrue(any("Netherlands" in r["title"] for r in body["results"]))
        body, st = api.handle(store, "series", {"within": ["WHO:EUR"], "pathogen": ["flu"], "indicator": ["lab_positivity"],
                                                "sort": ["last_value:desc"], "limit": ["5"]})
        self.assertEqual(st, 200)
        self.assertLessEqual(len(body["series"]), 5)
        vals = [r["last_value"] for r in body["series"]]
        self.assertEqual(vals, sorted(vals, reverse=True))
        self.assertTrue(all(r["pathogen_id"].startswith("flu") for r in body["series"]))
        self.assertIsInstance(body["series"][0]["last_period"], str)
        self.assertEqual(api.handle(store, "series", {"sort": ["drop table:asc"]})[1], 400)
        self.assertEqual(api.handle(store, "series", {"limit": ["many"]})[1], 400)
        key = body["series"][0]["series_key"]
        obs, st = api.handle(store, "observations", {"series": [key, "missing|a|b|c|"], "start": ["2026-01-01"]})
        self.assertEqual(st, 200)
        self.assertEqual(obs["missing"], ["missing|a|b|c|"])
        self.assertIn("period_end", obs["series"][key]["columns"])
        self.assertEqual(api.handle(store, "observations", {})[1], 400)
        self.assertEqual(api.handle(store, "observations", {"series": [f"k{i}" for i in range(api.MAX_SERIES + 1)]})[1], 400)
        self.assertEqual(api.handle(store, "places", {"within": ["HHS:1"]})[1], 200)
        self.assertEqual(api.handle(store, "registry", {})[0]["version"], 1)
        self.assertEqual(api.handle(store, "nope", {})[1], 404)
        self.assertEqual(api.handle(None, "status", {})[1], 404)
        self.assertEqual(api.handle(store, "status", {})[0]["totals"]["series"], store.snapshot().series.height)


class TestWorkspaceIntegration(unittest.TestCase):
    """The store as the app runs it: built by the workspace, refreshed after feeds, served over HTTP."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="viz_indicators_ws_"))
        self.data_dir = self.tmp / "data"
        self.data_dir.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_hub_truth_feeds_and_http(self):
        from viz.server import SandboxRequestHandler

        with mock.patch.dict(os.environ, {"VIZ_INDICATORS": "1"}):
            mgr = _build_us_and_eu_workspace(self.tmp, self.data_dir)
        self.assertIsNotNone(mgr.indicators)
        # the fixture workspace swaps in a fixture-backed feed store; keep the store's adapter pointed at it
        mgr.briefing_feeds = BriefingFeedStore(self.data_dir, fetcher=_fixture_router())
        mgr.briefings.feed_store = mgr.briefing_feeds
        for ad in mgr.indicators.adapters:
            if isinstance(ad, FeedAdapter):
                ad.feeds = mgr.briefing_feeds
        mgr.briefing_feeds.on_refreshed.append(lambda: mgr.indicators.request_rebuild(reason="test"))
        mgr.briefing_feeds.refresh_sync(force=True)  # the refresh hook starts a background build
        self.assertTrue(mgr.indicators.wait_idle(60))
        snap = mgr.indicators.snapshot()
        self.assertIsNotNone(snap)
        hub_sources = {s for s in snap.manifest["sources"] if s.startswith("hub:")}
        self.assertTrue(hub_sources, snap.manifest["sources"].keys())
        for sid in hub_sources:
            self.assertTrue(snap.manifest["sources"][sid]["ok"], snap.manifest["sources"][sid])
        links = snap.links()
        self.assertGreater(links.height, 0)
        self.assertTrue(set(links["truth_series_key"]) <= set(snap.series["series_key"]))
        # hub locations outside the reference table become places of their own, keyed as the catalog keys them
        boston = snap.places.filter(pl.col("place_key") == "us_flu_hub:boston-ma")
        self.assertEqual(boston.height, 1)
        self.assertEqual(boston["origin"].item(), "hub:us_flu_hub")

        class _H(SandboxRequestHandler):
            hub_manager = mgr

            def log_message(self, format, *args):
                return

        socketserver.ThreadingTCPServer.allow_reuse_address = True
        httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _H)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
            conn.request("GET", "/api/next/indicators/series?place=25&sort=series_key:asc")
            resp = conn.getresponse()
            body = json.loads(resp.read())
            self.assertEqual(resp.status, 200)
            self.assertTrue(body["series"])
            etag = resp.getheader("ETag")
            self.assertTrue(etag)
            hub_rows = [r for r in body["series"] if r["source_id"].startswith("hub:")]
            self.assertTrue(any(r.get("forecasts") for r in hub_rows))
            conn.request("GET", "/api/next/indicators/series?place=25&sort=series_key:asc", headers={"If-None-Match": etag})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 304)
            conn.request("GET", "/api/next/indicators/search?q=massachusetts")
            resp = conn.getresponse()
            self.assertEqual(json.loads(resp.read())["results"][0]["id"], "place:25")
            conn.request("GET", "/api/next/indicators/status")
            resp = conn.getresponse()
            self.assertEqual(json.loads(resp.read())["version"], snap.version)
            conn.close()
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
