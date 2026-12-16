"""
Per-series statistics, computed when data arrives so "where is it rising fastest" is a sort, not a scan.

Everything here depends only on one series' own observations, so a source's statistics are reused
untouched when its data did not change. Anything relative to "today" (staleness) or to other places
(ranks) is computed at read time from these columns.

Change follows the indicator's registry semantics: percentage points for proportions, percent for
counts and rates, absolute for ratios, durations and running totals. Reference values are looked up
by date (the latest observation at least 7 or 28 days before the latest one), so daily and weekly
series compare like with like.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Dict

import polars as pl

from viz.core.indicators.registry import INDICATORS

STATS_SCHEMA: Dict[str, pl.DataType] = {
    "series_key": pl.Utf8,
    "source_id": pl.Utf8,
    "indicator_id": pl.Utf8,
    "pathogen_id": pl.Utf8,
    "place_key": pl.Utf8,
    "strata": pl.Utf8,
    "n_obs": pl.Int64,
    "first_period": pl.Date,
    "last_period": pl.Date,
    "cadence_days": pl.Float64,
    "last_value": pl.Float64,
    "last_lower": pl.Float64,
    "last_upper": pl.Float64,
    "last_text": pl.Utf8,
    "last_as_of": pl.Date,
    "last_value_period": pl.Date,  # period of last_value; earlier than last_period when the newest row is flagged
    "latest_flagged": pl.Boolean,  # the newest row was left out of the statistics (out of range, num > den, ...)
    "ref_7_value": pl.Float64,
    "ref_28_value": pl.Float64,
    "change_7": pl.Float64,
    "change_28": pl.Float64,
    "change_unit": pl.Utf8,
    "trend": pl.Utf8,
    "hist_n": pl.Int64,
    "z_hist": pl.Float64,
    "pctile_hist": pl.Float64,
    "season_n": pl.Int64,
    "pctile_season": pl.Float64,
    "max_52w": pl.Float64,
    "days_since_max_52w": pl.Int64,
    "y_lo": pl.Float64,
    "y_hi": pl.Float64,
    "flagged_share": pl.Float64,
    "updated_v": pl.Int64,
}

_IND = pl.DataFrame(
    [{
        "indicator_id": i.id, "_change": i.change, "_eps": float(i.trend_eps), "_zero": i.zero_based,
        "_lo": i.valid_range[0], "_hi": i.valid_range[1],
    } for i in INDICATORS],
    schema={"indicator_id": pl.Utf8, "_change": pl.Utf8, "_eps": pl.Float64, "_zero": pl.Boolean, "_lo": pl.Float64, "_hi": pl.Float64},
)

# Rows with these flags are kept in the store but left out of history-based statistics.
_EXCLUDE = ["out_of_range", "num_gt_den", "nonfinite"]


def _change(change: pl.Expr, cur: pl.Expr, ref: pl.Expr) -> pl.Expr:
    return (
        pl.when(change.is_in(["pp", "abs"])).then(cur - ref)
        .when((change == "pct") & (ref > 0)).then((cur - ref) / ref * 100.0)
        .otherwise(None)
    )


def series_stats(obs: pl.DataFrame) -> pl.DataFrame:
    """One row per series_key in `obs` (OBS_SCHEMA) with STATS_SCHEMA columns."""
    if obs.height == 0:
        return pl.DataFrame(schema=STATS_SCHEMA)
    o = obs.with_columns(
        clean=pl.col("value").is_not_null() & ~pl.col("flags").list.eval(pl.element().is_in(_EXCLUDE)).list.any()
    ).sort(["series_key", "period_end"])

    ident = o.group_by("series_key").agg(
        pl.col("source_id").first(), pl.col("indicator_id").first(), pl.col("pathogen_id").first(),
        pl.col("place_key").first(), pl.col("strata").first(),
        pl.len().cast(pl.Int64).alias("n_obs"),
        pl.col("period_end").min().alias("first_period"),
        pl.col("period_end").max().alias("last_period"),
        pl.col("period_end").unique().sort().diff().dt.total_days().median().cast(pl.Float64).alias("cadence_days"),
        (pl.col("flags").list.len() > 0).mean().cast(pl.Float64).alias("flagged_share"),
        pl.col("updated_v").max().alias("updated_v"),
    )

    # Latest clean value per series drives every statistic; a flagged newest row is reported, not used.
    last = o.filter(pl.col("clean")).group_by("series_key").agg(
        pl.col("period_end").last().alias("_t"),
        pl.col("value").last().alias("last_value"),
        pl.col("lower").last().alias("last_lower"),
        pl.col("upper").last().alias("last_upper"),
        pl.col("as_of").last().alias("last_as_of"),
    )
    text = o.filter(pl.col("value_text").is_not_null()).group_by("series_key").agg(
        pl.col("value_text").last().alias("last_text"), pl.col("as_of").last().alias("_text_as_of"),
    )
    newest = o.group_by("series_key").agg(
        (pl.col("value").is_not_null() & ~pl.col("clean")).last().alias("latest_flagged")
    )

    # Reference values by date: the latest clean value at or before t-7 (t-28), no older than t-14 (t-42).
    clean = o.filter(pl.col("clean")).select("series_key", pl.col("period_end").alias("_rt"), pl.col("value").alias("_rv")).sort("_rt")
    refs = last.select("series_key", "_t")
    found = clean.with_columns(pl.col("_rt").alias("_found"))
    for days, slack, name in ((7, 14, "ref_7_value"), (28, 42, "ref_28_value")):
        probe = refs.select("series_key", "_t").with_columns((pl.col("_t") - timedelta(days=days)).alias("_rt")).sort("_rt")
        matched = probe.join_asof(found, on="_rt", by="series_key", strategy="backward", check_sortedness=False)
        matched = matched.with_columns(
            pl.when(pl.col("_found") >= pl.col("_t") - timedelta(days=slack)).then(pl.col("_rv")).otherwise(None).alias(name)
        ).select("series_key", name)
        refs = refs.join(matched, on="series_key", how="left")

    # History: clean values before the latest point, within 3 years.
    hist = o.filter(pl.col("clean")).join(last.select("series_key", "_t", "last_value"), on="series_key").filter(
        (pl.col("period_end") < pl.col("_t")) & (pl.col("period_end") >= pl.col("_t") - timedelta(days=3 * 365))
    )
    hstats = hist.group_by("series_key").agg(
        pl.len().cast(pl.Int64).alias("hist_n"),
        pl.col("value").median().alias("_med"),
        (pl.col("value") <= pl.col("last_value")).mean().mul(100.0).alias("pctile_hist"),
    )
    mad = hist.join(hstats.select("series_key", "_med"), on="series_key").group_by("series_key").agg(
        (pl.col("value") - pl.col("_med")).abs().median().alias("_mad"),
        (pl.col("value") - pl.col("_med")).abs().mean().alias("_meanad"),
    )
    hstats = hstats.join(mad, on="series_key", how="left")

    # Same time of year in earlier years (within 14 days, circular day of year).
    doy_gap = (pl.col("period_end").dt.ordinal_day() - pl.col("_t").dt.ordinal_day()).abs()
    # Earlier seasons only: at least ~10 months back, so late December never counts as "last year" in January.
    seas = hist.filter(
        (pl.col("period_end") <= pl.col("_t") - timedelta(days=300))
        & (pl.min_horizontal(doy_gap, 366 - doy_gap) <= 14)
    ).group_by("series_key").agg(
        pl.len().cast(pl.Int64).alias("season_n"),
        (pl.col("value") <= pl.col("last_value")).mean().mul(100.0).alias("pctile_season"),
    )

    # 52-week maximum and how long ago it was.
    yr = o.filter(pl.col("clean")).join(last.select("series_key", "_t"), on="series_key").filter(
        pl.col("period_end") > pl.col("_t") - timedelta(days=364)
    )
    peak = yr.sort(["series_key", "value", "period_end"]).group_by("series_key").agg(
        pl.col("value").last().alias("max_52w"),
        (pl.col("_t").last() - pl.col("period_end").last()).dt.total_days().cast(pl.Int64).alias("days_since_max_52w"),
    )

    rng = o.filter(pl.col("clean")).group_by("series_key").agg(
        pl.col("value").min().alias("_min"), pl.col("value").max().alias("_max"),
        pl.col("upper").max().alias("_umax"), pl.col("lower").min().alias("_lmin"),
    )

    out = (
        ident.join(last.rename({"_t": "last_value_period"}), on="series_key", how="left")
        .join(text, on="series_key", how="left")
        .join(newest, on="series_key", how="left")
        .join(refs.drop("_t"), on="series_key", how="left")
        .join(hstats, on="series_key", how="left")
        .join(seas, on="series_key", how="left")
        .join(peak, on="series_key", how="left")
        .join(rng, on="series_key", how="left")
        .join(_IND, on="indicator_id", how="left")
    )
    out = out.with_columns(
        _change(pl.col("_change"), pl.col("last_value"), pl.col("ref_7_value")).alias("change_7"),
        _change(pl.col("_change"), pl.col("last_value"), pl.col("ref_28_value")).alias("change_28"),
        pl.col("_change").alias("change_unit"),
        # Robust z: scaled MAD; when over half the history is one value (MAD 0), the scaled mean absolute
        # deviation instead (Iglewicz & Hoaglin); none when the history is flat.
        pl.when((pl.col("hist_n") >= 8) & (pl.col("_mad") > 0))
        .then((pl.col("last_value") - pl.col("_med")) / (1.4826 * pl.col("_mad")))
        .when((pl.col("hist_n") >= 8) & (pl.col("_meanad") > 0))
        .then((pl.col("last_value") - pl.col("_med")) / (1.2533 * pl.col("_meanad")))
        .otherwise(None).alias("z_hist"),
        pl.when(pl.col("hist_n") >= 8).then(pl.col("pctile_hist")).otherwise(None).alias("pctile_hist"),
        pl.when(pl.col("season_n") >= 3).then(pl.col("pctile_season")).otherwise(None).alias("pctile_season"),
        pl.when(pl.col("_zero").fill_null(True)).then(pl.min_horizontal(pl.lit(0.0), pl.col("_min"), pl.col("_lmin")))
        .otherwise(pl.min_horizontal(pl.col("_min"), pl.col("_lmin"))).alias("y_lo"),
        pl.max_horizontal(pl.col("_max"), pl.col("_umax")).alias("y_hi"),
        pl.coalesce(pl.col("last_as_of"), pl.col("_text_as_of")).alias("last_as_of"),
    ).with_columns(
        pl.when(pl.col("change_7").is_null()).then(pl.lit("unknown"))
        .when(pl.col("change_7") > pl.col("_eps")).then(pl.lit("rising"))
        .when(pl.col("change_7") < -pl.col("_eps")).then(pl.lit("falling"))
        .otherwise(pl.lit("flat")).alias("trend"),
        pl.when(pl.col("_lo").is_not_null()).then(pl.max_horizontal(pl.col("y_lo"), pl.col("_lo"))).otherwise(pl.col("y_lo")).alias("y_lo"),
        pl.when(pl.col("_hi").is_not_null()).then(pl.min_horizontal(pl.col("y_hi"), pl.col("_hi"))).otherwise(pl.col("y_hi")).alias("y_hi"),
    )
    return out.select([pl.col(c).cast(t) for c, t in STATS_SCHEMA.items()]).sort("series_key")
