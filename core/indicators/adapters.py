"""
Adapters: each maps one family of inputs onto the indicator store's raw schema.

An adapter only reads data the app already holds (briefing feed caches, bundled surveillance
files, hub truth), so a store build makes no network calls. `plan()` must be cheap: it returns
each source's input fingerprint, and the store calls `build` only for sources whose fingerprint
changed. Bump ADAPTER_VERSION when a mapping changes, so every source is rebuilt once.

Adding a source is: map its columns with schema.raw_frame onto registry indicators and pathogens,
name its places in any scheme places.PlaceIndex.resolve knows, and return a Batch. Nothing else in
the store, statistics or search changes.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import polars as pl

from viz.core.indicators import schema as S
from viz.core.indicators._nndss_labels import NNDSS_LABELS
from viz.core.indicators.places import Place, level_for, reference_index
from viz.core.indicators.registry import CATALOG_PATHOGENS, CONCEPT_MAP, INDICATOR_BY_ID, SOURCE_BY_ID, Source
from viz.core.indicators.store import Batch, Plan

logger = logging.getLogger(__name__)

ADAPTER_VERSION = 9  # 3: NWSS wval; FluID, WHO dengue, RKI. 4: dengue case_status strata; NNDSS, WHO measles, InfoDengue.
# 5: NHSN HRD, RESP-NET, targeted wastewater, WHO GHO, PHAC RVDSS. 6: WHO COVID-19, NCHS deaths, Sentinelles, FOPH.
# 7: UKHSA (England and regions), Hong Kong CHP, FluVaxView.
# 8: Public Health Scotland, Japan IDWR; UKHSA regions use the place table's keys.
# 9: GISAID-based Nextstrain clades (influenza) stay out of the store
_PATHOGEN_TEXT = {"covid-19": "covid19", "covid": "covid19", "influenza": "flu", "flu": "flu", "rsv": "rsv", "syndromic": "resp"}
_NEXTSTRAIN_SUBTYPE = {"A(H3N2)": "flu.a.h3n2", "A(H1N1)pdm09": "flu.a.h1n1pdm09", "SARS-CoV-2": "covid19"}


def _fp(*parts: Any) -> str:
    return hashlib.sha256(json.dumps([ADAPTER_VERSION, *parts], default=str, sort_keys=True).encode()).hexdigest()[:24]


def _pathogen(col: str) -> pl.Expr:
    return pl.col(col).str.to_lowercase().replace_strict(_PATHOGEN_TEXT, default=None)


def _week(end_col: str) -> Tuple[pl.Expr, pl.Expr]:
    end = S.to_date(end_col)
    return end - timedelta(days=6), end


# --------------------------------------------------------------------------------- briefing feeds


def _feed_cdc_nwss(df: pl.DataFrame) -> pl.DataFrame:
    start, end = _week("week_end")
    return S.raw_frame(df, indicator_id="wastewater_level", pathogen_id=_pathogen("pathogen"), place_scheme="fips",
                       place_code=pl.col("location_id"), period_start=start, period_end=end, value=pl.col("wval"),
                       den=pl.col("sites"),
                       flags=pl.when(pl.col("is_national_agg").fill_null(False)).then(S.flags_of("derived")).otherwise(S.flags_of()))


def _feed_cdc_cfa_rt(df: pl.DataFrame) -> pl.DataFrame:
    d = S.to_date("date")
    base = dict(pathogen_id=_pathogen("pathogen"), place_scheme="fips", place_code=pl.col("location_id"), period_start=d,
                period_end=d, as_of=S.to_date("as_of"))
    return pl.concat([
        S.raw_frame(df, indicator_id="rt", value=pl.col("median"), lower=pl.col("lower"), upper=pl.col("upper"), **base),
        S.raw_frame(df, indicator_id="p_growing", value=pl.col("p_growing") * 100.0, **base),
        S.raw_frame(df.filter(pl.col("category").is_not_null()), indicator_id="rt_trend", value_text=pl.col("category"), **base),
    ])


def _feed_cdc_nssp_ed(df: pl.DataFrame) -> pl.DataFrame:
    start, end = _week("week_end")
    return S.raw_frame(df, indicator_id="ed_visit_share", pathogen_id=_pathogen("pathogen"), place_scheme="fips",
                       place_code=pl.col("location_id"), period_start=start, period_end=end, value=pl.col("percent_visits"))


def _feed_cdc_nrevss(df: pl.DataFrame) -> pl.DataFrame:
    start, end = _week("week_end")
    return S.raw_frame(df, indicator_id="lab_positivity", pathogen_id=_pathogen("pathogen"), place_scheme="fips",
                       place_code=pl.col("location_id"), period_start=start, period_end=end, value=pl.col("percent_positivity"))


def _feed_delphi_fluview(df: pl.DataFrame) -> pl.DataFrame:
    start, end = _week("week_end")
    base = dict(place_scheme="hhs", place_code=pl.col("region"), strata="setting=clinical_lab", period_start=start, period_end=end,
                as_of=S.to_date("release_date"))
    return pl.concat([
        S.raw_frame(df, indicator_id="lab_positivity", pathogen_id="flu", value=pl.col("percent_positive"),
                    num=pl.col("total_a") + pl.col("total_b"), den=pl.col("total_specimens"), **base),
        S.raw_frame(df, indicator_id="lab_detections", pathogen_id="flu.a", value=pl.col("total_a"), **base),
        S.raw_frame(df, indicator_id="lab_detections", pathogen_id="flu.b", value=pl.col("total_b"), **base),
    ])


def _feed_who_flunet(df: pl.DataFrame) -> pl.DataFrame:
    ws = S.to_date("week_start")
    base = dict(place_scheme="iso2", place_code=pl.col("location_id"), period_start=ws, period_end=ws + timedelta(days=6))

    def pos(num: str, den: str, pathogen: str) -> pl.DataFrame:
        sub = df.filter(pl.col(den) > 0)
        return S.raw_frame(sub, indicator_id="lab_positivity", pathogen_id=pathogen, num=pl.col(num), den=pl.col(den),
                           value=pl.col(num) / pl.col(den) * 100.0, **base)

    frames = [pos("flu_pos_num", "flu_pos_den", "flu"), pos("rsv_pos_num", "rsv_pos_den", "rsv")]
    for col, pid in (("ah1n1pdm09", "flu.a.h1n1pdm09"), ("ah3n2", "flu.a.h3n2"), ("a_unsubtyped", "flu.a.unsubtyped"),
                     ("inf_a", "flu.a"), ("inf_b", "flu.b"), ("inf_all", "flu"), ("rsv", "rsv")):
        frames.append(S.raw_frame(df.filter(pl.col(col).is_not_null()), indicator_id="lab_detections", pathogen_id=pid,
                                  value=pl.col(col), **base))
    return pl.concat(frames)


def _feed_ukhsa_resp(df: pl.DataFrame) -> pl.DataFrame:
    end = S.to_date("week_end")
    daily = pl.col("metric").str.contains("7DayRolling")
    return S.raw_frame(df, indicator_id="lab_positivity", pathogen_id=_pathogen("pathogen"), place_scheme="iso3166_2",
                       place_code=pl.col("location_id"),
                       # a 7-day rolling value stands for the 7 days ending on its date
                       period_start=end - timedelta(days=6), period_end=end, value=pl.col("value"),
                       strata=pl.when(daily).then(pl.lit("smoothing=7d_rolling")).otherwise(pl.lit("")))


def _feed_ecdc_erviss(df: pl.DataFrame) -> pl.DataFrame:
    start, end = _week("week_end")
    ind = pl.col("indicator")
    return S.raw_frame(
        df.filter(ind.is_in(["sentinel_positivity", "ili_rate", "ari_rate", "sari_rate"])),
        indicator_id=ind.replace_strict({"sentinel_positivity": "lab_positivity", "ili_rate": "primary_care_rate",
                                         "ari_rate": "primary_care_rate", "sari_rate": "hosp_rate"}),
        pathogen_id=pl.when(ind == "ili_rate").then(pl.lit("resp.ili")).when(ind == "ari_rate").then(pl.lit("resp.ari"))
        .when(ind == "sari_rate").then(pl.lit("resp.sari")).otherwise(_pathogen("pathogen")),
        place_scheme="iso2", place_code=pl.col("location_id"), period_start=start, period_end=end, value=pl.col("value"),
        strata=pl.when(ind == "sentinel_positivity").then(pl.lit("setting=sentinel_primary_care")).otherwise(pl.lit("")),
    )


def _feed_nextstrain_clades(df: pl.DataFrame) -> pl.DataFrame:
    d = S.to_date("date")
    # only builds of open data: GISAID-based influenza clades may not be redistributed (see NEXTSTRAIN_OPEN_SUBTYPES)
    from viz.core.briefing_feeds import NEXTSTRAIN_OPEN_SUBTYPES

    keep = [s for s in _NEXTSTRAIN_SUBTYPE if s in NEXTSTRAIN_OPEN_SUBTYPES]
    return S.raw_frame(df.filter(pl.col("subtype").is_in(keep)), indicator_id="clade_share",
                       pathogen_id=pl.col("subtype").replace_strict(_NEXTSTRAIN_SUBTYPE), place_scheme="nextstrain",
                       place_code=pl.col("region"), strata=pl.lit("clade=") + pl.col("clade"), period_start=d, period_end=d,
                       value=pl.col("frequency") * 100.0)


def _feed_drc_ebola_ocha(df: pl.DataFrame) -> Tuple[pl.DataFrame, List[Place]]:
    d = S.to_date("date")
    nat = pl.col("location_level") == "0"
    ind = pl.col("measure").replace_strict({"cases": "cases_cumulative", "deaths": "deaths_cumulative", "contacts": "contacts_followed"},
                                           default=None)
    has_code = pl.col("location_code").fill_null("") != ""
    raw = S.raw_frame(
        df, indicator_id=ind, pathogen_id="ebola.bdbv",
        # health zones by OCHA p-code; a row with no p-code falls back to its name among this source's zones
        place_scheme=pl.when(nat).then(pl.lit("iso2")).when(has_code).then(pl.lit("key")).otherwise(pl.lit("name")),
        place_code=pl.when(nat).then(pl.lit("CD")).when(has_code).then(pl.lit("CD-HZ:") + pl.col("location_code"))
        .otherwise(pl.col("location_name")),
        place_within="CD",
        strata=pl.when(pl.col("classification").fill_null("") != "").then(pl.lit("case_def=") + pl.col("classification")).otherwise(pl.lit("")),
        period_start=d, period_end=d, value=pl.col("value"),
    ).filter(pl.col("indicator_id").is_not_null())
    zones = df.filter(~nat & (pl.col("location_code").fill_null("") != "")).select("location_code", "location_name").unique("location_code")
    places = [Place(key=f"CD-HZ:{c}", name=f"{n} health zone", level="subnational2", parent="CD", aliases=(n,),
                    origin="source:drc_ebola_ocha") for c, n in zones.iter_rows() if n]
    return raw, places


def _feed_bdbv_delays(df: pl.DataFrame) -> pl.DataFrame:
    start, end = _week("date")
    frames = []
    for q, col in (("p50", "median_days"), ("p75", "p75_days"), ("p90", "p90_days")):
        frames.append(S.raw_frame(df, indicator_id="report_delay", pathogen_id="ebola.bdbv",
                                  place_scheme=pl.when(pl.col("location_name") == "DRC").then(pl.lit("iso2")).otherwise(pl.lit("name")),
                                  place_code=pl.when(pl.col("location_name") == "DRC").then(pl.lit("CD")).otherwise(pl.col("location_name")),
                                  place_within="CD", strata=f"quantile={q}", period_start=start, period_end=end, value=pl.col(col),
                                  den=pl.col("n_cases"), as_of=S.to_date("as_of")))
    return pl.concat(frames)


def _feed_who_don(df: pl.DataFrame) -> pl.DataFrame:
    names = ("overview", "summary", "epidemiology", "assessment", "response", "advice")
    rows = []
    for r in df.iter_rows(named=True):
        secs = [{"name": n, "text": (r.get(n) or "").strip()} for n in names if (r.get(n) or "").strip()]
        rows.append({"doc_id": f"who_don:{r['don_id']}", "kind": "outbreak_news", "published": (r.get("date") or "")[:10] or None,
                     "title": r.get("title") or "", "url": r.get("url") or "", "place_keys": ["CD"], "pathogen_ids": ["ebola.bdbv"],
                     "sections": secs})
    docs = pl.DataFrame(rows, schema={"doc_id": pl.Utf8, "kind": pl.Utf8, "published": pl.Utf8, "title": pl.Utf8, "url": pl.Utf8,
                                      "place_keys": pl.List(pl.Utf8), "pathogen_ids": pl.List(pl.Utf8), "sections": pl.List(S.SECTION)})
    return docs.with_columns(S.to_date("published").alias("published"))


def _age_strata(extra: str = "") -> pl.Expr:
    """"age=0-4" for an age group (plus `extra` pairs), nothing extra for all ages."""
    tail = f";{extra}" if extra else ""
    return (pl.when(pl.col("age_group") == "all").then(pl.lit(extra))
            .otherwise(pl.lit("age=") + pl.col("age_group") + pl.lit(tail)))


# FluID's qualitative codes (0 = no information is null in the feed)
_FLUID_LEVELS = {
    "intensity": ("resp_intensity", "resp", ("Low or moderate", "High", "Very high")),
    "trend": ("resp_trend", "resp", ("Decreasing", "Unchanged", "Increasing")),
    "geospread": ("geographic_spread", "flu", ("No activity", "Localized", "Regional", "Widespread")),
    "impact": ("health_impact", "resp", ("Low", "Moderate", "Severe")),
}


def _feed_who_fluid(df: pl.DataFrame) -> pl.DataFrame:
    ws = S.to_date("week_start")
    base = dict(place_scheme="iso3", place_code=pl.col("country_code"), period_start=ws, period_end=ws + timedelta(days=6),
                strata=_age_strata())
    frames = []
    for syn, pid, den, share_ind, pop, rate_ind in (
        ("ili", "resp.ili", "ili_outpatients", "outpatient_visit_share", "ili_pop_cov", "primary_care_rate"),
        ("ari", "resp.ari", "ari_outpatients", "outpatient_visit_share", "ari_pop_cov", "primary_care_rate"),
        ("sari", "resp.sari", "sari_inpatients", "inpatient_share", "sari_pop_cov", "hosp_rate"),
    ):
        case = f"{syn}_case"
        has = df.filter(pl.col(case).is_not_null())
        frames.append(S.raw_frame(has, indicator_id="sentinel_cases", pathogen_id=pid, value=pl.col(case), **base))
        sub = has.filter(pl.col(den) > 0)
        frames.append(S.raw_frame(sub, indicator_id=share_ind, pathogen_id=pid, num=pl.col(case), den=pl.col(den),
                                  value=pl.col(case) / pl.col(den) * 100.0, **base))
        sub = has.filter(pl.col(pop) > 0)
        frames.append(S.raw_frame(sub, indicator_id=rate_ind, pathogen_id=pid, num=pl.col(case), den=pl.col(pop),
                                  value=pl.col(case) / pl.col(pop) * 100_000.0, **base))
    frames.append(S.raw_frame(df.filter(pl.col("sari_deaths").is_not_null()), indicator_id="deaths", pathogen_id="resp.sari",
                              value=pl.col("sari_deaths"), **base))
    total = df.filter(pl.col("age_group") == "all")
    for col, (ind, pid, cats) in _FLUID_LEVELS.items():
        sub = total.filter(pl.col(col).is_not_null())
        label = pl.col(col).replace_strict({i + 1: c for i, c in enumerate(cats)}, default=None, return_dtype=pl.Utf8)
        frames.append(S.raw_frame(sub, indicator_id=ind, pathogen_id=pid, value_text=label, **base))
    return pl.concat(frames)


def _feed_who_dengue(df: pl.DataFrame) -> pl.DataFrame:
    monthly = pl.col("cadence") == "month"

    def strata(extra: str = "") -> pl.Expr:
        tail = f";{extra}" if extra else ""
        return pl.when(monthly).then(pl.lit("cadence=month" + tail)).otherwise(pl.lit(extra))

    base = dict(pathogen_id="dengue", place_scheme="iso3", place_code=pl.col("country_code"),
                period_start=S.to_date("period_start"), period_end=S.to_date("period_end"))
    cases = df.filter(pl.col("cases").is_not_null())
    frames = [
        S.raw_frame(cases, indicator_id="cases", value=pl.col("cases"), strata=strata(), **base),
        S.raw_frame(cases.filter(pl.col("population") > 0), indicator_id="case_rate", num=pl.col("cases"), den=pl.col("population"),
                    value=pl.col("cases") / pl.col("population") * 100_000.0, strata=strata(), **base),
    ]
    # Confirmed, severe and death columns are 0 for countries that do not report them: keep a column only for
    # countries where it is ever positive, so "0 deaths" means reported zero, not "not collected".
    for col, ind, extra in (("confirmed_cases", "cases", "case_status=confirmed"), ("severe_cases", "cases", "severity=severe"),
                            ("deaths", "deaths", "")):
        reporting = df.group_by("country_code").agg((pl.col(col) > 0).any().alias("_r")).filter(pl.col("_r"))["country_code"]
        sub = df.filter(pl.col("country_code").is_in(reporting.implode()) & pl.col(col).is_not_null())
        frames.append(S.raw_frame(sub, indicator_id=ind, value=pl.col(col), strata=strata(extra), **base))
    return pl.concat(frames)


# Germany's states by their official key (AGS); RKI uses "00" for the whole country.
_DE_AGS = {"00": "DE", "01": "DE-SH", "02": "DE-HH", "03": "DE-NI", "04": "DE-HB", "05": "DE-NW", "06": "DE-HE", "07": "DE-RP",
           "08": "DE-BW", "09": "DE-BY", "10": "DE-SL", "11": "DE-BE", "12": "DE-BB", "13": "DE-MV", "14": "DE-SN", "15": "DE-ST",
           "16": "DE-TH"}


def _feed_rki_resp(df: pl.DataFrame) -> pl.DataFrame:
    ws = S.to_date("week_start")
    base = dict(place_scheme="key", place_code=pl.col("region_id").replace_strict(_DE_AGS, default=None, return_dtype=pl.Utf8),
                period_start=ws, period_end=ws + timedelta(days=6), strata=_age_strata())
    frames = []
    for dataset, pid in (("flu_cases", "flu"), ("rsv_cases", "rsv")):
        d = df.filter(pl.col("dataset") == dataset)
        frames.append(S.raw_frame(d.filter(pl.col("cases").is_not_null()), indicator_id="cases", pathogen_id=pid,
                                  value=pl.col("cases"), **base))
        frames.append(S.raw_frame(d.filter(pl.col("rate").is_not_null()), indicator_id="case_rate", pathogen_id=pid,
                                  value=pl.col("rate"), **base))
    are = df.filter((pl.col("dataset") == "are_consultations") & pl.col("rate").is_not_null())
    frames.append(S.raw_frame(are, indicator_id="primary_care_rate", pathogen_id="resp.ari", value=pl.col("rate"), **base))
    return pl.concat(frames)


_NYC_KEY = "36:nyc"


def _feed_cdc_nndss(df: pl.DataFrame) -> Tuple[pl.DataFrame, List[Place]]:
    lut = pl.DataFrame({"label": list(NNDSS_LABELS), "pathogen_id": [v[0] for v in NNDSS_LABELS.values()],
                        "strata": [v[1] for v in NNDSS_LABELS.values()], "indicator_id": [v[2] for v in NNDSS_LABELS.values()]})
    # an unknown label keeps a null pathogen, so the store counts it as unmapped instead of dropping it unseen
    d = df.join(lut, on="label", how="left").with_columns(pl.col("location").str.to_uppercase().alias("loc"))
    # NNDSS reports New York State without New York City ("New York" + "New York City" = the state)
    ny = (d.filter(pl.col("loc").is_in(["NEW YORK", "NEW YORK CITY"]))
          .group_by(["label", "pathogen_id", "strata", "indicator_id", "week_start"])
          .agg(pl.col("cases").sum(), pl.len().alias("_parts"))
          .with_columns(pl.lit("NEW YORK STATE").alias("loc")))
    rest = d.filter(pl.col("loc") != "NEW YORK")
    ws = S.to_date("week_start")
    place = (pl.when(pl.col("loc") == "U.S. RESIDENTS").then(pl.lit("US"))
             .when(pl.col("loc") == "NEW YORK CITY").then(pl.lit(_NYC_KEY))
             .otherwise(None))
    base = dict(indicator_id=pl.col("indicator_id"), pathogen_id=pl.col("pathogen_id"), strata=pl.col("strata"),
                period_start=ws, period_end=ws + timedelta(days=6), value=pl.col("cases"))
    frames = [
        S.raw_frame(rest.filter(place.is_not_null()), place_scheme="key", place_code=place, **base),
        S.raw_frame(rest.filter(place.is_null()), place_scheme="name", place_code=pl.col("location"), place_within="US", **base),
        S.raw_frame(ny, place_scheme="key", place_code=pl.lit("36"),
                    # a week where only one of the two parts was published is a partial state total
                    flags=pl.when(pl.col("_parts") == 2).then(S.flags_of("derived")).otherwise(S.flags_of("derived", "partial")),
                    **base),
    ]
    # Measles is published only split into imported and indigenous cases; their sum is the series people ask for
    ms = (d.filter(pl.col("label").is_in(["Measles, Imported", "Measles, Indigenous"]))
          .group_by(["location", "loc", "week_start"]).agg(pl.col("cases").sum(), pl.len().alias("_parts")))
    ny_ms = ms.filter(pl.col("loc").is_in(["NEW YORK", "NEW YORK CITY"])).group_by("week_start").agg(
        pl.col("cases").sum(), (pl.col("_parts").sum() == 4).alias("_full"))
    ms = ms.filter(pl.col("loc") != "NEW YORK")
    mbase = dict(indicator_id="cases", pathogen_id="measles", period_start=ws, period_end=ws + timedelta(days=6), value=pl.col("cases"))
    mflags = pl.when(pl.col("_parts") == 2).then(S.flags_of("derived")).otherwise(S.flags_of("derived", "partial"))
    frames += [
        S.raw_frame(ms.filter(place.is_not_null()), place_scheme="key", place_code=place, flags=mflags, **mbase),
        S.raw_frame(ms.filter(place.is_null()), place_scheme="name", place_code=pl.col("location"), place_within="US", flags=mflags, **mbase),
        S.raw_frame(ny_ms, place_scheme="key", place_code=pl.lit("36"),
                    flags=pl.when(pl.col("_full")).then(S.flags_of("derived")).otherwise(S.flags_of("derived", "partial")), **mbase),
    ]
    return pl.concat(frames), [_nyc_place("cdc_nndss")]


def _nyc_place(source_id: str) -> Place:
    """New York City, which NNDSS and NCHS report apart from New York State (the first source to name it keeps it)."""
    return Place(key=_NYC_KEY, name="New York City", level="subnational2", parent="36", aliases=("nyc", "new york city", "ny city"),
                 population=8_478_072, lat=40.71, lon=-74.01, origin=f"source:{source_id}")


def _feed_who_measles(df: pl.DataFrame) -> pl.DataFrame:
    ms = S.to_date("month_start")
    end = ms.dt.offset_by("1mo") - timedelta(days=1)
    base = dict(place_scheme="iso3", place_code=pl.col("country_code"), period_start=ms, period_end=end,
                # the month in progress is only partly reported
                flags=pl.when(end >= pl.lit(date.today())).then(S.flags_of("partial")).otherwise(S.flags_of()))
    frames = []
    for col, pid, strata in (("measles_total", "measles", ""), ("measles_lab_confirmed", "measles", "case_status=confirmed"),
                             ("measles_suspected", "measles", "case_status=suspected"), ("rubella_total", "rubella", ""),
                             ("rubella_lab_confirmed", "rubella", "case_status=confirmed")):
        frames.append(S.raw_frame(df.filter(pl.col(col).is_not_null()), indicator_id="cases", pathogen_id=pid, strata=strata,
                                  value=pl.col(col), **base))
    return pl.concat(frames)


_INFODENGUE_LEVELS = {1: "Green", 2: "Yellow", 3: "Orange", 4: "Red"}


def _feed_infodengue_br(df: pl.DataFrame) -> Tuple[pl.DataFrame, List[Place]]:
    ws = S.to_date("week_start")
    key = pl.lit("BR-") + pl.col("uf") + pl.lit(":") + pl.col("geocode")
    base = dict(pathogen_id=pl.col("disease"), place_scheme="key", place_code=key, period_start=ws, period_end=ws + timedelta(days=6))
    frames = [
        S.raw_frame(df.filter(pl.col("cases").is_not_null()), indicator_id="cases", value=pl.col("cases"), **base),
        S.raw_frame(df.filter(pl.col("cases_est").is_not_null()), indicator_id="cases", strata="method=nowcast", value=pl.col("cases_est"),
                    lower=pl.col("cases_est_min"), upper=pl.col("cases_est_max"), **base),
        # Rt 0 is InfoDengue's "no estimate" (no cases), not a reproduction number
        S.raw_frame(df.filter(pl.col("rt") > 0), indicator_id="rt", value=pl.col("rt"), **base),
        S.raw_frame(df.filter(pl.col("alert_level").is_in(list(_INFODENGUE_LEVELS))), indicator_id="alert_level",
                    value_text=pl.col("alert_level").replace_strict(_INFODENGUE_LEVELS, default=None, return_dtype=pl.Utf8), **base),
    ]
    cities = df.sort("week_start", descending=True).unique("geocode", keep="first")
    places = [Place(key=f"BR-{uf}:{code}", name=city, level="subnational2", parent=f"BR-{uf}", aliases=(f"{city} {uf}",),
                    population=pop, population_source="ibge" if pop else "", origin="source:infodengue_br", codes=(("ibge", code),))
              for code, city, uf, pop in cities.select("geocode", "city", "uf", "population").iter_rows() if uf]
    return pl.concat(frames), places


_HRD_METRICS = {"admissions": "hosp_admissions", "patients": "hosp_occupancy", "icu_patients": "icu_occupancy",
                "bed_share": "inpatient_bed_share"}


def _us_location(col: str) -> Tuple[pl.Expr, pl.Expr]:
    """NHSN's "USA" / "MA" / "Region 1" as (scheme, code)."""
    c = pl.col(col).str.strip_chars()
    region = c.str.starts_with("Region ")
    scheme = pl.when(region).then(pl.lit("hhs")).when(c == "USA").then(pl.lit("iso2")).otherwise(pl.lit("usps"))
    code = pl.when(region).then(c.str.replace("Region ", "", literal=True)).when(c == "USA").then(pl.lit("US")).otherwise(c)
    return scheme, code


def _feed_cdc_nhsn_hrd(df: pl.DataFrame) -> pl.DataFrame:
    start, end = _week("week_end")
    scheme, code = _us_location("location")
    return S.raw_frame(
        df.filter(pl.col("metric").is_in(list(_HRD_METRICS))),
        indicator_id=pl.col("metric").replace_strict(_HRD_METRICS, return_dtype=pl.Utf8),
        pathogen_id=pl.col("pathogen").replace({"covid19": "covid19", "flu": "flu", "rsv": "rsv"}),
        place_scheme=scheme, place_code=code, period_start=start, period_end=end, value=pl.col("value"),
        strata=pl.when(pl.col("age") == "all").then(pl.lit("")).otherwise(pl.lit("age=") + pl.col("age")),
    )


_RESPNET = {"COVID-NET": ("covid19", "covid_net"), "FluSurv-NET": ("flu", "flusurv_net"), "RSV-NET": ("rsv", "rsv_net"),
            "Combined": ("resp.covid_flu_rsv", "resp_net")}


def _feed_cdc_respnet(df: pl.DataFrame) -> pl.DataFrame:
    start, end = _week("week_end")
    d = df.filter(pl.col("network").is_in(list(_RESPNET)) & (pl.col("rate_type") == "observed"))
    catch = pl.lit("catchment=") + pl.col("network").replace_strict({k: v[1] for k, v in _RESPNET.items()}, return_dtype=pl.Utf8)
    overall = pl.col("location") == "Overall"
    return S.raw_frame(
        d, indicator_id="hosp_rate", pathogen_id=pl.col("network").replace_strict({k: v[0] for k, v in _RESPNET.items()},
                                                                                 return_dtype=pl.Utf8),
        # "Overall" is the whole multi-state catchment, shown at the national level as FluSurv-NET's truth data is
        place_scheme=pl.when(overall).then(pl.lit("iso2")).otherwise(pl.lit("name")),
        place_code=pl.when(overall).then(pl.lit("US")).otherwise(pl.col("location")),
        place_within=pl.when(overall).then(pl.lit(None, dtype=pl.Utf8)).otherwise(pl.lit("US")),
        period_start=start, period_end=end, value=pl.col("rate"),
        strata=pl.when(pl.col("age") == "all").then(catch).otherwise(catch + pl.lit(";age=") + pl.col("age")),
    )


def _feed_cdc_ww_targeted(df: pl.DataFrame) -> pl.DataFrame:
    ws = S.to_date("week_start")
    d = df.filter(pl.col("sites") > 0)
    return S.raw_frame(
        d, indicator_id="wastewater_detection", pathogen_id=pl.col("pathogen"), strata=pl.col("strata"),
        place_scheme=pl.when(pl.col("location") == "US").then(pl.lit("iso2")).otherwise(pl.lit("usps")), place_code=pl.col("location"),
        period_start=ws, period_end=ws + timedelta(days=6),
        value=pl.col("sites_detected") * 100.0 / pl.col("sites"), num=pl.col("sites_detected"), den=pl.col("sites"),
    )


def _feed_who_gho(df: pl.DataFrame) -> pl.DataFrame:
    from viz.core.briefing_feeds import GHO_INDICATORS

    rows = []
    for code, (pid, ind, strata) in GHO_INDICATORS.items():
        # DTP3 protects against all three; coverage is filed under each so any of them finds it
        pids = ("pertussis", "diphtheria", "tetanus") if strata == "vaccine=dtp3" else (pid,)
        counted = INDICATOR_BY_ID[ind].measure == "count"
        for p in pids:
            rows.append((code, p, ind, ";".join(x for x in (strata, "cadence=year" if counted else "") if x)))
    lut = pl.DataFrame(rows, schema={"code": pl.Utf8, "pathogen_id": pl.Utf8, "indicator_id": pl.Utf8, "strata": pl.Utf8}, orient="row")
    d = df.join(lut, on="code")
    year_start = pl.date(pl.col("year"), 1, 1)
    return S.raw_frame(
        d, indicator_id=pl.col("indicator_id"), pathogen_id=pl.col("pathogen_id"), strata=pl.col("strata"),
        place_scheme="iso3", place_code=pl.col("country_code"), period_start=year_start, period_end=pl.date(pl.col("year"), 12, 31),
        value=pl.col("value"), lower=pl.col("low"), upper=pl.col("high"),
    )


_RVDSS_VIRUS = {"ADV": "adenovirus", "EV/RV": "entero_rhino", "HCoV": "hcov", "HMPV": "hmpv", "HPIV": "hpiv", "Influenza": "flu",
                "Influenza A": "flu.a", "Influenza B": "flu.b", "RSV": "rsv", "SARS-CoV-2": "covid19"}
_RVDSS_REGIONS = {"Atlantic": "CA:atlantic", "Prairies": "CA:prairies", "Territories": "CA:territories"}


def _feed_phac_rvdss(df: pl.DataFrame) -> Tuple[pl.DataFrame, List[Place]]:
    start, end = _week("week_end")
    prov = pl.col("province")
    scheme = (pl.when(prov == "Canada").then(pl.lit("iso2")).when(prov.is_in(list(_RVDSS_REGIONS))).then(pl.lit("key"))
              .otherwise(pl.lit("name")))
    code = (pl.when(prov == "Canada").then(pl.lit("CA")).when(prov.is_in(list(_RVDSS_REGIONS)))
            .then(prov.replace_strict(_RVDSS_REGIONS, default=None, return_dtype=pl.Utf8)).otherwise(prov))
    base = dict(pathogen_id=pl.col("virus").replace_strict(_RVDSS_VIRUS, default=None, return_dtype=pl.Utf8), place_scheme=scheme,
                place_code=code, place_within=pl.when(scheme == "name").then(pl.lit("CA")).otherwise(pl.lit(None, dtype=pl.Utf8)),
                period_start=start, period_end=end)
    pos = df.filter((pl.col("tests") > 0) & pl.col("detections").is_not_null())
    raw = pl.concat([
        S.raw_frame(pos, indicator_id="lab_positivity", value=pl.col("detections") * 100.0 / pl.col("tests"),
                    num=pl.col("detections"), den=pl.col("tests"), **base),
        S.raw_frame(df.filter(pl.col("detections").is_not_null()), indicator_id="lab_detections", value=pl.col("detections"), **base),
    ])
    # PHAC's regions: Atlantic = NB, NS, PE, NL; Prairies = AB, SK, MB; Territories = YT, NT, NU
    places = [Place(key=key, name=f"{name} (Canada)", level="region", parent="CA", aliases=(f"{name} canada", f"canadian {name.lower()}"),
                    origin="source:phac_rvdss")
              for name, key in _RVDSS_REGIONS.items()]
    return raw, places


def _feed_who_covid(df: pl.DataFrame) -> pl.DataFrame:
    start, end = _week("week_end")
    base = dict(pathogen_id="covid19", place_scheme="iso2", place_code=pl.col("country_code"), period_start=start, period_end=end)
    return pl.concat([
        S.raw_frame(df.filter(pl.col("cases").is_not_null()), indicator_id="cases", value=pl.col("cases"), **base),
        S.raw_frame(df.filter(pl.col("deaths").is_not_null()), indicator_id="deaths", value=pl.col("deaths"), **base),
    ])


_NCHS_PATHOGEN = {"covid19": "covid19", "influenza": "flu", "pneumonia": "resp.pneumonia", "pic": "resp.pic", "all": "all_causes"}
NCHS_INCOMPLETE_WEEKS = 8  # NCHS: death certificates for the latest weeks keep arriving for up to about two months


def _feed_nchs_deaths(df: pl.DataFrame) -> Tuple[pl.DataFrame, List[Place]]:
    d = df.with_columns(pl.col("cause").replace_strict(_NCHS_PATHOGEN, default=None, return_dtype=pl.Utf8).alias("pathogen_id"))
    # like NNDSS, "New York" leaves out New York City; a suppressed (1-9) part leaves the state total partial
    ny = (d.filter(pl.col("state").is_in(["New York", "New York City"])).group_by(["pathogen_id", "week_end", "as_of"])
          .agg(pl.col("deaths").sum(), pl.len().alias("_parts")))
    rest = d.filter(pl.col("state") != "New York")
    start, end = _week("week_end")
    recent = end > S.to_date("as_of") - timedelta(weeks=NCHS_INCOMPLETE_WEEKS)
    flags = pl.when(recent).then(S.flags_of("partial")).otherwise(S.flags_of())
    base = dict(indicator_id="deaths", pathogen_id=pl.col("pathogen_id"), period_start=start, period_end=end, value=pl.col("deaths"),
                as_of=S.to_date("as_of"))
    key = pl.when(pl.col("state") == "United States").then(pl.lit("US")).when(pl.col("state") == "New York City").then(pl.lit(_NYC_KEY))
    frames = [
        S.raw_frame(rest.filter(key.is_not_null()), place_scheme="key", place_code=key.otherwise(None), flags=flags, **base),
        S.raw_frame(rest.filter(key.is_null()), place_scheme="name", place_code=pl.col("state"), place_within="US", flags=flags, **base),
        S.raw_frame(ny, place_scheme="key", place_code=pl.lit("36"), **base,
                    flags=pl.when((pl.col("_parts") == 2) & ~recent).then(S.flags_of("derived"))
                    .otherwise(S.flags_of("derived", "partial"))),
    ]
    return pl.concat(frames), [_nyc_place("nchs_deaths")]


_SENTINELLES_PATHOGEN = {3: "resp.ili", 6: "varicella", 7: "gastro", 25: "resp.ari"}
# Sentinelles still reports by the 22 pre-2016 regions; each lies whole within one of today's regions.
_FR_OLD_REGIONS = {
    "42": ("Alsace", "FR-GES"), "72": ("Aquitaine", "FR-NAQ"), "83": ("Auvergne", "FR-ARA"), "25": ("Basse-Normandie", "FR-NOR"),
    "26": ("Bourgogne", "FR-BFC"), "53": ("Bretagne", "FR-BRE"), "24": ("Centre", "FR-CVL"), "21": ("Champagne-Ardenne", "FR-GES"),
    "94": ("Corse", "FR-COR"), "43": ("Franche-Comté", "FR-BFC"), "23": ("Haute-Normandie", "FR-NOR"),
    "91": ("Languedoc-Roussillon", "FR-OCC"), "74": ("Limousin", "FR-NAQ"), "41": ("Lorraine", "FR-GES"),
    "73": ("Midi-Pyrénées", "FR-OCC"), "31": ("Nord-Pas-de-Calais", "FR-HDF"), "52": ("Pays de la Loire", "FR-PDL"),
    "22": ("Picardie", "FR-HDF"), "54": ("Poitou-Charentes", "FR-NAQ"), "93": ("Provence-Alpes-Côte d'Azur", "FR-PAC"),
    "11": ("Île-de-France", "FR-IDF"), "82": ("Rhône-Alpes", "FR-ARA"),
}


def _feed_sentinelles_fr(df: pl.DataFrame) -> Tuple[pl.DataFrame, List[Place]]:
    ws = S.to_date("week_start")
    # Île-de-France, Bretagne, Centre, Pays de la Loire, PACA and Corse are unchanged; they keep their own key
    same = {"11": "FR-IDF", "53": "FR-BRE", "24": "FR-CVL", "52": "FR-PDL", "93": "FR-PAC", "94": "FR-COR"}
    old = {c: f"FR:old-{c}" for c in _FR_OLD_REGIONS if c not in same}
    code = (pl.when(pl.col("geo") == "FR").then(pl.lit("FR"))
            .otherwise(pl.col("geo").replace_strict({**same, **old}, default=None, return_dtype=pl.Utf8)))
    raw = S.raw_frame(
        df.filter(pl.col("indicator").is_in(list(_SENTINELLES_PATHOGEN))), indicator_id="primary_care_rate",
        pathogen_id=pl.col("indicator").replace_strict(_SENTINELLES_PATHOGEN, return_dtype=pl.Utf8),
        place_scheme="key", place_code=code, period_start=ws, period_end=ws + timedelta(days=6),
        value=pl.col("rate"), lower=pl.col("rate_low"), upper=pl.col("rate_high"))
    places = [Place(key=key, name=_FR_OLD_REGIONS[c][0], level="subnational2", parent=_FR_OLD_REGIONS[c][1],
                    aliases=(f"{_FR_OLD_REGIONS[c][0]} france",), origin="source:sentinelles_fr") for c, key in old.items()]
    return raw, places


# Sentinella regions (FOPH): which cantons each covers
_SENTINELLA_REGIONS = {"region_1": "GE, NE, VD, VS", "region_2": "BE, FR, JU", "region_3": "AG, BL, BS, SO",
                       "region_4": "LU, NW, OW, SZ, UR, ZG", "region_5": "AI, AR, GL, SG, SH, TG, ZH", "region_6": "GR, TI"}


def _feed_foph_ch(df: pl.DataFrame) -> Tuple[pl.DataFrame, List[Place]]:
    from viz.core.briefing_feeds import FOPH_DATASETS

    g = pl.col("georegion")
    scheme = (pl.when(g == "CH").then(pl.lit("iso2")).when(g == "FL").then(pl.lit("iso2"))
              .when(g.is_in(["CHFL", *_SENTINELLA_REGIONS])).then(pl.lit("key")).otherwise(pl.lit("iso3166_2")))
    code = (pl.when(g == "CH").then(pl.lit("CH")).when(g == "FL").then(pl.lit("LI")).when(g == "CHFL").then(pl.lit("CH:chfl"))
            .when(g.is_in(list(_SENTINELLA_REGIONS))).then(pl.lit("CH:sentinella-") + g.str.replace("region_", "", literal=True))
            .otherwise(pl.lit("CH-") + g))
    ps = S.to_date("period_start")
    month = pl.col("cadence") == "month"
    end = pl.when(month).then(ps.dt.offset_by("1mo") - timedelta(days=1)).otherwise(ps + timedelta(days=6))
    pid = pl.col("dataset").replace_strict(FOPH_DATASETS, default=None, return_dtype=pl.Utf8)
    pid = (pl.when((pl.col("dataset") == "INFLUENZA_oblig") & pl.col("type").is_in(["A", "B"]))
           .then(pl.lit("flu.") + pl.col("type").str.to_lowercase()).otherwise(pid))
    age = pl.when(pl.col("agegroup") == "all").then(pl.lit(None, dtype=pl.Utf8)).otherwise(pl.lit("age=") + pl.col("agegroup"))
    strata = pl.concat_str([age, pl.when(month).then(pl.lit("cadence=month"))], separator=";", ignore_nulls=True)
    d = df.filter(pl.col("type").is_in(["all", "A", "B"]) & (pl.col("agegroup") != "unknown"))
    base = dict(pathogen_id=pid, place_scheme=scheme, place_code=code, period_start=ps, period_end=end, strata=strata,
                flags=pl.when(pl.col("complete") == False).then(S.flags_of("partial")).otherwise(S.flags_of()))  # noqa: E712
    cases = d.filter(pl.col("metric") == "cases")
    gp = d.filter(pl.col("metric") == "consultations")
    raw = pl.concat([
        S.raw_frame(cases, indicator_id="cases", value=pl.col("value"), **base),
        S.raw_frame(cases.filter(pl.col("inc_value").is_not_null()), indicator_id="case_rate", value=pl.col("inc_value"), **base),
        S.raw_frame(gp.filter(pl.col("inc_value").is_not_null()), indicator_id="primary_care_rate", value=pl.col("inc_value"), **base),
        S.raw_frame(gp.filter(pl.col("share").is_not_null()), indicator_id="outpatient_visit_share", value=pl.col("share"), **base),
    ])
    places = [Place(key="CH:chfl", name="Switzerland and Liechtenstein", level="region", parent="WORLD",
                    aliases=("switzerland and liechtenstein", "chfl"), origin="source:foph_ch")]
    places += [Place(key=f"CH:sentinella-{r[-1]}", name=f"Sentinella region {r[-1]} ({cantons})", level="region", parent="CH",
                     aliases=(f"sentinella region {r[-1]}",), origin="source:foph_ch") for r, cantons in _SENTINELLA_REGIONS.items()]
    return raw, places


# UKHSA metric -> (pathogen, indicator)
_UKHSA_MORE = {
    "influenza_testing_positivityByWeek": ("flu", "lab_positivity"), "RSV_testing_positivityByWeek": ("rsv", "lab_positivity"),
    "hMPV_testing_positivityByWeek": ("hmpv", "lab_positivity"), "adenovirus_testing_positivityByWeek": ("adenovirus", "lab_positivity"),
    "parainfluenza_testing_positivityByWeek": ("hpiv", "lab_positivity"),
    "rhinovirus_testing_positivityByWeek": ("entero_rhino", "lab_positivity"),
    "influenza_healthcare_hospitalAdmissionRateByWeek": ("flu", "hosp_rate"),
    "influenza_healthcare_ICUHDUadmissionRateByWeek": ("flu", "icu_admission_rate"),
    "RSV_healthcare_admissionRateByWeek": ("rsv", "hosp_rate"), "COVID-19_deaths_ONSRegByWeek": ("covid19", "deaths"),
    "measles_cases_casesByOnsetWeek": ("measles", "cases"),
    "scarlet-fever_syndromic_consultationRateByWeek": ("strep_a.scarlet_fever", "primary_care_rate"),
    "iGAS_cases_countByWeek": ("strep_a.invasive", "cases"),
}


def _band(col: str) -> pl.Expr:
    """"00-04" -> "0-4", "85" (UKHSA's alias for the top band) -> "85+"."""
    c = pl.col(col).str.strip_chars()
    m = c.str.extract_groups(r"^0*(\d+)-0*(\d+)$")
    return (pl.when(c.str.contains(r"^\d+-\d+$")).then(m.struct.field("1") + pl.lit("-") + m.struct.field("2"))
            .when(c.str.contains(r"^\d+$")).then(c.str.strip_chars_start("0") + pl.lit("+")).otherwise(c))


# UKHSA region -> the place table's key for it (Natural Earth's English regions)
_UKHSA_REGION_KEYS = {r: "GB-ENG:" + ("yorkshire-and-the-humber" if r == "Yorkshire and Humber" else re.sub(r"[^a-z]+", "-", r.lower()))
                      for r in ("East Midlands", "East of England", "London", "North East", "North West", "South East", "South West",
                                "West Midlands", "Yorkshire and Humber")}


def _feed_ukhsa_more(df: pl.DataFrame) -> pl.DataFrame:
    # UKHSA sometimes repeats its top band as "85" beside "85+": keep "85+" where both are there
    d = (df.filter(pl.col("metric").is_in(list(_UKHSA_MORE))).with_columns(_band("age").alias("band"))
         .sort(pl.col("age") == "85").unique(["metric", "geography", "date", "band"], keep="first", maintain_order=True))
    dt = S.to_date("date")
    # ONS deaths are dated by the registration week's last day; every ...ByWeek metric by its Monday
    ons = pl.col("metric") == "COVID-19_deaths_ONSRegByWeek"
    start = pl.when(ons).then(dt - timedelta(days=6)).otherwise(dt)
    eng = pl.col("geography") == "England"
    age = pl.col("band")
    raw = S.raw_frame(
        d, indicator_id=pl.col("metric").replace_strict({k: v[1] for k, v in _UKHSA_MORE.items()}, return_dtype=pl.Utf8),
        pathogen_id=pl.col("metric").replace_strict({k: v[0] for k, v in _UKHSA_MORE.items()}, return_dtype=pl.Utf8),
        place_scheme=pl.when(eng).then(pl.lit("iso3166_2")).otherwise(pl.lit("key")),
        place_code=pl.when(eng).then(pl.lit("GB-ENG")).otherwise(pl.col("geography").replace_strict(_UKHSA_REGION_KEYS, default=None)),
        period_start=start, period_end=start + timedelta(days=6), value=pl.col("value"),
        strata=pl.when(age == "all").then(pl.lit("")).otherwise(pl.lit("age=") + age),
        flags=pl.when(pl.col("in_delay")).then(S.flags_of("partial")).otherwise(S.flags_of()),
    )
    return raw


_HK_FLU_SHARE = {"ILI_FMC": "public_clinics", "ILI_PMP": "private_practitioners", "ILI_CMP": "chinese_medicine"}
_HK_FLU_LAB = {"H1": "flu.a.h1n1pdm09", "H3": "flu.a.h3n2", "B": "flu.b", "AandB": "flu"}
_HK_ADM = {"Adm_0_5": "0-5", "Adm_6_11": "6-11", "Adm_12_17": "12-17", "Adm_18_49": "18-49", "Adm_50_64": "50-64",
           "Adm_65_higher": "65+", "Adm_All": ""}
_HK_SEVERE = {"SevereCase_0_17": "0-17", "SevereCase_18_49": "18-49", "SevereCase_50_64": "50-64", "SevereCase_65_higher": "65+"}
# CHP's notifiable disease names -> pathogen ("" for rows that are not a disease count)
_HK_NOTIFIABLE = {
    "Acute poliomyelitis": "polio", "Amoebic dysentery": "amoebiasis", "Anthrax": "anthrax", "Bacillary dysentery": "shigellosis",
    "Botulism": "botulism", "Chickenpox": "varicella", "Chikungunya fever": "chikungunya", "Cholera": "cholera",
    "Community-associated methicillin-resistant Staphylococcus aureus infection": "mrsa",
    "Coronavirus disease 2019 (COVID-19)": "covid19", "Creutzfeldt-Jakob disease": "cjd", "Dengue fever": "dengue",
    "Diphtheria": "diphtheria", "Enterovirus 71 infection": "ev71", "Food poisoning - Persons affected": "food_poisoning",
    "Haemophilus influenzae type b infection (invasive)": "haemophilus", "Hantavirus infection": "hantavirus",
    "Invasive pneumococcal disease": "pneumococcus", "Japanese encephalitis": "japanese_encephalitis",
    "Legionnaires' disease": "legionellosis", "Leprosy": "leprosy", "Leptospirosis": "leptospirosis", "Listeriosis": "listeriosis",
    "Malaria": "malaria", "Measles": "measles", "Melioidosis": "melioidosis", "Meningococcal infection (invasive)": "meningococcus",
    "Middle East Respiratory Syndrome": "mers", "Mpox (Monkeypox)": "mpox", "Mumps": "mumps",
    "Novel influenza A infection - Influenza A (H5)": "flu.a.h5", "Novel influenza A infection - Influenza A (H7)": "flu.a.h7",
    "Novel influenza A infection - Others": "flu.a.novel", "Paratyphoid fever": "salmonella.paratyphi", "Plague": "plague",
    "Psittacosis": "psittacosis", "Q fever": "q_fever", "Rabies": "rabies", "Relapsing fever": "relapsing_fever",
    "Rubella and congenital rubella syndrome - Rubella": "rubella",
    "Rubella and congenital rubella syndrome - Congenital rubella syndrome": "rubella", "Scarlet fever": "strep_a.scarlet_fever",
    "Severe Acute Respiratory Syndrome": "sars", "Shiga toxin-producing Escherichia coli infection": "stec", "Smallpox": "smallpox",
    "Streptococcus suis infection": "strep_suis", "Tetanus": "tetanus", "Tuberculosis": "tuberculosis",
    "Typhoid fever": "salmonella.typhi", "Typhus and other rickettsial diseases - Scrub typhus": "rickettsiosis.scrub_typhus",
    "Typhus and other rickettsial diseases - Urban typhus": "rickettsiosis.murine_typhus",
    "Typhus and other rickettsial diseases - Spotted fever": "rickettsiosis.spotted_fever",
    "Typhus and other rickettsial diseases - Unclassified": "rickettsiosis", "Viral haemorrhagic fever": "vhf",
    "Viral hepatitis - A": "hepatitis.a", "Viral hepatitis - B": "hepatitis.b", "Viral hepatitis - C": "hepatitis.c",
    "Viral hepatitis - D": "hepatitis.d", "Viral hepatitis - E": "hepatitis.e", "West Nile Virus Infection": "west_nile",
    "Whooping cough": "pertussis", "Yellow fever": "yellow_fever", "Zika Virus Infection": "zika",
}


def _feed_chp_hk(df: pl.DataFrame) -> pl.DataFrame:
    ps, pe = S.to_date("period_start"), S.to_date("period_end")
    base = dict(place_scheme="iso2", place_code="HK", period_start=ps, period_end=pe)
    fx = df.filter(pl.col("dataset") == "flu_express")
    name = pl.col("name")
    frames = [
        # per 1,000 consultations -> %
        S.raw_frame(fx.filter(name.is_in(list(_HK_FLU_SHARE))), indicator_id="outpatient_visit_share", pathogen_id="resp.ili",
                    value=pl.col("value") / 10, strata=pl.lit("setting=") + name.replace_strict(_HK_FLU_SHARE, return_dtype=pl.Utf8),
                    **base),
        S.raw_frame(fx.filter(name.is_in(list(_HK_FLU_LAB))), indicator_id="lab_detections",
                    pathogen_id=name.replace_strict(_HK_FLU_LAB, return_dtype=pl.Utf8), value=pl.col("value"), **base),
        S.raw_frame(fx.filter(name.is_in([f"{k}_proportion" for k in _HK_FLU_LAB])), indicator_id="lab_positivity",
                    pathogen_id=name.str.replace("_proportion", "", literal=True).replace_strict(_HK_FLU_LAB, return_dtype=pl.Utf8),
                    value=pl.col("value") * 100, **base),
        # public hospital admissions with influenza per 10,000 -> per 100,000
        S.raw_frame(fx.filter(name.is_in(list(_HK_ADM))), indicator_id="hosp_rate", pathogen_id="flu", value=pl.col("value") * 10,
                    strata=pl.when(name == "Adm_All").then(pl.lit("")).otherwise(pl.lit("age=") + name.replace_strict(
                        _HK_ADM, return_dtype=pl.Utf8)), **base),
        S.raw_frame(fx.filter(name.is_in(list(_HK_SEVERE))), indicator_id="cases", pathogen_id="flu", value=pl.col("value"),
                    strata=pl.lit("age=") + name.replace_strict(_HK_SEVERE, return_dtype=pl.Utf8) + pl.lit(";severity=severe"), **base),
    ]
    nid = df.filter(pl.col("dataset") == "notifiable").with_columns(
        name.replace_strict(_HK_NOTIFIABLE, default=None, return_dtype=pl.Utf8).alias("pid"))
    nid = nid.filter(pl.col("pid").is_not_null() | ~name.str.starts_with("Total") & (name != "Food poisoning - Outbreaks"))
    crs = name == "Rubella and congenital rubella syndrome - Congenital rubella syndrome"
    frames.append(S.raw_frame(
        nid, indicator_id="cases", pathogen_id=pl.col("pid"), value=pl.col("value"),
        strata=pl.when(crs).then(pl.lit("cadence=month;form=congenital")).otherwise(pl.lit("cadence=month")),
        # the month in progress is only partly reported
        flags=pl.when(pe >= pl.lit(date.today())).then(S.flags_of("partial")).otherwise(S.flags_of()), **base))
    return pl.concat(frames)


_FLUVAX_AGES = {">=6 Months": "", "6 Months - 17 Years": "0-17", "6 Months - 4 Years": "0-4", "5-12 Years": "5-12",
                "13-17 Years": "13-17", ">=18 Years": "18+", "18-49 Years": "18-49", "18-64 Years": "18-64", "50-64 Years": "50-64",
                ">=65 Years": "65+"}


def _feed_cdc_fluvax(df: pl.DataFrame) -> Tuple[pl.DataFrame, List[Place]]:
    g = pl.col("geography")
    region = g.str.starts_with("Region ")
    d = df.filter(pl.col("age").is_in(list(_FLUVAX_AGES)) & (~g.str.contains("-", literal=True) | (g == "NY-City of New York")))
    ms = S.to_date("month_start")
    age = pl.col("age").replace_strict(_FLUVAX_AGES, return_dtype=pl.Utf8)
    raw = S.raw_frame(
        d, indicator_id="vaccination_coverage", pathogen_id="flu",
        place_scheme=pl.when(region).then(pl.lit("hhs")).when(g == "United States").then(pl.lit("iso2"))
        .when(g == "NY-City of New York").then(pl.lit("key")).otherwise(pl.lit("name")),
        place_code=pl.when(region).then(g.str.replace("Region ", "", literal=True)).when(g == "United States").then(pl.lit("US"))
        .when(g == "NY-City of New York").then(pl.lit(_NYC_KEY)).otherwise(g),
        place_within=pl.when(region | (g == "United States") | (g == "NY-City of New York")).then(pl.lit(None, dtype=pl.Utf8))
        .otherwise(pl.lit("US")),
        period_start=ms, period_end=ms.dt.offset_by("1mo") - timedelta(days=1),
        value=pl.col("coverage"), lower=pl.col("lower"), upper=pl.col("upper"), den=pl.col("sample_size"),
        strata=pl.when(age == "").then(pl.lit("vaccine=flu_seasonal")).otherwise(pl.lit("age=") + age + pl.lit(";vaccine=flu_seasonal")),
    )
    return raw, [_nyc_place("cdc_fluvax")]


_PHS_PATHOGENS = {"Adenovirus": "adenovirus", "COVID-19": "covid19", "HMPV": "hmpv", "Influenza (All)": "flu", "Influenza A": "flu.a",
                  "Influenza B": "flu.b", "Mycoplasma pneumoniae": "mycoplasma", "Parainfluenza (Any Type)": "hpiv", "RSV": "rsv",
                  "Rhinovirus": "entero_rhino", "Seasonal coronavirus": "hcov"}
_PHS_AGES = {"<1": "<1", "1 to 4": "1-4", "5 to 14": "5-14", "15 to 44": "15-44", "45 to 64": "45-64", "65 to 74": "65-74",
             "75+": "75+", "75 and over": "75+", "Unknown": "unknown", "all": ""}


def _phs_board_key(name: str) -> str:
    return "GB-SCT:" + re.sub(r"[^a-z]+", "-", re.sub(r"^NHS\s+", "", name).lower()).strip("-")


def _feed_phs_scot(df: pl.DataFrame) -> Tuple[pl.DataFrame, List[Place]]:
    d = df.filter(pl.col("pathogen").is_in(list(_PHS_PATHOGENS)) & pl.col("age").is_in(list(_PHS_AGES)))
    ws = S.to_date("week_start")
    scot = pl.col("geo_code") == "S92000003"
    age = pl.col("age").replace_strict(_PHS_AGES, return_dtype=pl.Utf8)
    base = dict(pathogen_id=pl.col("pathogen").replace_strict(_PHS_PATHOGENS, return_dtype=pl.Utf8),
                place_scheme=pl.when(scot).then(pl.lit("iso3166_2")).otherwise(pl.lit("key")),
                place_code=pl.when(scot).then(pl.lit("GB-SCT")).otherwise(
                    pl.lit("GB-SCT:") + pl.col("geo_name").str.replace(r"^NHS\s+", "").str.to_lowercase()
                    .str.replace_all(r"[^a-z]+", "-").str.strip_chars("-")),
                period_start=ws, period_end=ws + timedelta(days=6),
                strata=pl.when(age == "").then(pl.lit("")).otherwise(pl.lit("age=") + age))
    ds = pl.col("dataset")
    frames = [
        S.raw_frame(d.filter(ds == "cases"), indicator_id="cases", value=pl.col("value"), **base),
        S.raw_frame(d.filter((ds == "cases") & pl.col("rate").is_not_null()), indicator_id="case_rate", value=pl.col("rate"), **base),
        S.raw_frame(d.filter(ds == "admissions"), indicator_id="hosp_admissions", value=pl.col("value"), **base),
        S.raw_frame(d.filter((ds == "admissions") & pl.col("rate").is_not_null()), indicator_id="hosp_rate", value=pl.col("rate"), **base),
        S.raw_frame(d.filter(ds == "positivity"), indicator_id="lab_positivity", value=pl.col("value"), num=pl.col("positive"),
                    den=pl.col("tested"), **base),
        S.raw_frame(d.filter(ds == "icu"), indicator_id="icu_admissions", value=pl.col("value"), **base),
        S.raw_frame(d.filter(ds == "beds"), indicator_id="hosp_occupancy", value=pl.col("value"), **base),
    ]
    boards = df.filter(~scot).select("geo_name", "geo_code").unique("geo_name").sort("geo_name")
    places = [Place(key=_phs_board_key(name), name=name, level="region", parent="GB-SCT",
                    aliases=(re.sub(r"^NHS\s+", "", name), f"{re.sub(r'^NHS\s+', '', name)} health board"),
                    codes=(("ons", code),) if code else (), origin="source:phs_scot")
              for name, code in boards.iter_rows()]
    return pl.concat(frames), places


_JP_PREFECTURES = ("Hokkaido", "Aomori", "Iwate", "Miyagi", "Akita", "Yamagata", "Fukushima", "Ibaraki", "Tochigi", "Gunma", "Saitama",
                   "Chiba", "Tokyo", "Kanagawa", "Niigata", "Toyama", "Ishikawa", "Fukui", "Yamanashi", "Nagano", "Gifu", "Shizuoka",
                   "Aichi", "Mie", "Shiga", "Kyoto", "Osaka", "Hyogo", "Nara", "Wakayama", "Tottori", "Shimane", "Okayama", "Hiroshima",
                   "Yamaguchi", "Tokushima", "Kagawa", "Ehime", "Kochi", "Fukuoka", "Saga", "Nagasaki", "Kumamoto", "Oita", "Miyazaki",
                   "Kagoshima", "Okinawa")
_JP_KEYS = {**{n: f"JP-{i:02d}" for i, n in enumerate(_JP_PREFECTURES, 1)}, "Total No.": "JP"}
# IDWR disease -> (pathogen, extra strata). Names that changed over the years map to the same pathogen.
_IDWR_DISEASES: Dict[str, Tuple[str, str]] = {
    "Influenza(excld. avian influenza and pandemic influenza)": ("flu", ""), "Respiratory syncytial virus infection": ("rsv", ""),
    "Pharyngoconjunctival fever": ("adenovirus.pcf", ""), "Group A streptococcal pharyngitis": ("strep_a.pharyngitis", ""),
    "Infectious gastroenteritis": ("gastro", ""), "Chickenpox": ("varicella", ""), "Varicella": ("varicella", ""),
    "Hand, foot and mouth disease": ("hfmd", ""), "Erythema infection": ("parvovirus_b19", ""), "Exanthem subitum": ("roseola", ""),
    "Herpangina": ("herpangina", ""), "Mumps": ("mumps", ""), "Acute hemorrhagic conjunctivitis": ("ahc", ""),
    "Epidemic keratoconjunctivitis": ("adenovirus.ekc", ""), "Bacterial meningitis": ("meningitis.bacterial", ""),
    "Aseptic meningitis": ("meningitis.aseptic", ""), "Mycoplasma pneumonia": ("mycoplasma", ""),
    "Chlamydial pneumonia(excluding psittacosis)": ("chlamydia_pneumoniae", ""),
    "Infectious gastroenteritis (only by Rotavirus)": ("rotavirus", ""), "COVID-19": ("covid19", ""),
    "Acute respiratory infection": ("resp.ari", ""),
    "Acquired immunodeficiency syndrome (AIDS)": ("hiv", "form=aids"), "Acute Flaccid Paralysis (excluding Acute poliomyelitis)": ("afp", ""),
    "Acute encephalitis(excluding JE and WNE)": ("encephalitis", ""), "Acute poliomyelitis": ("polio", ""), "Amebiasis": ("amoebiasis", ""),
    "Anthrax": ("anthrax", ""), "Avian influenza (exclud. Avian influenza both H5N1 and H7N9)": ("flu.a.novel", ""),
    "Avian influenza H5N1": ("flu.a.h5", ""), "Avian influenza H7N9": ("flu.a.h7", ""), "Botulism": ("botulism", ""),
    "Brucellosis": ("brucellosis", ""), "Carbapenem-resistant Enterobacterales infection": ("cre", ""),
    "Carbapenem-resistant enterobacteriaceae infection": ("cre", ""), "Chikungunya fever": ("chikungunya", ""), "Cholera": ("cholera", ""),
    "Coccidioidomycosis": ("coccidioidomycosis", ""), "Congenital rubella syndrome": ("rubella", "form=congenital"),
    "Creutzfeldt-Jakob disease": ("cjd", ""), "Crimean-Congo hemorrhagic fever": ("cchf", ""), "Cryptosporidiosis": ("cryptosporidiosis", ""),
    "Dengue fever": ("dengue", ""), "Diphtheria": ("diphtheria", ""), "Disseminated cryptococcal infection": ("cryptococcosis", ""),
    "Eastern equine encephalitis": ("arbovirus.eee", ""), "Ebola hemorrhagic fever": ("ebola", ""), "Echinococcosis": ("echinococcosis", ""),
    "Enterohemorrhagic Escherichia coli infection": ("stec", ""), "Epidemic typhus": ("rickettsiosis.epidemic_typhus", ""),
    "Giardiasis": ("giardiasis", ""), "Glanders": ("glanders", ""), "Hantavirus pulmonary syndrome": ("hantavirus", "form=hps"),
    "Hemorrhagic fever with renal syndrome": ("hantavirus", "form=hfrs"), "Hendra virus infection": ("hendra", ""),
    "Hepatitis A": ("hepatitis.a", ""), "Hepatitis E": ("hepatitis.e", ""), "Herpes B virus infection": ("herpes_b", ""),
    "Invasive haemophilus influenzae infection": ("haemophilus", ""), "Invasive meningococcal infection": ("meningococcus", ""),
    "Invasive streptococcal pneumoniae infection": ("pneumococcus", ""), "Japanese encephalitis": ("japanese_encephalitis", ""),
    "Japanese spotted fever": ("rickettsiosis.japanese_spotted_fever", ""), "Kyasanur forest disease": ("vhf", "form=kyasanur"),
    "Lassa fever": ("lassa", ""), "Legionellosis": ("legionellosis", ""), "Leptospirosis": ("leptospirosis", ""), "Lyme disease": ("lyme", ""),
    "Lyssavirus infection(excluding rabies)": ("lyssavirus", ""), "Malaria": ("malaria", ""), "Marburg disease": ("marburg", ""),
    "Measles": ("measles", ""), "Melioidosis": ("melioidosis", ""), "Middle East Respiratory Syndrome Coronavirus": ("mers", ""),
    "Monkeypox": ("mpox", ""), "Mpox": ("mpox", ""), "Multi-drug-resistant Pseudomonas aeruginosa infection": ("mdr_pseudomonas", ""),
    "Multiple drug-resistant Acinetobacter infection": ("mdr_acinetobacter", ""), "Nipah virus infection": ("nipah", ""),
    "Omsk hemorrhagic fever": ("vhf", "form=omsk"), "Paratyphoid fever": ("salmonella.paratyphi", ""), "Pertussis": ("pertussis", ""),
    "Plague": ("plague", ""), "Psittacosis": ("psittacosis", ""), "Q fever": ("q_fever", ""), "Rabies": ("rabies", ""),
    "Relapsing fever": ("relapsing_fever", ""), "Rift valley fever": ("rift_valley", ""),
    "Rocky mountain spotted fever": ("rickettsiosis.spotted_fever", ""), "Rubella": ("rubella", ""),
    "Scrub typhus(Tsutsugamushi disease)": ("rickettsiosis.scrub_typhus", ""), "Severe Acute Respiratory Syndrome(SARS)": ("sars", ""),
    "Severe Fever with Thrombocytopenia Syndrome(SFTS)": ("sfts", ""), "Severe invasive streptococcal infections(TSLS)": ("strep_tss", ""),
    "Shigellosis": ("shigellosis", ""), "Smallpox": ("smallpox", ""), "South American hemorrhagic fever": ("vhf", "form=south_american"),
    "Syphilis": ("syphilis", ""), "Tetanus": ("tetanus", ""), "Tick-borne encephalitis": ("tbe", ""), "Tuberculosis": ("tuberculosis", ""),
    "Tularemia": ("tularemia", ""), "Typhoid fever": ("salmonella.typhi", ""), "Vancomycin-resistant Enterococcus infection": ("vre", ""),
    "Vancomycin-resistant S. aureus infection": ("vrsa", ""), "Varicella (limited to hospiltalized case)": ("varicella", "severity=hospitalized"),
    "Venezuelan equine encephalitis": ("arbovirus.vee", ""), "Viral hepatitis(excluding hepatitis A and E)": ("hepatitis", ""),
    "West Nile fever": ("west_nile", ""), "Western equine encephalitis": ("arbovirus.wee", ""), "Yellow fever": ("yellow_fever", ""),
    "Zika virus infection": ("zika", ""),
}


def _feed_jihs_idwr(df: pl.DataFrame) -> pl.DataFrame:
    d = df.with_columns(pl.col("disease").replace_strict({k: v[0] for k, v in _IDWR_DISEASES.items()}, default=None).alias("pid"),
                        pl.col("disease").replace_strict({k: v[1] for k, v in _IDWR_DISEASES.items()}, default="").alias("extra"))
    # a disease with no case anywhere in Japan over the whole record (Ebola, smallpox, ...) would be 48 flat lines: left out
    d = d.filter(pl.col("cases").sum().over(["table", "disease"]) > 0)
    ws = S.to_date("week_start")
    base = dict(pathogen_id=pl.col("pid"), place_scheme=pl.when(pl.col("prefecture") == "Total No.").then(pl.lit("iso2"))
                .otherwise(pl.lit("iso3166_2")), place_code=pl.col("prefecture").replace_strict(_JP_KEYS, default=None),
                period_start=ws, period_end=ws + timedelta(days=6), strata=pl.col("extra"))
    sentinel = d.filter(pl.col("table") != "notifiable")
    return pl.concat([
        S.raw_frame(sentinel, indicator_id="sentinel_cases", value=pl.col("cases"), **base),
        S.raw_frame(sentinel.filter(pl.col("per_sentinel").is_not_null()), indicator_id="sentinel_rate", value=pl.col("per_sentinel"), **base),
        S.raw_frame(d.filter(pl.col("table") == "notifiable"), indicator_id="cases", value=pl.col("cases"), **base),
    ])


# feed id -> (source id, mapper). A mapper returns raw rows, or (raw rows, places), or documents for who_don.
FEED_MAPPERS = {
    "cdc_nwss": ("cdc_nwss", _feed_cdc_nwss),
    "cdc_cfa_rt": ("cdc_cfa_rt", _feed_cdc_cfa_rt),
    "cdc_nssp_ed": ("cdc_nssp_ed", _feed_cdc_nssp_ed),
    "cdc_nrevss": ("cdc_nrevss", _feed_cdc_nrevss),
    "delphi_fluview": ("delphi_fluview", _feed_delphi_fluview),
    "who_flunet": ("who_flunet", _feed_who_flunet),
    "ukhsa_resp": ("ukhsa_resp", _feed_ukhsa_resp),
    "ecdc_erviss": ("ecdc_erviss", _feed_ecdc_erviss),
    "nextstrain_clades": ("nextstrain_clades", _feed_nextstrain_clades),
    "drc_ebola_ocha": ("drc_ebola_ocha", _feed_drc_ebola_ocha),
    "bdbv_delays": ("bdbv_delays", _feed_bdbv_delays),
    "who_don_drc": ("who_don", _feed_who_don),
    "who_fluid": ("who_fluid", _feed_who_fluid),
    "who_dengue": ("who_dengue", _feed_who_dengue),
    "rki_resp": ("rki_resp", _feed_rki_resp),
    "cdc_nndss": ("cdc_nndss", _feed_cdc_nndss),
    "who_measles": ("who_measles", _feed_who_measles),
    "infodengue_br": ("infodengue_br", _feed_infodengue_br),
    "cdc_nhsn_hrd": ("cdc_nhsn_hrd", _feed_cdc_nhsn_hrd),
    "cdc_respnet": ("cdc_respnet", _feed_cdc_respnet),
    "cdc_ww_targeted": ("cdc_ww_targeted", _feed_cdc_ww_targeted),
    "who_gho": ("who_gho", _feed_who_gho),
    "phac_rvdss": ("phac_rvdss", _feed_phac_rvdss),
    "who_covid": ("who_covid", _feed_who_covid),
    "nchs_deaths": ("nchs_deaths", _feed_nchs_deaths),
    "sentinelles_fr": ("sentinelles_fr", _feed_sentinelles_fr),
    "foph_ch": ("foph_ch", _feed_foph_ch),
    "ukhsa_more": ("ukhsa_more", _feed_ukhsa_more),
    "chp_hk": ("chp_hk", _feed_chp_hk),
    "cdc_fluvax": ("cdc_fluvax", _feed_cdc_fluvax),
    "phs_scot": ("phs_scot", _feed_phs_scot),
    "jihs_idwr": ("jihs_idwr", _feed_jihs_idwr),
}


class FeedAdapter:
    """The briefing feed caches (core/briefing_feeds.py), one store source per feed."""

    name = "briefing_feeds"

    def __init__(self, feed_store: Any):
        self.feeds = feed_store

    def plan(self) -> List[Plan]:
        plans = []
        for fid, (sid, mapper) in FEED_MAPPERS.items():
            path = self.feeds.feed_path(fid)
            try:
                st = path.stat()
            except OSError:
                continue
            fp = _fp(fid, st.st_mtime_ns, st.st_size)
            plans.append(Plan(sid, fp, (lambda fid=fid, sid=sid, mapper=mapper: self._build(fid, sid, mapper)), adapter=self.name))
        return plans

    def _build(self, fid: str, sid: str, mapper: Any) -> Batch:
        df = self.feeds.read_feed(fid)
        if df is None:
            raise ValueError(f"feed {fid} has no readable cache")
        source = SOURCE_BY_ID[sid]
        if sid == "who_don":
            return Batch(source=source, docs=mapper(df))
        out = mapper(df)
        if isinstance(out, tuple):
            raw, places = out
            return Batch(source=source, obs=raw, places=places)
        return Batch(source=source, obs=out)


# ---------------------------------------------------------------------------------- bundled files


class SurveillanceFileAdapter:
    """The CDC surveillance files bundled under data/surveillance (ILINet, FluSurv-NET, NHSN)."""

    name = "surveillance_files"

    def __init__(self, directory: Path):
        self.dir = Path(directory)

    def _files(self) -> Dict[str, Path]:
        return {"cdc_ilinet": self.dir / "ilinet.csv", "cdc_flusurv": self.dir / "flusurvnet.csv",
                "cdc_nhsn": self.dir / "target-hospital-admissions.csv"}

    def plan(self) -> List[Plan]:
        plans = []
        for sid, path in self._files().items():
            try:
                st = path.stat()
            except OSError:
                continue
            plans.append(Plan(sid, _fp(sid, st.st_mtime_ns, st.st_size), (lambda sid=sid, path=path: self._build(sid, path)), adapter=self.name))
        return plans

    def _build(self, sid: str, path: Path) -> Batch:
        df = pl.read_csv(path, infer_schema_length=0)
        if sid in ("cdc_ilinet", "cdc_flusurv"):
            start, end = _week("wk_end_date")
            hhs = pl.col("agg_level") == "hhs region"
            raw = S.raw_frame(
                df, indicator_id="outpatient_visit_share" if sid == "cdc_ilinet" else "hosp_rate",
                pathogen_id="resp.ili" if sid == "cdc_ilinet" else "flu",
                place_scheme=pl.when(hhs).then(pl.lit("hhs")).otherwise(pl.lit("fips")), place_code=pl.col("location"),
                period_start=start, period_end=end, value=pl.col("inc").cast(pl.Float64, strict=False),
                strata=pl.lit("catchment=flusurv_net") if sid == "cdc_flusurv" else pl.lit(""),
            )
        else:
            start, end = _week("date")
            raw = S.raw_frame(df, indicator_id="hosp_admissions", pathogen_id="flu", place_scheme="fips", place_code=pl.col("location"),
                              period_start=start, period_end=end, value=pl.col("value").cast(pl.Float64, strict=False))
        return Batch(source=SOURCE_BY_ID[sid], obs=raw)


# -------------------------------------------------------------------------------------- hub truth


class HubTruthAdapter:
    """
    Observed (truth) data of every forecasting hub the workspace serves, one source per hub
    ("hub:<id>"), plus links from each series identity to the hub targets that forecast it.
    """

    name = "hub_truth"

    def __init__(self, mgr: Any):
        self.mgr = mgr

    def _providers(self) -> List[Tuple[str, Any]]:
        _, providers, _ = self.mgr.catalog._gather_providers()
        return [(p["id"], p["ctx"]) for p in providers]

    def plan(self) -> List[Plan]:
        plans = []
        for hub_id, ctx in self._providers():
            try:
                sig = ctx.loader._truth_sig()
            except Exception:
                sig = None
            targets = sorted(ctx.config.get_weekly_targets())
            # Everything the mapping reads, not just the truth files: target metadata, user aliases, locations.
            meta = {t: {k: (ctx.config.get_target_metadata(t) or {}).get(k) for k in ("scale", "time_unit", "dimensions", "is_categorical")}
                    for t in targets}
            aliases = (self.mgr.registry.get_target_aliases() or {}).get(hub_id) if getattr(self.mgr, "mode", "") == "local" else None
            locs = {str(k): (v.get("name"), v.get("level"), v.get("canonical_id"), v.get("parent_id")) for k, v in ctx.loader.get_locations().items()}
            fp = _fp(hub_id, repr(sig), targets, ctx.display_label, meta, aliases, locs)
            plans.append(Plan(f"hub:{hub_id}", fp, (lambda hub_id=hub_id, ctx=ctx: self._build(hub_id, ctx)), adapter=self.name))
        return plans

    def _build(self, hub_id: str, ctx: Any) -> Batch:
        from viz.core.catalog import canonical_place_key, canonical_target_concept, classify_geo_kind, infer_pathogen

        sid = f"hub:{hub_id}"
        source = Source(id=sid, label=f"{ctx.display_label} (observed)", publisher=ctx.display_label, url="", kind="hub_truth",
                        cadence_days=7, description=f"Observed data published with the {ctx.display_label} forecasting hub.",
                        extra={"hub_id": hub_id})
        locs = ctx.loader.get_locations()
        geo_kind = classify_geo_kind(locs, ctx.loader.get_geo_graph())
        user_aliases = self.mgr.registry.get_target_aliases() if getattr(self.mgr, "mode", "") == "local" else {}
        ref = reference_index()

        place_of: Dict[str, str] = {}
        places: List[Place] = []
        for loc_id, loc in locs.items():
            key, _, parent = canonical_place_key(hub_id, str(loc_id), loc, geo_kind)
            place_of[str(loc_id)] = key
            if key not in ref:
                places.append(Place(key=key, name=str(loc.get("name") or loc_id), level=level_for(str(loc.get("level") or "")),
                                    parent=parent,
                                    aliases=tuple(x for x in (str(loc.get("abbr") or ""),) if x and x != key),
                                    population=loc.get("population") or None, lat=loc.get("lat"), lon=loc.get("lon"), origin=sid))

        mapped: List[Tuple[str, str, str, str, str]] = []  # (target, indicator, pathogen, strata, scale)
        notes: List[str] = []
        for tid in sorted(ctx.config.get_weekly_targets()):
            tm = ctx.config.get_target_metadata(tid) or {}
            if tm.get("is_categorical"):
                continue
            if tm.get("dimensions"):
                notes.append(f"{tid}: has task dimensions; not imported yet")
                continue
            tp, _ = infer_pathogen(hub_id, ctx.display_label, targets=[tid])
            cid, _, ambiguous = canonical_target_concept(tid, tm, tp, user_aliases=user_aliases, hub_id=hub_id)
            if ambiguous or cid not in CONCEPT_MAP:
                notes.append(f"{tid}: concept {cid!r} has no indicator mapping")
                continue
            ind, pid, strata = CONCEPT_MAP[cid]
            pid = pid or CATALOG_PATHOGENS.get(tp, "")
            if not pid:
                notes.append(f"{tid}: pathogen {tp!r} has no registry id")
                continue
            if ind == "lab_positivity" and not strata and re.search(r"\bili\b", tid.lower()):
                strata = "specimens=ili"  # positivity among ILI patients' specimens, whichever concept the name hit
            mapped.append((tid, ind, pid, strata, str(tm.get("scale") or "").lower()))

        collide: Dict[Tuple[str, str, str], int] = {}
        for _, ind, pid, strata, _ in mapped:
            collide[(ind, pid, strata)] = collide.get((ind, pid, strata), 0) + 1

        frames: List[pl.DataFrame] = []
        link_rows: List[dict] = []
        for tid, ind, pid, strata, scale in mapped:
            weekly = ctx.loader._weekly_truth(tid)
            if weekly is None or weekly.height == 0:
                notes.append(f"{tid}: no observed data")
                continue
            if collide[(ind, pid, strata)] > 1:
                strata = ";".join(x for x in (strata, f"target={tid}") if x)
            value = pl.col("value").cast(pl.Float64)
            # Registry proportions are percentages. Hubs with scale "proportion" mostly publish fractions
            # (FluSight ED share 0.17) but some publish percentages (CNIC 57.7): decide from the data.
            if INDICATOR_BY_ID[ind].measure in ("proportion", "share") and scale == "proportion":
                vmax = weekly["value"].cast(pl.Float64).max()
                if vmax is not None and vmax <= 1.0:
                    value = value * 100.0
                    notes.append(f"{tid}: fractions scaled to percent")
            weekly = weekly.with_columns(pl.col("location").cast(pl.Utf8).replace_strict(place_of, default=None).alias("_pk"))
            start, end = _hub_period(ctx, tid)
            frames.append(S.raw_frame(weekly, indicator_id=ind, pathogen_id=pid, place_scheme="key", place_code=pl.col("_pk"),
                                      strata=strata, period_start=start, period_end=end, value=value))
            for loc_id in sorted(set(weekly["location"].cast(pl.Utf8).to_list())):
                pk = place_of.get(loc_id)
                if pk:
                    link_rows.append({"indicator_id": ind, "pathogen_id": pid, "place_key": pk, "hub_id": hub_id, "target_id": tid,
                                      "location_id": loc_id, "truth_series_key": S.series_key(sid, ind, pid, pk, strata)})
        raw = pl.concat(frames) if frames else S.empty(S.RAW_SCHEMA)
        links = pl.DataFrame(link_rows, schema=S.LINK_SCHEMA)
        # A hub can legitimately drop targets or locations between rounds: no shrink guard.
        return Batch(source=source, obs=raw, places=places, links=links, notes=notes, shrink_guard=False)


def _hub_period(ctx: Any, tid: str) -> Tuple[pl.Expr, pl.Expr]:
    """
    (period_start, period_end) for a hub target. Hubverse dates a period by its end; a target whose
    description says its period starts on target_end_date (China CDC, CNIC) is dated by its start.
    """
    unit = str(ctx.config.get_target_time_unit(tid) or "week").lower()
    try:
        desc = str((ctx.config._parse_target_specs().get(tid) or {}).get("description") or "").lower()
    except Exception:
        desc = ""
    starts = bool(re.search(r"(starting|beginning) on the target_end_date", desc))
    d = S.to_date("target_end_date")
    if unit.startswith("day"):
        return d, d
    if unit.startswith("month"):
        # calendar months, whatever their length
        if starts:
            return d, d.dt.month_end()
        return d.dt.month_start(), d
    if starts:
        return d, d + timedelta(days=6)
    return d - timedelta(days=6), d


def default_adapters(mgr: Any, surveillance_dir: Optional[Path] = None) -> List[Any]:
    sdir = surveillance_dir or (Path(__file__).resolve().parents[2] / "data" / "surveillance")
    return [FeedAdapter(mgr.briefing_feeds), SurveillanceFileAdapter(sdir), HubTruthAdapter(mgr)]
