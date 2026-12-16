"""
Read-only JSON views of the indicator store, served under /api/next/indicators/.

    status                       build health: version, per-source rows, held codes, errors
    registry                     pathogens, indicators, sources
    places?q=&level=             the places table
    search?q=&limit=&types=      entity and series search (typeahead)
    series?place=&within=&pathogen=&indicator=&source=&sort=&limit=
                                 the coverage index with per-series statistics and forecast links
    observations?series=<key>&series=<key>&start=&end=&per=100k
                                 the data points of up to MAX_SERIES series; per=100k divides counts
                                 (indicators marked per_100k) by their place's population

Each handler returns (payload, status). Values are JSON-safe: dates as ISO strings, NaN as null.
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

import polars as pl

from viz.core.indicators.registry import INDICATOR_BY_ID
from viz.core.indicators.search import hits_json
from viz.core.indicators.stats import STATS_SCHEMA
from viz.core.indicators.store import IndicatorStore, Snapshot, series_query

MAX_SERIES = 50
MAX_POINTS = 200_000
MAX_LIMIT = 2000
_SORTABLE = {c for c, t in STATS_SCHEMA.items() if t in (pl.Float64, pl.Int64, pl.Date)} | {"series_key", "place_key", "age_days"}

Response = Tuple[Dict[str, Any], int]


def _q(query: Dict[str, List[str]], name: str, default: str = "") -> str:
    vals = query.get(name) or []
    return str(vals[0]).strip() if vals else default


def _int(query: Dict[str, List[str]], name: str, default: int, lo: int, hi: int) -> int:
    raw = _q(query, name)
    if not raw:
        return default
    try:
        return max(lo, min(hi, int(raw)))
    except ValueError:
        raise _BadRequest(f"{name} must be an integer")


def _date(query: Dict[str, List[str]], name: str) -> Optional[date]:
    raw = _q(query, name)
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        raise _BadRequest(f"{name} must be an ISO date")


class _BadRequest(ValueError):
    pass


def _clean(v: Any) -> Any:
    if isinstance(v, float):
        return None if math.isnan(v) or math.isinf(v) else round(v, 6)
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, list):
        return [_clean(x) for x in v]
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    return v


def _rows(df: pl.DataFrame) -> List[Dict[str, Any]]:
    return [_clean(r) for r in df.iter_rows(named=True)]


def handle(store: Optional[IndicatorStore], name: str, query: Dict[str, List[str]]) -> Response:
    if store is None:
        return {"error": "The indicator store is turned off (VIZ_INDICATORS=0)."}, 404
    if name == "status":
        return store.status(), 200
    snap = store.snapshot()
    if snap is None:
        store.request_rebuild(reason="first request")
        return {"error": "The indicator store is still building; retry shortly.", "status": store.status()}, 503
    try:
        if name == "registry":
            return {"version": snap.version, **snap.registry}, 200
        if name == "places":
            return _places(snap, query), 200
        if name == "search":
            return _search(snap, query), 200
        if name == "series":
            return _series(snap, query), 200
        if name == "observations":
            return _observations(snap, query), 200
    except _BadRequest as exc:
        return {"error": str(exc)}, 400
    return {"error": f"Unknown indicators endpoint {name!r}"}, 404


def _places(snap: Snapshot, query: Dict[str, List[str]]) -> Dict[str, Any]:
    f = snap.places
    level = _q(query, "level")
    if level:
        f = f.filter(pl.col("level") == level)
    within = _q(query, "within")
    if within:
        f = f.filter(pl.col("ancestors").list.contains(within))
    with_data = set(snap.series["place_key"].unique().to_list()) if snap.series.height else set()
    f = f.with_columns(pl.col("place_key").is_in(list(with_data)).alias("has_data"))
    return {"version": snap.version, "places": _rows(f)}


def _search(snap: Snapshot, query: Dict[str, List[str]]) -> Dict[str, Any]:
    vals = query.get("q") or [""]
    q = str(vals[0]).lstrip()[:200]  # a trailing space means the last word is finished
    limit = _int(query, "limit", 20, 1, 200)
    types = [t for t in _q(query, "types").split(",") if t] or None
    hits = snap.index.search(q, limit=limit, types=types) if q else []
    return {"version": snap.version, "q": q, "results": hits_json(hits)}


def _series(snap: Snapshot, query: Dict[str, List[str]]) -> Dict[str, Any]:
    f = series_query(
        snap.series, snap, place=_q(query, "place") or None, within=_q(query, "within") or None,
        pathogen=_q(query, "pathogen") or None, indicator=_q(query, "indicator") or None, source=_q(query, "source") or None,
    )
    sort = _q(query, "sort")
    if sort:
        col, _, direction = sort.partition(":")
        if col not in _SORTABLE:
            raise _BadRequest(f"sort column must be one of {sorted(_SORTABLE)}")
        f = f.sort(col, descending=direction == "desc", nulls_last=True)
    total = f.height
    limit = _int(query, "limit", 200, 1, MAX_LIMIT)
    f = f.head(limit)
    links = snap.links()
    if links.height and f.height:
        lk = links.group_by("truth_series_key").agg(
            pl.struct(["hub_id", "target_id", "location_id"]).alias("forecasts")
        ).rename({"truth_series_key": "series_key"})
        f = f.join(lk, on="series_key", how="left")
    return {"version": snap.version, "total": total, "series": _rows(f)}


def _observations(snap: Snapshot, query: Dict[str, List[str]]) -> Dict[str, Any]:
    keys = [k for k in (query.get("series") or []) if k]
    if not keys:
        raise _BadRequest("give at least one series=<series key>")
    if len(keys) > MAX_SERIES:
        raise _BadRequest(f"at most {MAX_SERIES} series per request")
    per = _q(query, "per")
    if per and per != "100k":
        raise _BadRequest("per must be 100k")
    obs = snap.observations(keys, _date(query, "start"), _date(query, "end"))
    scaled: Dict[str, Any] = {}
    not_scaled: List[str] = []
    if per and obs.height:
        info = (snap.series.filter(pl.col("series_key").is_in(keys)).select("series_key", "indicator_id", "place_key")
                .join(snap.places.select("place_key", "population", "population_year", "population_source"), on="place_key", how="left"))
        factors = {}
        for key, ind, _pk, pop, year, src in info.iter_rows():
            spec = INDICATOR_BY_ID.get(ind)
            if spec is not None and spec.per_100k and pop:
                factors[key] = 100_000.0 / pop
                scaled[key] = {"population": pop, "population_year": year, "population_source": src}
            else:
                not_scaled.append(key)
        if factors:
            f = pl.col("series_key").replace_strict(factors, default=None, return_dtype=pl.Float64)
            obs = obs.with_columns([pl.when(f.is_not_null()).then(pl.col(c) * f).otherwise(pl.col(c)).alias(c)
                                    for c in ("value", "lower", "upper")])
    truncated = obs.height > MAX_POINTS
    if truncated:
        obs = obs.sort("period_end", descending=True).head(MAX_POINTS)
    out: Dict[str, Any] = {}
    for (key,), g in obs.sort(["series_key", "period_end"]).group_by(["series_key"], maintain_order=True):
        out[key] = {
            "columns": ["period_start", "period_end", "value", "lower", "upper", "num", "den", "value_text", "flags", "as_of"],
            "rows": [list(_clean(list(r))) for r in g.select(
                "period_start", "period_end", "value", "lower", "upper", "num", "den", "value_text", "flags", "as_of").iter_rows()],
        }
    missing = [k for k in keys if k not in out]
    res = {"version": snap.version, "series": out, "missing": missing, "truncated": truncated}
    if per:
        res["per_100k"] = scaled  # series key -> the population each was divided by
        res["not_scaled"] = sorted(set(not_scaled) - set(missing))  # not a count, or no population for its place
    return res
