"""
Column contracts for the indicator store, and the helper adapters use to meet them.

One long observations table holds every number: a row is one value of one series for one period.
A series is (source, indicator, pathogen, place, strata); its key is those five joined by "|", so
it is stable across rebuilds, readable in a URL or a log, and parseable without a lookup.

Adapters emit RAW_SCHEMA (places still in the source's own coding); the store resolves places,
validates, and writes OBS_SCHEMA.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

import polars as pl

STORE_SCHEMA_VERSION = 3  # bump when a stored file's columns change (3: places population_year/source)

# What adapters produce. place_scheme/place_code are resolved by the store (places.PlaceIndex.resolve);
# place_within narrows name lookups. strata is "k=v" pairs joined by ";" ("" for none).
RAW_SCHEMA: Dict[str, Any] = {
    "indicator_id": pl.Utf8,
    "pathogen_id": pl.Utf8,
    "place_scheme": pl.Utf8,
    "place_code": pl.Utf8,
    "place_within": pl.Utf8,
    "strata": pl.Utf8,
    "period_start": pl.Date,
    "period_end": pl.Date,
    "value": pl.Float64,
    "lower": pl.Float64,
    "upper": pl.Float64,
    "num": pl.Float64,
    "den": pl.Float64,
    "value_text": pl.Utf8,
    "flags": pl.List(pl.Utf8),
    "as_of": pl.Date,
}

# What the store writes. updated_v is the store version in which the row last changed (or appeared):
# incremental index builds read only rows above the version they last saw.
OBS_SCHEMA: Dict[str, Any] = {
    "series_key": pl.Utf8,
    "source_id": pl.Utf8,
    "indicator_id": pl.Utf8,
    "pathogen_id": pl.Utf8,
    "place_key": pl.Utf8,
    "strata": pl.Utf8,
    "period_start": pl.Date,
    "period_end": pl.Date,
    "value": pl.Float64,
    "lower": pl.Float64,
    "upper": pl.Float64,
    "num": pl.Float64,
    "den": pl.Float64,
    "value_text": pl.Utf8,
    "flags": pl.List(pl.Utf8),
    "as_of": pl.Date,
    "updated_v": pl.Int64,
}

# Documents (outbreak reports, situation reports): text for retrieval, tied to places and pathogens.
SECTION = pl.Struct({"name": pl.Utf8, "text": pl.Utf8})
DOC_SCHEMA: Dict[str, Any] = {
    "doc_id": pl.Utf8,
    "source_id": pl.Utf8,
    "kind": pl.Utf8,
    "published": pl.Date,
    "title": pl.Utf8,
    "url": pl.Utf8,
    "place_keys": pl.List(pl.Utf8),
    "pathogen_ids": pl.List(pl.Utf8),
    "sections": pl.List(SECTION),
    "text_hash": pl.Utf8,
    "updated_v": pl.Int64,
}

# Links from a series identity to forecasts of it: which hub target predicts this indicator/pathogen/place.
LINK_SCHEMA: Dict[str, Any] = {
    "indicator_id": pl.Utf8,
    "pathogen_id": pl.Utf8,
    "place_key": pl.Utf8,
    "hub_id": pl.Utf8,
    "target_id": pl.Utf8,
    "location_id": pl.Utf8,
    "truth_series_key": pl.Utf8,
}

SERIES_KEY_COLS = ("source_id", "indicator_id", "pathogen_id", "place_key", "strata")


def series_key(source_id: str, indicator_id: str, pathogen_id: str, place_key: str, strata: str = "") -> str:
    return "|".join((source_id, indicator_id, pathogen_id, place_key, strata or ""))


def parse_series_key(key: str) -> Optional[Dict[str, str]]:
    """Inverse of series_key. Place keys never contain "|"; strata may contain "=" and ";"."""
    parts = str(key).split("|", 4)
    if len(parts) != 5:
        return None
    return dict(zip(SERIES_KEY_COLS, parts))


def canonical_strata(raw: Optional[str]) -> str:
    """Sort "k=v" pairs so the same strata always spell the same key."""
    if not raw:
        return ""
    pairs = [p.strip() for p in str(raw).split(";") if p.strip()]
    return ";".join(sorted(dict.fromkeys(pairs)))


def empty(schema: Mapping[str, Any]) -> pl.DataFrame:
    return pl.DataFrame(schema=dict(schema))


def raw_frame(df: pl.DataFrame, **cols: Any) -> pl.DataFrame:
    """
    Build a RAW_SCHEMA frame from `df`: each keyword is a column name in RAW_SCHEMA mapped to a
    polars expression or a literal. Missing columns become typed nulls (flags: empty list).
    """
    unknown = set(cols) - set(RAW_SCHEMA)
    if unknown:
        raise KeyError(f"not RAW_SCHEMA columns: {sorted(unknown)}")
    exprs = []
    for name, dtype in RAW_SCHEMA.items():
        v = cols.get(name)
        if v is None:
            if name == "flags":
                exprs.append(pl.lit([], dtype=pl.List(pl.Utf8)).alias(name))
            elif name == "strata":
                exprs.append(pl.lit("").alias(name))
            else:
                exprs.append(pl.lit(None, dtype=dtype).alias(name))
        elif isinstance(v, pl.Expr):
            exprs.append(v.cast(dtype).alias(name))
        else:
            exprs.append(pl.lit(v, dtype=dtype).alias(name))
    if df.height == 0:
        return empty(RAW_SCHEMA)
    return df.select(exprs)


def flags_of(*names: str) -> pl.Expr:
    return pl.lit(list(names), dtype=pl.List(pl.Utf8))


def to_date(col: str) -> pl.Expr:
    """ISO date (or datetime) string column to Date; unparseable values become null and are dropped later."""
    return pl.col(col).cast(pl.Utf8).str.slice(0, 10).str.to_date("%Y-%m-%d", strict=False)
