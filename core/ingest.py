"""
Unified universal Hubverse forecast normalizer shared by local ParquetCacheManager and remote hub sync.

Handles every Hubverse submission dialect without hub-specific hardcoding:
- `reference_date` OR `origin_date` round identifiers
- Missing `horizon` derived from `(target_end_date - reference_date - horizon_offset_days) // 7`
- Missing `target_end_date` derived from `reference_date + 7 * horizon + horizon_offset_days`
- Extra task-ID dimensions (e.g. `age_group` in RSV) preserved cleanly across quantile/sample/pmf/peak outputs
- Explicit `quantile` rows, `median` fallback mapped to `0.5`, `sample` trajectories, non-peak `pmf` distributions
- Automatic 23-quantile extraction from `sample` trajectories for sample-only rounds (`flu-metrocast` 2026-27)
- Automatic season peak size & peak-week PMF extraction from long-horizon sample trajectories (`max_h >= 12` weeks)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import io
import logging
import os
from pathlib import Path
import re
import struct
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
import zlib

import polars as pl

from viz.core.calendar import CalendarSpec, DEFAULT_FLUSIGHT_CALENDAR, target_name_implies_monthly
from viz.core.metrics import STANDARD_23_QUANTILES
from viz.core.peaks import PEAK_SCHEMA, empty_peak_frame, extract_peak_rows, peak_targets_for, peak_quality_warnings, is_peak_target
from viz.core.yaml_lite import (
    MAX_METADATA_FILE_BYTES,
    MetadataTooLargeError,
    MetadataValidationError,
    validate_metadata_yaml_text,
)

logger = logging.getLogger("viz.core.ingest")

NULL_VALUES = ["", "NA", "null", "NaN", "None", "NULL"]

CORE_FORECAST_COLUMNS = [
    "reference_date",
    "target",
    "horizon",
    "location",
    "target_end_date",
    "output_type",
    "output_type_id",
    "value",
]
REQUIRED_INPUT_COLUMNS = ["target", "location", "output_type", "output_type_id", "value"]
STANDARD_RAW_COLS = frozenset({
    "model_id",
    "round_id",
    "reference_date",
    "origin_date",
    "forecast_date",
    "submission_date",
    "as_of",
    "target",
    "location",
    "location_name",
    "location_type",
    "geo_type",
    "geo_name",
    "horizon",
    "target_end_date",
    "output_type",
    "output_type_id",
    "value",
})

DERIVED_PEAK_MIN_HORIZONS = 12
DERIVED_PEAK_MIN_SAMPLES = 10

MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SAFE_MODEL_SEG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
RESERVED_MODEL_IDS = frozenset({"synthetic", "remote", "local", "merged", "all", "none"})
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE_EXTRACT_RE = re.compile(r"(?<!\d)(\d{4})[-_/](\d{2})[-_/](\d{2})(?!\d)")

MAX_TABLE_COLUMNS = 64
MAX_TABLE_ROWS = 5_000_000
MAX_PARQUET_FOOTER_BYTES = 16 * 1024 * 1024
MAX_SINGLE_MODEL_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
MAX_SINGLE_MODEL_ROUNDS = 500

CSV_SCHEMA_OVERRIDES: Dict[str, Any] = {
    "location": pl.String,
    "horizon": pl.String,
    "output_type_id": pl.String,
    "value": pl.String,
    "output_type": pl.String,
    "target": pl.String,
    "target_end_date": pl.String,
    "reference_date": pl.String,
    "origin_date": pl.String,
    "forecast_date": pl.String,
    "model_id": pl.String,
    "age_group": pl.String,
}

_STANDARD_COL_NAMES = frozenset({
    "model_id",
    "reference_date",
    "origin_date",
    "forecast_date",
    "target",
    "location",
    "horizon",
    "target_end_date",
    "output_type",
    "output_type_id",
    "value",
})


class SingleModelTooLargeError(ValueError):
    """Raised when a single-model upload or table exceeds decompression/row/column caps."""


class SingleModelIncompatibleError(ValueError):
    """Raised when a single-model upload is invalid, unreadable, or incompatible with target hub."""

    def __init__(self, message: str, *, suggested_hub: Optional[Dict[str, str]] = None):
        super().__init__(message)
        self.suggested_hub = suggested_hub


def validate_safe_model_segment(raw: Any) -> str:
    """Validate a raw model segment name for safe filesystem path construction (no traversal/slashes)."""
    clean = str(raw or "").strip()
    if (
        not clean
        or "/" in clean
        or "\\" in clean
        or ":" in clean
        or "\x00" in clean
        or ".." in clean
        or clean.startswith(".")
        or not SAFE_MODEL_SEG_RE.match(clean)
    ):
        raise ValueError("Invalid model identifier.")
    return clean


def validate_model_id(raw: Any) -> str:
    """Validate and normalize a user-chosen model ID for safe directory and identifier usage."""
    clean = str(raw or "").strip()
    if not clean or ".." in clean or not MODEL_ID_RE.match(clean):
        raise ValueError(
            "Model name must start with a letter or digit and use up to 64 characters from A-Z, 0-9, '.', '_', or '-'."
        )
    if clean.lower() in RESERVED_MODEL_IDS:
        raise ValueError(f"Model name '{clean}' is reserved; choose a different name.")
    return clean


def validate_iso_date_str(raw: Any) -> str:
    """Validate an exact `YYYY-MM-DD` calendar date string."""
    clean = str(raw or "").strip()
    if not ISO_DATE_RE.match(clean):
        raise ValueError("Invalid reference_date (expected YYYY-MM-DD).")
    datetime.strptime(clean, "%Y-%m-%d")
    return clean


class NormalizationError(Exception):
    """Raised when a forecast or truth table cannot be parsed or lacks required columns."""


@dataclass
class NormalizedForecast:
    quantiles: pl.DataFrame
    samples: pl.DataFrame
    pmf: pl.DataFrame
    peaks: pl.DataFrame
    info: Dict[str, Any]


def read_forecast_bytes(data: bytes, suffix: str) -> pl.DataFrame:
    if suffix.lower() == ".parquet":
        return pl.read_parquet(io.BytesIO(data))
    return pl.read_csv(
        io.BytesIO(data),
        schema_overrides={"location": pl.String, "output_type_id": pl.String, "value": pl.Float64},
        null_values=NULL_VALUES,
    )


def _as_iso_date(col: str, dtype: pl.DataType) -> pl.Expr:
    if dtype in (pl.Date, pl.Datetime) or isinstance(dtype, pl.Datetime):
        return pl.col(col).dt.strftime("%Y-%m-%d")
    return pl.col(col).cast(pl.String).str.strip_chars().str.slice(0, 10)


def _location_expr(pad_single_digit_fips: bool = True) -> pl.Expr:
    loc = pl.col("location").cast(pl.String).str.strip_chars()
    if pad_single_digit_fips:
        return (
            pl.when(loc.str.contains(r"^\d$"))
            .then(loc.str.zfill(2))
            .otherwise(loc)
            .alias("location")
        )
    return loc.alias("location")


def _derive_quantiles_from_samples(
    samples_df: pl.DataFrame,
    task_cols: List[str],
    quantile_levels: Sequence[float] = STANDARD_23_QUANTILES,
) -> pl.DataFrame:
    """Compute canonical quantiles per `(reference_date, target, location, horizon, ...)` from samples."""
    if samples_df.is_empty():
        return pl.DataFrame()
    aggs = [
        pl.col("value").cast(pl.Float64).quantile(float(q), interpolation="linear").alias(f"{float(q):.4f}")
        for q in quantile_levels
    ]
    wide = samples_df.group_by(task_cols, maintain_order=True).agg(aggs)
    q_cols = [f"{float(q):.4f}" for q in quantile_levels]
    long = wide.unpivot(
        index=task_cols,
        on=q_cols,
        variable_name="output_type_id",
        value_name="value",
    )
    return long.with_columns([
        pl.lit("quantile").alias("output_type"),
        pl.col("output_type_id").cast(pl.Float64).round(3),
        pl.col("value").cast(pl.Float64),
    ])


def _derive_peaks_from_samples(
    samples_df: pl.DataFrame,
    extra_cols: List[str],
    *,
    min_horizons: int = DERIVED_PEAK_MIN_HORIZONS,
    min_samples: int = DERIVED_PEAK_MIN_SAMPLES,
) -> pl.DataFrame:
    """
    When a sample-based model submits long joint trajectories (>= 12 horizons, >= 10 trajectories),
    derive season peak size quantiles (`peak <suffix>`) and peak week PMFs (`peak week <suffix>`).
    """
    if samples_df.is_empty():
        return empty_peak_frame()
    valid = samples_df.drop_nulls(["reference_date", "target", "location", "target_end_date", "output_type_id", "value"])
    if valid.is_empty():
        return empty_peak_frame()

    traj_group = ["reference_date", "target", "location"] + extra_cols
    traj_key = traj_group + ["output_type_id"]

    # Keep only trajectory groups covering >= min_horizons distinct weeks and >= min_samples trajectories
    counts = valid.group_by(traj_group).agg([
        pl.col("target_end_date").n_unique().alias("_n_weeks"),
        pl.col("output_type_id").n_unique().alias("_n_samples"),
    ]).filter(
        (pl.col("_n_weeks") >= min_horizons) & (pl.col("_n_samples") >= min_samples)
    )
    if counts.is_empty():
        return empty_peak_frame()

    eligible = valid.join(counts.select(traj_group), on=traj_group, how="semi")
    # For each individual sample trajectory, pick peak value and earliest week achieving that peak
    traj_peaks = (
        eligible.sort(traj_key + ["value", "target_end_date"], descending=[False] * len(traj_key) + [True, False])
        .group_by(traj_key, maintain_order=True)
        .agg([
            pl.col("value").first().cast(pl.Float64).alias("peak_val"),
            pl.col("target_end_date").first().cast(pl.String).alias("peak_week"),
        ])
    )
    if traj_peaks.is_empty():
        return empty_peak_frame()

    # Map base target -> (size_target, timing_target) using shared peak naming convention
    base_targets = sorted({str(t) for t in traj_peaks.get_column("target").unique().to_list()})
    size_name_map = {t: peak_targets_for(t)["size"] for t in base_targets if peak_targets_for(t)}
    timing_name_map = {t: peak_targets_for(t)["timing"] for t in base_targets if peak_targets_for(t)}
    if not size_name_map:
        return empty_peak_frame()

    # 1. Peak size quantiles across trajectories
    q_aggs = [pl.col("peak_val").quantile(float(q), interpolation="linear").alias(f"{float(q):.4f}") for q in STANDARD_23_QUANTILES]
    q_cols = [f"{float(q):.4f}" for q in STANDARD_23_QUANTILES]
    size_df = (
        traj_peaks.group_by(traj_group, maintain_order=True)
        .agg(q_aggs)
        .unpivot(index=traj_group, on=q_cols, variable_name="output_type_id", value_name="value")
        .with_columns([
            pl.col("target").replace_strict(size_name_map, return_dtype=pl.String).alias("target"),
            pl.lit("quantile").alias("output_type"),
            pl.col("output_type_id").cast(pl.Float64).round(4).cast(pl.String),
            pl.col("value").cast(pl.Float64),
        ])
    )

    # 2. Peak week PMF across trajectories
    n_by_group = traj_peaks.group_by(traj_group).agg(pl.len().cast(pl.Float64).alias("_n_traj"))
    timing_df = (
        traj_peaks.group_by(traj_group + ["peak_week"], maintain_order=True)
        .agg(pl.len().cast(pl.Float64).alias("_hits"))
        .join(n_by_group, on=traj_group, how="inner")
        .with_columns([
            pl.col("target").replace_strict(timing_name_map, return_dtype=pl.String).alias("target"),
            pl.lit("pmf").alias("output_type"),
            pl.col("peak_week").alias("output_type_id"),
            (pl.col("_hits") / pl.col("_n_traj")).alias("value"),
        ])
        .drop(["peak_week", "_hits", "_n_traj"])
    )

    schema = {**PEAK_SCHEMA, **{c: pl.String for c in extra_cols}}
    cols = ["reference_date", "location", "target", "output_type", "output_type_id", "value"] + extra_cols
    return pl.concat([timing_df.select(cols), size_df.select(cols)], how="vertical_relaxed").cast(schema)


def _monthly_targets(targets: Sequence[str], time_unit_for: Optional[Callable[[str], Optional[str]]]) -> List[str]:
    """Targets whose horizons step in calendar months: configured `time_unit` first, name heuristic otherwise."""
    out: List[str] = []
    for t in targets:
        unit: Optional[str] = None
        if time_unit_for is not None:
            try:
                unit = time_unit_for(t)
            except Exception:
                unit = None
        if unit:
            if str(unit).strip().lower().startswith("month"):
                out.append(t)
        elif target_name_implies_monthly(t):
            out.append(t)
    return out


def normalize_forecast_frame(
    df: pl.DataFrame,
    *,
    model: str,
    reference_date: str,
    calendar: Optional[CalendarSpec] = None,
    geo: Any = None,
    known_locations: Optional[Set[str]] = None,
    is_non_negative: Optional[Callable[[str], bool]] = None,
    derive_quantiles_from_samples: bool = True,
    derive_peaks_from_samples: bool = True,
    time_unit_for: Optional[Callable[[str], Optional[str]]] = None,
) -> NormalizedForecast:
    """
    Normalize a raw Hubverse forecast table (CSV or Parquet) into canonical quantiles, samples,
    PMFs, and season peaks, deriving missing horizons and optional sample summaries automatically.

    `time_unit_for(target)` returns the target's configured horizon unit ('week' / 'month'); when
    absent or empty, monthly targets are recognised by name (`mo ...`, `monthly ...`).
    """
    if df is None or df.is_empty():
        raise NormalizationError("file has no rows")

    # Map origin_date / forecast_date -> reference_date seamlessly (RespiCast / BDBV)
    if "reference_date" not in df.columns:
        if "origin_date" in df.columns:
            df = df.rename({"origin_date": "reference_date"})
        elif "forecast_date" in df.columns:
            df = df.rename({"forecast_date": "reference_date"})

    missing = [c for c in REQUIRED_INPUT_COLUMNS if c not in df.columns]
    if missing:
        raise NormalizationError(f"missing required columns {missing}")

    cal = calendar or DEFAULT_FLUSIGHT_CALENDAR
    pad_fips = True if geo is None else bool(getattr(geo, "uses_us_fips", False))
    warnings: List[str] = []
    fname = f"{reference_date}-{model}"

    if "model_id" in df.columns:
        ids = {str(x) for x in df.get_column("model_id").unique().to_list() if x is not None}
        if ids and ids != {model}:
            warnings.append(f"{fname}: model_id column {sorted(ids)} does not match folder '{model}'")

    extra_cols = sorted(c for c in df.columns if c not in STANDARD_RAW_COLS)

    exprs: List[pl.Expr] = [
        pl.col("target").cast(pl.String).str.strip_chars(),
        _location_expr(pad_single_digit_fips=pad_fips),
        pl.col("output_type").cast(pl.String).str.strip_chars().str.to_lowercase(),
        pl.col("output_type_id").cast(pl.String).str.strip_chars(),
        pl.col("value").cast(pl.Float64, strict=False),
    ]
    if "reference_date" in df.columns:
        exprs.append(_as_iso_date("reference_date", df.schema["reference_date"]).alias("reference_date"))
    else:
        exprs.append(pl.lit(reference_date).alias("reference_date"))
    if "target_end_date" in df.columns:
        exprs.append(_as_iso_date("target_end_date", df.schema["target_end_date"]).alias("target_end_date"))
    else:
        exprs.append(pl.lit(None, dtype=pl.String).alias("target_end_date"))
    if "horizon" in df.columns:
        exprs.append(pl.col("horizon").cast(pl.Int32, strict=False))
    else:
        exprs.append(pl.lit(None, dtype=pl.Int32).alias("horizon"))
    for ec in extra_cols:
        exprs.append(pl.col(ec).cast(pl.String).str.strip_chars())
    df = df.with_columns(exprs)

    ref_dates = {x for x in df.get_column("reference_date").unique().to_list() if x is not None}
    if ref_dates and ref_dates != {reference_date}:
        warnings.append(f"{fname}: reference_date column {sorted(ref_dates)[:3]} does not match the file name")

    all_targets = sorted({str(t) for t in df.get_column("target").unique().to_list() if t is not None})
    output_types = sorted({str(t) for t in df.get_column("output_type").unique().to_list() if t is not None})

    # Extract explicit season peak rows BEFORE deriving missing weekly horizons (peaks have no horizon)
    explicit_peaks = extract_peak_rows(
        df,
        reference_date,
        pad_single_digit_fips=pad_fips,
        extra_task_ids=extra_cols,
    )
    weekly_raw = df.filter(~pl.col("target").str.to_lowercase().str.starts_with("peak "))

    # Vectorized derivation of missing horizon or target_end_date on step-ahead rows (weekly & monthly)
    if not weekly_raw.is_empty():
        weekly_raw = weekly_raw.with_columns([
            pl.col("horizon").is_not_null().alias("_had_h"),
            (pl.col("target_end_date").is_not_null() & (pl.col("target_end_date") != "")).alias("_had_ted"),
        ])
        step_targets = [str(t) for t in weekly_raw.get_column("target").unique().to_list() if t is not None]
        monthly = _monthly_targets(step_targets, time_unit_for)
        is_monthly_target = pl.col("target").is_in(monthly) if monthly else pl.lit(False)
        has_null_h = weekly_raw.get_column("horizon").null_count() > 0
        has_null_ted = weekly_raw.filter(
            pl.col("target_end_date").is_null() | (pl.col("target_end_date") == "")
        ).height > 0

        if has_null_h and "target_end_date" in weekly_raw.columns:
            ref_dt = pl.col("reference_date").str.to_date("%Y-%m-%d", strict=False)
            ted_dt = pl.col("target_end_date").str.to_date("%Y-%m-%d", strict=False)
            # Weekly horizon via exact 7-day cadence
            adj = (ted_dt - ref_dt).dt.total_days() - int(cal.horizon_offset_days)
            h_est = (adj.cast(pl.Float64) / 7.0).round(0)
            weekly_h = pl.when((adj - h_est * 7.0).abs() <= 2.0).then(h_est.cast(pl.Int32)).otherwise(None)
            # Monthly horizon via calendar-month difference (accepting +/-4 day drift or matching month-ends)
            ref_base = ref_dt + pl.duration(days=int(cal.horizon_offset_days))
            m_delta = (
                (ted_dt.dt.year().cast(pl.Int32) - ref_base.dt.year().cast(pl.Int32)) * 12
                + (ted_dt.dt.month().cast(pl.Int32) - ref_base.dt.month().cast(pl.Int32))
            )
            both_eom = (
                ((ref_base + pl.duration(days=1)).dt.day() == 1)
                & ((ted_dt + pl.duration(days=1)).dt.day() == 1)
            )
            day_diff_ok = (ted_dt.dt.day().cast(pl.Int32) - ref_base.dt.day().cast(pl.Int32)).abs() <= 4
            monthly_h = pl.when(both_eom | day_diff_ok).then(m_delta).otherwise(None)
            derived_h = pl.when(is_monthly_target).then(monthly_h).otherwise(weekly_h)
            weekly_raw = weekly_raw.with_columns(
                pl.when(pl.col("horizon").is_null()).then(derived_h).otherwise(pl.col("horizon")).alias("horizon")
            )

        if has_null_ted:
            ref_dt = pl.col("reference_date").str.to_date("%Y-%m-%d", strict=False)
            weekly_ted = (
                ref_dt + pl.duration(days=pl.col("horizon").cast(pl.Int64) * 7 + int(cal.horizon_offset_days))
            ).dt.strftime("%Y-%m-%d")
            ref_base = ref_dt + pl.duration(days=int(cal.horizon_offset_days))
            ym0 = (
                ref_base.dt.year().cast(pl.Int32) * 12
                + (ref_base.dt.month().cast(pl.Int32) - 1)
                + pl.col("horizon").cast(pl.Int32)
            )
            tgt_y = (ym0 // 12)
            tgt_m = (ym0 % 12) + 1
            last_d = pl.date(tgt_y, tgt_m, 1).dt.month_end().dt.day().cast(pl.Int32)
            ref_is_eom = (ref_base + pl.duration(days=1)).dt.day() == 1
            tgt_d = pl.when(ref_is_eom).then(last_d).otherwise(pl.min_horizontal(ref_base.dt.day().cast(pl.Int32), last_d))
            monthly_ted = pl.date(tgt_y, tgt_m, tgt_d).dt.strftime("%Y-%m-%d")
            derived_ted = pl.when(is_monthly_target).then(monthly_ted).otherwise(weekly_ted)
            weekly_raw = weekly_raw.with_columns(
                pl.when(pl.col("target_end_date").is_null() | (pl.col("target_end_date") == ""))
                .then(derived_ted)
                .otherwise(pl.col("target_end_date"))
                .alias("target_end_date")
            )

        resolved = (
            pl.col("horizon").is_not_null()
            & pl.col("target_end_date").is_not_null()
            & (pl.col("target_end_date") != "")
        )
        n_unresolved = weekly_raw.filter((pl.col("_had_h") | pl.col("_had_ted")) & ~resolved).height

        # Drop unalignable step-ahead rows (off-cadence dates) plus pure scalar rows lacking both fields
        weekly_raw = weekly_raw.filter(resolved).drop(["_had_h", "_had_ted"])
        if n_unresolved:
            if weekly_raw.is_empty() and explicit_peaks.is_empty():
                raise NormalizationError(
                    f"could not derive horizon/target_end_date alignment for {n_unresolved} step-ahead row(s)"
                )
            warnings.append(
                f"{fname}: dropped {n_unresolved} step-ahead row(s) whose horizon/target_end_date could not be aligned"
            )

    task_key_cols = ["reference_date", "target", "location", "horizon", "target_end_date"] + extra_cols
    select_base = ["reference_date", "target", "horizon", "location", "target_end_date"] + extra_cols + ["output_type", "output_type_id", "value"]

    # 1. Explicit quantiles (plus RespiCast `median` rows where quantile 0.5 is absent)
    q_part = weekly_raw.filter(pl.col("output_type") == "quantile")
    if not q_part.is_empty():
        try:
            q_part = q_part.with_columns(pl.col("output_type_id").cast(pl.Float64, strict=False).round(3))
            if q_part.get_column("output_type_id").null_count() > 0:
                bad_cnt = q_part.get_column("output_type_id").null_count()
                raise ValueError(f"{bad_cnt} non-numeric quantile output_type_id values")
        except Exception as exc:
            raise NormalizationError(f"quantile levels are not numeric ({exc})") from exc
        q_part = q_part.select(select_base)

    med_part = weekly_raw.filter(pl.col("output_type") == "median")
    if not med_part.is_empty():
        med_rows = med_part.with_columns([
            pl.lit("quantile").alias("output_type"),
            pl.lit(0.5, dtype=pl.Float64).alias("output_type_id"),
        ]).select(select_base)
        if not q_part.is_empty():
            existing_med = q_part.filter((pl.col("output_type_id") - 0.5).abs() < 1e-6).select(task_key_cols).unique()
            med_rows = med_rows.join(existing_med, on=task_key_cols, how="anti")
            if not med_rows.is_empty():
                q_part = pl.concat([q_part, med_rows], how="vertical_relaxed")
        else:
            q_part = med_rows

    # 2. Sample trajectories
    s_raw = weekly_raw.filter(pl.col("output_type") == "sample")
    sample_cols = ["reference_date", "target", "horizon", "location", "target_end_date"] + extra_cols + ["output_type_id", "value"]
    samples_df = (
        s_raw.select(sample_cols).with_columns(pl.col("value").cast(pl.Float32))
        if not s_raw.is_empty()
        else pl.DataFrame(schema={
            "reference_date": pl.String, "target": pl.String, "horizon": pl.Int32,
            "location": pl.String, "target_end_date": pl.String,
            **{c: pl.String for c in extra_cols},
            "output_type_id": pl.String, "value": pl.Float32,
        })
    )

    # Derive canonical quantiles from sample trajectories when tasks lack explicit quantiles
    derived_from_samples: Set[str] = set()
    if derive_quantiles_from_samples and not samples_df.is_empty():
        s_for_q = samples_df.drop_nulls(task_key_cols + ["value"])
        if not q_part.is_empty():
            existing_tasks = q_part.select(task_key_cols).unique()
            s_for_q = s_for_q.join(existing_tasks, on=task_key_cols, how="anti")
        if not s_for_q.is_empty():
            derived_q = _derive_quantiles_from_samples(s_for_q, task_key_cols).select(select_base)
            if not derived_q.is_empty():
                derived_from_samples.update(
                    str(t) for t in derived_q.get_column("target").unique().to_list() if t is not None
                )
                q_part = pl.concat([q_part, derived_q], how="vertical_relaxed") if not q_part.is_empty() else derived_q

    if q_part.is_empty():
        q_part = pl.DataFrame(schema={
            "reference_date": pl.String, "target": pl.String, "horizon": pl.Int32,
            "location": pl.String, "target_end_date": pl.String,
            **{c: pl.String for c in extra_cols},
            "output_type": pl.String, "output_type_id": pl.Float64, "value": pl.Float64,
        })

    # 3. Weekly categorical/ordinal PMF forecasts
    pmf_raw = weekly_raw.filter(pl.col("output_type") == "pmf")
    pmf_cols = ["reference_date", "target", "horizon", "location", "target_end_date"] + extra_cols + ["output_type_id", "value"]
    pmf_df = (
        pmf_raw.select(pmf_cols)
        if not pmf_raw.is_empty()
        else pl.DataFrame(schema={
            "reference_date": pl.String, "target": pl.String, "horizon": pl.Int32,
            "location": pl.String, "target_end_date": pl.String,
            **{c: pl.String for c in extra_cols},
            "output_type_id": pl.String, "value": pl.Float64,
        })
    )
    if not pmf_df.is_empty():
        sums = pmf_df.group_by(["target", "location", "horizon"] + extra_cols).agg(
            pl.col("value").sum().alias("_s"),
            pl.len().alias("_n"),
        )
        bad_pmf = sums.filter(((pl.col("_n") >= 2) & ((pl.col("_s") - 1.0).abs() > 0.01)) | (pl.col("_s") > 1.01)).height
        if bad_pmf:
            warnings.append(f"{fname}: {bad_pmf} PMF tasks do not sum to 1")
        if pmf_df.filter(pl.col("value") < 0).height:
            warnings.append(f"{fname}: negative PMF probabilities")

    # 4. Derive season peaks from long-horizon sample trajectories when explicit peak targets aren't present
    peaks_df = explicit_peaks
    if derive_peaks_from_samples and not samples_df.is_empty():
        derived_peaks = _derive_peaks_from_samples(samples_df, extra_cols)
        if not derived_peaks.is_empty():
            if peaks_df.is_empty():
                peaks_df = derived_peaks
            else:
                existing_pk = peaks_df.select(["reference_date", "location", "target"] + [c for c in extra_cols if c in peaks_df.columns]).unique()
                extra_derived = derived_peaks.join(
                    existing_pk,
                    on=["reference_date", "location", "target"] + [c for c in extra_cols if c in peaks_df.columns],
                    how="anti",
                )
                if not extra_derived.is_empty():
                    peaks_df = pl.concat([peaks_df, extra_derived], how="diagonal_relaxed")

    warnings.extend(peak_quality_warnings(peaks_df, fname))
    peak_targets = sorted({str(t) for t in peaks_df.get_column("target").unique().to_list()}) if peaks_df.height else []

    q_targets = sorted({str(t) for t in q_part.get_column("target").unique().to_list()}) if q_part.height else []
    pmf_targets = sorted({str(t) for t in pmf_df.get_column("target").unique().to_list()}) if pmf_df.height else []

    info: Dict[str, Any] = {
        "targets": sorted(set(q_targets) | set(pmf_targets)),
        "quantile_targets": q_targets,
        "pmf_targets": pmf_targets,
        "all_targets": all_targets,
        "output_types": output_types,
        "extra_task_ids": extra_cols,
        "derived_from_samples": sorted(derived_from_samples),
        "rows": q_part.height,
        "sample_rows": samples_df.height,
        "pmf_rows": pmf_df.height,
        "warnings": warnings,
        "peak": peaks_df,
        "peak_targets": peak_targets,
    }

    if not q_part.is_empty():
        task_cols = ["target", "location", "horizon", "target_end_date"] + extra_cols
        levels = q_part.group_by("target").agg(pl.col("output_type_id").n_unique().alias("n"))
        info["quantile_levels"] = {r[0]: int(r[1]) for r in levels.iter_rows()}

        null_vals = q_part.get_column("value").null_count()
        if null_vals:
            warnings.append(f"{fname}: {null_vals} quantile values are missing")

        if q_part.select(task_cols + ["output_type_id"]).is_duplicated().any():
            warnings.append(f"{fname}: duplicate quantile rows for the same task")

        crossing = (
            q_part.drop_nulls("value")
            .sort(task_cols + ["output_type_id"], nulls_last=True)
            .group_by(task_cols, maintain_order=True)
            .agg((pl.col("value").diff() < -1e-9).any().alias("crossed"))
            .get_column("crossed")
            .sum()
        )
        if crossing:
            warnings.append(f"{fname}: {crossing} forecast tasks have crossing (non-monotone) quantiles")

        if is_non_negative is not None:
            neg_targets = [t for t in q_targets if is_non_negative(t)]
            if neg_targets:
                n_neg = q_part.filter(pl.col("target").is_in(neg_targets) & (pl.col("value") < 0)).height
                if n_neg:
                    warnings.append(f"{fname}: {n_neg} negative values for non-negative targets")

        if known_locations:
            locs = {str(x) for x in q_part.get_column("location").unique().to_list()}
            unknown = sorted(locs - known_locations)
            if unknown:
                warnings.append(f"{fname}: unknown location codes {unknown[:5]}")

    if known_locations and not pmf_df.is_empty():
        pmf_locs = {str(x) for x in pmf_df.get_column("location").unique().to_list()}
        unknown_pmf = sorted(pmf_locs - known_locations)
        if unknown_pmf:
            warnings.append(f"{fname}: unknown location codes {unknown_pmf[:5]}")

    return NormalizedForecast(
        quantiles=q_part,
        samples=samples_df,
        pmf=pmf_df,
        peaks=peaks_df,
        info=info,
    )


def _read_tcompact_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    val = 0
    shift = 0
    n = len(buf)
    while pos < n:
        byte = buf[pos]
        pos += 1
        val |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return val, pos
        shift += 7
        if shift > 63:
            raise ValueError("Truncated/overflow varint in Parquet footer")
    raise ValueError("Unexpected EOF in Parquet footer")


def _unzigzag(v: int) -> int:
    return (v >> 1) ^ -(v & 1)


def _skip_tcompact_field(buf: bytes, pos: int, ftype: int) -> int:
    if ftype in (1, 2):
        return pos
    if ftype == 3:
        return pos + 1
    if ftype in (4, 5, 6):
        _, pos = _read_tcompact_varint(buf, pos)
        return pos
    if ftype == 7:
        return pos + 8
    if ftype == 8:
        sz, pos = _read_tcompact_varint(buf, pos)
        if sz < 0 or pos + sz > len(buf):
            raise ValueError("Invalid binary field in Parquet footer")
        return pos + sz
    if ftype in (9, 10):
        hb = buf[pos]
        pos += 1
        cnt = hb >> 4
        et = hb & 0x0F
        if cnt == 15:
            cnt, pos = _read_tcompact_varint(buf, pos)
        for _ in range(cnt):
            pos = _skip_tcompact_field(buf, pos, et)
        return pos
    if ftype == 11:
        cnt, pos = _read_tcompact_varint(buf, pos)
        if cnt > 0:
            kv = buf[pos]
            pos += 1
            kt = kv >> 4
            vt = kv & 0x0F
            for _ in range(cnt):
                pos = _skip_tcompact_field(buf, pos, kt)
                pos = _skip_tcompact_field(buf, pos, vt)
        return pos
    if ftype == 12:
        last = 0
        while pos < len(buf):
            tag = buf[pos]
            pos += 1
            if tag == 0:
                return pos
            delta = tag >> 4
            ft = tag & 0x0F
            if delta == 0:
                z, pos = _read_tcompact_varint(buf, pos)
                last = _unzigzag(z)
            else:
                last += delta
            pos = _skip_tcompact_field(buf, pos, ft)
        raise ValueError("Unterminated struct in Parquet footer")
    raise ValueError(f"Unsupported Thrift type {ftype}")


def inspect_parquet_limits(
    path: Path,
    *,
    max_columns: int = MAX_TABLE_COLUMNS,
    max_rows: int = MAX_TABLE_ROWS,
    max_uncompressed_bytes: int = MAX_SINGLE_MODEL_UNCOMPRESSED_BYTES,
) -> Dict[str, int]:
    """
    Validate a Parquet file's Thrift footer before Polars loads row data to stop compression/RLE/wide-column bombs.
    Returns `{"columns": ..., "rows": ..., "uncompressed_bytes": ...}` on success.
    """
    try:
        fsize = path.stat().st_size
    except OSError as exc:
        raise SingleModelIncompatibleError("Uploaded Parquet file could not be read.") from exc
    if fsize < 12:
        raise SingleModelIncompatibleError(f"'{path.name}' is not a valid Parquet file.")

    try:
        with open(path, "rb") as f:
            f.seek(fsize - 8)
            tail = f.read(8)
            if len(tail) != 8 or tail[4:8] != b"PAR1":
                raise SingleModelIncompatibleError(f"'{path.name}' is missing Parquet footer magic.")
            footer_len = struct.unpack("<I", tail[:4])[0]
            if footer_len <= 0 or footer_len > MAX_PARQUET_FOOTER_BYTES or footer_len + 12 > fsize:
                raise SingleModelTooLargeError(f"Parquet metadata footer in '{path.name}' is invalid or too large.")
            f.seek(fsize - 8 - footer_len)
            meta = f.read(footer_len)
    except (SingleModelTooLargeError, SingleModelIncompatibleError):
        raise
    except OSError as exc:
        raise SingleModelIncompatibleError(f"Could not inspect Parquet file '{path.name}'.") from exc

    pos = 0
    last = 0
    num_rows = 0
    total_uncomp = 0
    n = len(meta)
    try:
        while pos < n:
            tag = meta[pos]
            pos += 1
            if tag == 0:
                break
            delta = tag >> 4
            ft = tag & 0x0F
            if delta == 0:
                z, pos = _read_tcompact_varint(meta, pos)
                last = _unzigzag(z)
            else:
                last += delta
            if last == 3 and ft == 6:
                z, pos = _read_tcompact_varint(meta, pos)
                num_rows = _unzigzag(z)
            elif last == 4 and ft == 9:
                hb = meta[pos]
                pos += 1
                cnt = hb >> 4
                et = hb & 0x0F
                if cnt == 15:
                    cnt, pos = _read_tcompact_varint(meta, pos)
                for _ in range(cnt):
                    rlast = 0
                    while pos < n:
                        rtag = meta[pos]
                        pos += 1
                        if rtag == 0:
                            break
                        rdelta = rtag >> 4
                        rft = rtag & 0x0F
                        if rdelta == 0:
                            rz, pos = _read_tcompact_varint(meta, pos)
                            rlast = _unzigzag(rz)
                        else:
                            rlast += rdelta
                        if rlast == 2 and rft == 6:
                            uz, pos = _read_tcompact_varint(meta, pos)
                            total_uncomp += max(0, _unzigzag(uz))
                        else:
                            pos = _skip_tcompact_field(meta, pos, rft)
            else:
                pos = _skip_tcompact_field(meta, pos, ft)
    except Exception as exc:
        logger.warning("Corrupt Parquet footer in %s: %s", path.name, exc)
        raise SingleModelIncompatibleError(f"Could not read Parquet metadata in '{path.name}'.") from exc

    if num_rows > max_rows:
        raise SingleModelTooLargeError(f"'{path.name}' exceeds the {max_rows:,} row limit.")
    if total_uncomp > max_uncompressed_bytes:
        raise SingleModelTooLargeError(
            f"Uncompressed size of '{path.name}' exceeds {max_uncompressed_bytes // (1024 * 1024)} MB limit."
        )

    try:
        schema = pl.scan_parquet(path).collect_schema()
        num_cols = len(schema)
    except Exception as exc:
        logger.warning("Parquet schema read failed for %s: %s", path.name, exc)
        raise SingleModelIncompatibleError(f"Could not read Parquet schema in '{path.name}'.") from exc

    if num_cols > max_columns:
        raise SingleModelTooLargeError(f"'{path.name}' has {num_cols} columns (limit is {max_columns}).")

    return {"columns": num_cols, "rows": int(num_rows), "uncompressed_bytes": int(total_uncomp)}


def decompress_gzip_bounded(src_path: Path, dst_path: Path, *, max_bytes: int) -> int:
    """Decompress a `.gz` file streaming chunk-by-chunk while enforcing a strict output byte cap."""
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    written = 0
    try:
        with open(src_path, "rb") as fin, open(dst_path, "wb") as fout:
            while True:
                chunk = fin.read(65536)
                if not chunk:
                    break
                out = decomp.decompress(chunk, max_length=max(1, max_bytes - written + 1))
                written += len(out)
                if written > max_bytes or decomp.unconsumed_tail:
                    raise SingleModelTooLargeError(
                        f"Decompressed '{src_path.name}' exceeds {max_bytes // (1024 * 1024)} MB limit."
                    )
                if out:
                    fout.write(out)
            tail = decomp.flush(max(1, max_bytes - written + 1))
            written += len(tail)
            if written > max_bytes:
                raise SingleModelTooLargeError(
                    f"Decompressed '{src_path.name}' exceeds {max_bytes // (1024 * 1024)} MB limit."
                )
            if tail:
                fout.write(tail)
    except (SingleModelTooLargeError, SingleModelIncompatibleError):
        dst_path.unlink(missing_ok=True)
        raise
    except zlib.error as exc:
        dst_path.unlink(missing_ok=True)
        logger.warning("Corrupt gzip stream in %s: %s", src_path.name, exc)
        raise SingleModelIncompatibleError(f"'{src_path.name}' is not a valid gzip CSV file.") from exc
    except OSError as exc:
        dst_path.unlink(missing_ok=True)
        logger.warning("I/O error reading gzip CSV %s: %s", src_path.name, exc)
        raise SingleModelIncompatibleError(f"Could not read compressed CSV '{src_path.name}'.") from exc
    return written


def _extract_date_from_relpath(rel_parts: Tuple[str, ...]) -> Optional[str]:
    """Check filename first, then enclosing folders (excluding top `forecasts/`), for YYYY-MM-DD."""
    for seg in reversed(rel_parts):
        for m in _DATE_EXTRACT_RE.finditer(seg):
            cand = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
            try:
                datetime.strptime(cand, "%Y-%m-%d")
                return cand
            except ValueError:
                continue
    return None


def _normalize_raw_columns(df: pl.DataFrame) -> pl.DataFrame:
    rename_map: Dict[str, str] = {}
    used: Set[str] = set()
    for col in df.columns:
        stripped = col.strip()
        low = stripped.lower()
        target_name = low if low in _STANDARD_COL_NAMES else stripped
        if target_name in used:
            continue
        used.add(target_name)
        if target_name != col:
            rename_map[col] = target_name
    return df.rename(rename_map) if rename_map else df


def _read_forecast_table(path: Path, scratch_dir: Path, *, max_uncompressed_bytes: int, rel_name: str) -> pl.DataFrame:
    low = path.name.lower()
    if low.endswith(".parquet"):
        inspect_parquet_limits(path, max_uncompressed_bytes=max_uncompressed_bytes)
        return pl.read_parquet(path)

    csv_path = path
    temp_csv: Optional[Path] = None
    try:
        if low.endswith(".csv.gz"):
            temp_csv = scratch_dir / f".gunzip_{os.getpid()}_{abs(hash(rel_name)) & 0xFFFFFFFF}.csv"
            decompress_gzip_bounded(path, temp_csv, max_bytes=max_uncompressed_bytes)
            csv_path = temp_csv
        elif not low.endswith(".csv"):
            raise SingleModelIncompatibleError(f"Unsupported forecast file format '{path.name}'.")

        try:
            with open(csv_path, "rb") as f:
                header_line = f.readline(65536).decode("utf-8", errors="replace")
            if header_line and header_line.count(",") + 1 > MAX_TABLE_COLUMNS:
                raise SingleModelTooLargeError(f"'{rel_name}' exceeds the {MAX_TABLE_COLUMNS} column limit.")
        except (SingleModelTooLargeError, SingleModelIncompatibleError):
            raise
        except OSError as exc:
            raise SingleModelIncompatibleError(f"Could not read '{rel_name}'.") from exc

        try:
            df = pl.read_csv(
                csv_path,
                schema_overrides=CSV_SCHEMA_OVERRIDES,
                null_values=NULL_VALUES,
                infer_schema_length=200,
                ignore_errors=False,
            )
        except Exception:
            df = pl.read_csv(csv_path, infer_schema_length=0, null_values=NULL_VALUES)
        if len(df.columns) > MAX_TABLE_COLUMNS:
            raise SingleModelTooLargeError(f"'{rel_name}' exceeds the {MAX_TABLE_COLUMNS} column limit.")
        return df
    finally:
        if temp_csv is not None:
            temp_csv.unlink(missing_ok=True)


def _suggest_hub_for_targets(raw_targets: Set[str], mgr: Any, exclude_hub_id: Optional[str]) -> Optional[Dict[str, str]]:
    if mgr is None or not raw_targets:
        return None
    remote_store = getattr(mgr, "remote_store", None)
    if remote_store is None:
        return None
    best: Optional[Tuple[int, str, str]] = None
    try:
        synced_ids = list(remote_store.synced_hub_ids())
    except Exception:
        return None
    for rid in synced_ids:
        ws_id = f"remote_{rid}"
        if ws_id == exclude_hub_id:
            continue
        try:
            rt = set(remote_store.hub_targets(rid))
        except Exception:
            rt = set()
        overlap = len(raw_targets & rt)
        if overlap <= 0:
            continue
        spec = remote_store.get_spec(rid)
        label = (spec.label or spec.short_label or rid) if spec else rid
        enabled_bonus = 1 if remote_store.is_enabled(rid) else 0
        cand = (overlap * 10 + enabled_bonus, ws_id, str(label))
        if best is None or cand[0] > best[0]:
            best = cand
    return {"id": best[1], "label": best[2]} if best else None


def _dir_bytes_total(root: Path) -> int:
    total = 0
    for r, _, files in os.walk(root):
        for fn in files:
            try:
                total += (Path(r) / fn).stat().st_size
            except OSError:
                pass
    return total


def _atomic_write_text_core(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(f".tmp.{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def ingest_single_model(
    staging_dir: Path,
    out_dir: Path,
    *,
    model_id: str,
    ctx: Any,
    mgr: Any = None,
    max_uncompressed_bytes: int = MAX_SINGLE_MODEL_UNCOMPRESSED_BYTES,
) -> Dict[str, Any]:
    """
    Validate, split by reference_date, normalize against `ctx`, and build consolidated
    Parquet caches for a single-model upload (mode-agnostic core domain logic).
    """
    clean_mid = validate_model_id(model_id)
    fc_root = staging_dir / "forecasts"
    if not fc_root.is_dir():
        raise SingleModelIncompatibleError("No forecast files found in upload.")

    source_files = sorted(
        p for p in fc_root.rglob("*")
        if p.is_file()
        and not p.name.startswith(".")
        and (
            p.name.lower().endswith(".parquet")
            or p.name.lower().endswith(".csv")
            or p.name.lower().endswith(".csv.gz")
        )
    )
    if not source_files:
        raise SingleModelIncompatibleError("No .parquet, .csv, or .csv.gz forecast files found.")

    optional_meta_file: Optional[Path] = None
    optional_meta_parsed: Optional[Dict[str, Any]] = None
    optional_meta_raw: Optional[str] = None
    for cand_name in ("metadata.yml", "metadata.yaml", "metadata.json"):
        cand_path = staging_dir / cand_name
        if cand_path.is_file():
            optional_meta_file = cand_path
            break
    if optional_meta_file is not None:
        raw_bytes = optional_meta_file.read_bytes()
        if len(raw_bytes) > MAX_METADATA_FILE_BYTES:
            raise SingleModelTooLargeError(f"Metadata file exceeds {MAX_METADATA_FILE_BYTES // 1024} KB limit.")
        try:
            optional_meta_raw = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise SingleModelIncompatibleError("Metadata file is not valid UTF-8 text.") from exc
        try:
            optional_meta_parsed = validate_metadata_yaml_text(optional_meta_raw)
        except MetadataTooLargeError as exc:
            raise SingleModelTooLargeError(str(exc)) from exc
        except MetadataValidationError as exc:
            raise SingleModelIncompatibleError(str(exc)) from exc

    per_round_frames: Dict[str, List[pl.DataFrame]] = {}
    all_raw_targets: Set[str] = set()
    all_raw_model_ids: Set[str] = set()
    total_rows = 0

    for f in source_files:
        rel = f.relative_to(fc_root).as_posix()
        rel_parts = tuple(f.relative_to(fc_root).parts)
        try:
            df = _read_forecast_table(
                f, staging_dir, max_uncompressed_bytes=max_uncompressed_bytes, rel_name=rel
            )
        except (SingleModelTooLargeError, SingleModelIncompatibleError):
            raise
        except Exception as exc:
            logger.warning("Unreadable uploaded forecast file %s: %s", rel, exc)
            raise SingleModelIncompatibleError(f"Could not read forecast file '{rel}'.") from exc

        if df.is_empty():
            continue
        total_rows += df.height
        if total_rows > MAX_TABLE_ROWS:
            raise SingleModelTooLargeError(f"Upload exceeds the {MAX_TABLE_ROWS:,} row limit.")

        df = _normalize_raw_columns(df)

        if "model_id" in df.columns:
            mids = {
                str(v).strip()
                for v in df.get_column("model_id").drop_nulls().unique().to_list()
                if str(v).strip()
            }
            all_raw_model_ids.update(mids)
            if len(all_raw_model_ids) > 1:
                preview = ", ".join(sorted(all_raw_model_ids)[:3])
                raise SingleModelIncompatibleError(
                    f"Uploaded files contain multiple model_id values ({preview}). "
                    "Single-model upload accepts one model at a time — use Whole hub for multi-model folders."
                )

        if "target" in df.columns:
            all_raw_targets.update(
                str(v).strip()
                for v in df.get_column("target").drop_nulls().unique().to_list()
                if str(v).strip()
            )

        date_col = next((c for c in ("reference_date", "origin_date", "forecast_date") if c in df.columns), None)
        if date_col and date_col != "reference_date":
            df = df.rename({date_col: "reference_date"})

        fallback_date = _extract_date_from_relpath(rel_parts)
        if "reference_date" in df.columns:
            dtype = df.schema["reference_date"]
            if dtype in (pl.Date, pl.Datetime) or isinstance(dtype, pl.Datetime):
                df = df.with_columns(pl.col("reference_date").dt.strftime("%Y-%m-%d").alias("reference_date"))
            else:
                df = df.with_columns(
                    pl.col("reference_date")
                    .cast(pl.String)
                    .str.strip_chars()
                    .str.extract(r"(?:^|[^\d])(\d{4}[-_/]\d{2}[-_/]\d{2})(?:[^\d]|$)", 1)
                    .str.replace_all(r"[_/]", "-")
                    .str.to_date("%Y-%m-%d", strict=False)
                    .dt.strftime("%Y-%m-%d")
                    .alias("reference_date")
                )
            if fallback_date is not None:
                df = df.with_columns(
                    pl.when(pl.col("reference_date").is_null() | (pl.col("reference_date") == ""))
                    .then(pl.lit(fallback_date))
                    .otherwise(pl.col("reference_date"))
                    .alias("reference_date")
                )
        else:
            if fallback_date is None:
                raise SingleModelIncompatibleError(
                    f"Could not determine forecast reference_date for '{rel}'. "
                    "Add a reference_date column or include YYYY-MM-DD in the filename or folder."
                )
            df = df.with_columns(pl.lit(fallback_date).alias("reference_date"))

        valid_dates_df = df.filter(pl.col("reference_date").is_not_null() & (pl.col("reference_date") != ""))
        if valid_dates_df.is_empty():
            raise SingleModelIncompatibleError(
                f"No valid forecast reference_date found in '{rel}' (expected YYYY-MM-DD)."
            )

        for (rdate,), sub in valid_dates_df.group_by(["reference_date"], maintain_order=True):
            r_str = str(rdate)[:10]
            per_round_frames.setdefault(r_str, []).append(sub)
            if len(per_round_frames) > MAX_SINGLE_MODEL_ROUNDS:
                raise SingleModelTooLargeError(
                    f"Single-model upload exceeds maximum of {MAX_SINGLE_MODEL_ROUNDS} forecast rounds."
                )

    if not per_round_frames:
        raise SingleModelIncompatibleError("Uploaded forecast files contain zero valid forecast rows.")

    hub_targets: Set[str] = set()
    try:
        hub_targets = set(ctx.config.get_targets() or ())
    except Exception:
        hub_targets = set()
    if hub_targets and all_raw_targets and not (all_raw_targets & hub_targets):
        suggested = _suggest_hub_for_targets(all_raw_targets, mgr, getattr(ctx, "hub_id", None))
        sample_tgts = ", ".join(sorted(all_raw_targets)[:3])
        hub_label = getattr(ctx, "display_label", None) or getattr(ctx, "hub_id", "selected hub")
        if suggested:
            msg = f"Targets in your upload ({sample_tgts}) do not match {hub_label}. They match {suggested['label']}."
        else:
            msg = f"Targets in your upload ({sample_tgts}) do not match {hub_label}."
        raise SingleModelIncompatibleError(msg, suggested_hub=suggested)

    cal = ctx.loader.get_calendar()
    geo = ctx.loader.get_geo_graph()
    locs_map = ctx.loader.get_locations() or {}
    known_locs: Set[str] = set(locs_map.keys()) if locs_map else set()

    cache_dir = out_dir / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    q_dfs: List[pl.DataFrame] = []
    s_dfs: List[pl.DataFrame] = []
    p_dfs: List[pl.DataFrame] = []
    pk_dfs: List[pl.DataFrame] = []
    all_targets: Set[str] = set()
    q_targets: Set[str] = set()
    pmf_targets: Set[str] = set()
    pk_targets: Set[str] = set()
    output_types: Set[str] = set()
    extra_task_ids: Set[str] = set()
    derived_targets: Set[str] = set()
    warnings: List[str] = []
    norm_locations: Set[str] = set()
    valid_dates: List[str] = []
    peak_dates: Set[str] = set()

    for ref_date in sorted(per_round_frames.keys()):
        raw_round = pl.concat(per_round_frames[ref_date], how="diagonal_relaxed")
        try:
            nf = normalize_forecast_frame(
                raw_round,
                model=clean_mid,
                reference_date=ref_date,
                calendar=cal,
                geo=geo,
                known_locations=known_locs or None,
                is_non_negative=ctx.config.is_target_non_negative,
                derive_quantiles_from_samples=True,
                derive_peaks_from_samples=True,
                time_unit_for=ctx.config.get_target_time_unit,
            )
        except NormalizationError as exc:
            raise SingleModelIncompatibleError(f"Round {ref_date}: {exc}") from exc

        warnings.extend(nf.info.get("warnings") or [])
        all_targets.update(nf.info.get("all_targets") or [])
        q_targets.update(nf.info.get("quantile_targets") or [])
        pmf_targets.update(nf.info.get("pmf_targets") or [])
        pk_targets.update(nf.info.get("peak_targets") or [])
        output_types.update(nf.info.get("output_types") or [])
        extra_task_ids.update(nf.info.get("extra_task_ids") or [])
        derived_targets.update(nf.info.get("derived_from_samples") or [])

        has_any_round_rows = False
        if not nf.quantiles.is_empty():
            q_dfs.append(nf.quantiles)
            has_any_round_rows = True
            norm_locations.update(str(x) for x in nf.quantiles.get_column("location").unique().to_list() if x is not None)
        if not nf.samples.is_empty():
            s_dfs.append(nf.samples)
            has_any_round_rows = True
            norm_locations.update(str(x) for x in nf.samples.get_column("location").unique().to_list() if x is not None)
        if not nf.pmf.is_empty():
            p_dfs.append(nf.pmf)
            has_any_round_rows = True
            norm_locations.update(str(x) for x in nf.pmf.get_column("location").unique().to_list() if x is not None)
        if not nf.peaks.is_empty():
            pk_dfs.append(nf.peaks)
            has_any_round_rows = True
            peak_dates.add(ref_date)
            norm_locations.update(str(x) for x in nf.peaks.get_column("location").unique().to_list() if x is not None)

        if has_any_round_rows:
            valid_dates.append(ref_date)

    if not valid_dates:
        raise SingleModelIncompatibleError("No usable forecast rows remained after normalization.")

    if known_locs and norm_locations and not (norm_locations & known_locs):
        sample_up = ", ".join(sorted(norm_locations)[:4])
        sample_hub = ", ".join(sorted(known_locs)[:4])
        hub_label = getattr(ctx, "display_label", None) or getattr(ctx, "hub_id", "selected hub")
        raise SingleModelIncompatibleError(
            f"Location codes in your upload ({sample_up}) do not match {hub_label} (e.g. {sample_hub})."
        )

    def _write_cache_pq(name: str, parts: List[pl.DataFrame]) -> None:
        if not parts:
            return
        df_cat = pl.concat(parts, how="diagonal_relaxed")
        dest = cache_dir / name
        df_cat.write_parquet(dest, compression="zstd")
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass

    _write_cache_pq("quantiles.parquet", q_dfs)
    _write_cache_pq("samples.parquet", s_dfs)
    _write_cache_pq("pmf.parquet", p_dfs)
    _write_cache_pq("peak.parquet", pk_dfs)

    if optional_meta_raw is not None:
        _atomic_write_text_core(out_dir / "metadata.yml", optional_meta_raw)

    weekly_targets = sorted(t for t in (q_targets | pmf_targets | all_targets) if not is_peak_target(t))
    seasons = sorted({cal.season_for_date(d) for d in valid_dates})
    total_bytes = _dir_bytes_total(out_dir)

    return {
        "model_id": clean_mid,
        "dates": sorted(valid_dates),
        "seasons": seasons,
        "targets": weekly_targets,
        "output_types": sorted(output_types or {"quantile"}),
        "extra_task_ids": sorted(extra_task_ids),
        "has_samples": bool(s_dfs),
        "has_pmf": bool(p_dfs),
        "from_samples": bool(derived_targets),
        "peak_targets": sorted(pk_targets),
        "peak_dates": sorted(peak_dates),
        "has_metadata": optional_meta_parsed is not None,
        "warnings": sorted(set(warnings))[:50],
        "file_count": len(valid_dates),
        "bytes": total_bytes,
    }
