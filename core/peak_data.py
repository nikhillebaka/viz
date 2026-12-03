"""
Query layer for season peak forecasts: per-model peak tables, observed peaks, and peak scoring.

Everything here reads the separate peak tables built by ParquetCacheManager.get_model_peak_parquet and the
same merged weekly truth the season-phase picker uses, so weekly forecasts and their scores are unaffected.
"""

from collections import OrderedDict
import logging
from pathlib import Path
import threading
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import polars as pl

from viz.core.overlay import current_overlay
from viz.core.parallel import ordered_map
from viz.core.peaks import (
    _shift, default_window, observed_peak, peak_targets_for, score_size, score_timing, summarize_size, summarize_timing,
)

logger = logging.getLogger("viz.peaks")

_ALL_SUMMARY_CACHE_MAX = 64
_LOC_SUMMARY_CACHE_MAX = 256
_SCORE_CACHE_MAX = 64


def _mean(xs: Sequence[Optional[float]]) -> Optional[float]:
    vals = [float(x) for x in xs if x is not None]
    return (sum(vals) / len(vals)) if vals else None


class PeakService:
    def __init__(self, loader):
        self._tls = threading.local()  # one model list per request (see _snapshot)
        self.loader = loader
        self._truth_cache: Dict[str, Tuple[Any, Dict[str, List[Tuple[str, float]]]]] = {}
        self._truth_cache_lock = threading.Lock()
        self._all_summary_cache: OrderedDict[
            Tuple[str, str, str],
            Tuple[Tuple[int, int], Optional[str], Dict[Tuple[str, str], Dict[str, Any]]],
        ] = OrderedDict()
        self._loc_summary_cache: OrderedDict[
            Tuple[str, str, str, str],
            Tuple[Tuple[int, int], Optional[str], Dict[Tuple[str, str], Dict[str, Any]]],
        ] = OrderedDict()
        self._score_cache: OrderedDict[
            Tuple[Any, ...],
            Dict[Tuple[str, str], Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]],
        ] = OrderedDict()
        self._summary_cache_lock = threading.Lock()

    def clear_cache(self) -> None:
        """Clear all in-memory truth, declared-target, and peak-summary caches."""
        with self._truth_cache_lock:
            self._truth_cache.clear()
        with self._summary_cache_lock:
            self._all_summary_cache.clear()
            self._loc_summary_cache.clear()
            self._score_cache.clear()
        self._declared_cache = None

    # ---- availability -----------------------------------------------------------------------------------

    def targets(self, base_target: str) -> Dict[str, str]:
        return peak_targets_for(base_target)

    def is_available(self, base_target: str) -> bool:
        """A weekly target has peak companions when the hub config or any synced hub declares them."""
        pt = peak_targets_for(base_target)
        if not pt:
            return False
        return bool(self._declared_peak_targets() & set(pt.values()))

    def _declared_peak_targets(self) -> Set[str]:
        store = self.loader.remote_store
        stamp = (
            store.state_mtime() if self.loader.include_remote else 0.0,
            self.loader._compute_models_mtime(),
        )
        overlay_peaks: Set[str] = set()
        overlay = current_overlay()
        if overlay.has_models:
            for ent in overlay.models.values():
                for p_t in (ent.meta or {}).get("peak_targets") or []:
                    if p_t:
                        overlay_peaks.add(str(p_t))

        cached = getattr(self, "_declared_cache", None)
        if cached is not None and cached[0] == stamp:
            return cached[1] | overlay_peaks
        declared: Set[str] = set()
        # Discover peak targets actually present in model peak outputs, peak parquets, or compatible remotes
        peak_dir = self.loader.base_dir / "peak-output"
        if peak_dir.is_dir():
            for p_file in peak_dir.rglob("*.parquet"):
                try:
                    lf = pl.scan_parquet(p_file)
                    if "target" in lf.collect_schema().names():
                        ts = lf.select("target").drop_nulls().unique().collect().get_column("target").to_list()
                        for t in ts:
                            if t:
                                declared.add(str(t))
                except Exception:
                    pass
        for mid, info in (self.loader.scan_models(include_overlays=False) or {}).items():
            for p_col_target in info.get("peak_targets") or []:
                declared.add(str(p_col_target))
        cm = self.loader.cache_mgr
        for root_dir in (cm.models_cache_dir, cm.local_models_cache_dir):
            if not root_dir.is_dir():
                continue
            try:
                for pq_file in root_dir.glob("*.peak.parquet"):
                    try:
                        ts = pl.scan_parquet(pq_file).select("target").drop_nulls().unique().collect().get_column("target").to_list()
                        for t in ts:
                            if t:
                                declared.add(str(t))
                    except Exception:
                        pass
            except OSError:
                pass
        if self.loader.include_remote:
            loc_keys = set((self.loader.get_locations() or {}).keys())
            tgt_keys = set(self.loader.config.get_targets() or ())
            for h in store.compatible_hub_ids(
                targets=tgt_keys or None,
                locations=loc_keys or None,
            ):
                for f in store.load_manifest(h).get("files", {}).values():
                    declared.update(f.get("peak_targets", []))
        self._declared_cache = (stamp, declared)
        return declared | overlay_peaks

    # ---- forecasts --------------------------------------------------------------------------------------

    def _peak_parquet_path(self, model_id: str, *, models: Optional[Dict[str, Any]] = None) -> Optional[Path]:
        loader = self.loader
        if loader.ensemble_mgr.get_config(model_id):
            return None
        models = models or getattr(self._tls, "models", None) or loader.scan_models()
        info = models.get(model_id)
        if info is None:
            return None
        if info.get("source") == "hub":
            return loader.cache_mgr.get_model_peak_parquet(model_id)
        raw_id, is_local = info.get("raw_name", model_id), info.get("is_local", False)
        return loader.cache_mgr.get_model_peak_parquet(raw_id, is_local=is_local)

    def _scan(self, model_id: str, *, models: Optional[Dict[str, Any]] = None) -> Optional[pl.LazyFrame]:
        pq_path = self._peak_parquet_path(model_id, models=models)
        if pq_path and pq_path.exists():
            return pl.scan_parquet(pq_path)
        return None

    def _rows(self, model_id: str, base_target: str, location: Optional[str] = None,
              ref_dates: Optional[Sequence[str]] = None, locations: Optional[Sequence[str]] = None) -> pl.DataFrame:
        lf = self._scan(model_id)
        pt = peak_targets_for(base_target)
        if lf is None or not pt:
            return pl.DataFrame()
        flt = pl.col("target").is_in(list(pt.values()))
        if location is not None:
            flt &= pl.col("location") == str(location)
        if locations is not None:
            flt &= pl.col("location").is_in([str(x) for x in locations])
        if ref_dates is not None:
            flt &= pl.col("reference_date").is_in(list(ref_dates))
        try:
            return lf.filter(flt).collect()
        except Exception as exc:
            logger.warning("Could not read peak forecasts of %s: %s", model_id, exc)
            return pl.DataFrame()

    @staticmethod
    def _summaries(df: pl.DataFrame, pt: Dict[str, str], data_cutoff: Optional[str]) -> Dict[Tuple[str, str], Dict[str, Any]]:
        """{(reference_date, location): {timing, size}} for one model's peak rows."""
        out: Dict[Tuple[str, str], Dict[str, Any]] = {}
        if df.is_empty():
            return out
        timing_agg = (
            df.filter((pl.col("target") == pt["timing"]) & (pl.col("output_type") == "pmf"))
            .sort(["reference_date", "location", "output_type_id", "value"])
            .group_by(["reference_date", "location"])
            .agg([pl.col("output_type_id"), pl.col("value")])
        )
        for ref, loc, oids, vals in timing_agg.iter_rows():
            ref_s, loc_s = str(ref), str(loc)
            cutoff = data_cutoff or _shift(ref_s, -7)
            s = summarize_timing(oids, vals, cutoff, _presorted=True)
            if s:
                out.setdefault((ref_s, loc_s), {})["timing"] = s
        size_agg = (
            df.filter((pl.col("target") == pt["size"]) & (pl.col("output_type") == "quantile"))
            .with_columns(pl.col("output_type_id").cast(pl.Float64, strict=False).alias("_lvl"))
            .drop_nulls(["_lvl", "value"])
            .sort(["reference_date", "location", "_lvl", "value"])
            .group_by(["reference_date", "location"])
            .agg([pl.col("_lvl"), pl.col("value")])
        )
        for ref, loc, lvls, vals in size_agg.iter_rows():
            ref_s, loc_s = str(ref), str(loc)
            s = summarize_size(lvls, vals, _presorted=True)
            if s:
                out.setdefault((ref_s, loc_s), {})["size"] = s
        return out

    def peak_dates(self, model_id: str, base_target: str) -> List[str]:
        lf = self._scan(model_id)
        pt = peak_targets_for(base_target)
        if lf is None or not pt:
            return []
        try:
            return sorted(lf.filter(pl.col("target").is_in(list(pt.values()))).select("reference_date")
                          .unique().collect().get_column("reference_date").to_list())
        except Exception:
            return []

    # ---- truth ------------------------------------------------------------------------------------------

    def _truth(self, base_target: str) -> Dict[str, List[Tuple[str, float]]]:
        cm = self.loader.cache_mgr
        sources = [cm.get_oracle_parquet(), cm.get_admissions_parquet()]
        stamp = (base_target,) + tuple((str(p), p.stat().st_mtime) if p and p.exists() else None for p in sources)
        with self._truth_cache_lock:
            hit = self._truth_cache.get(base_target)
            if hit is not None and hit[0] == stamp:
                return hit[1]
        weekly = self.loader._weekly_truth(base_target).sort(["location", "target_end_date"])
        by_loc: Dict[str, List[Tuple[str, float]]] = {}
        for loc, d, v in weekly.select(["location", "target_end_date", "value"]).iter_rows():
            by_loc.setdefault(str(loc), []).append((str(d), float(v)))
        with self._truth_cache_lock:
            if len(self._truth_cache) >= 32:
                self._truth_cache.clear()
            self._truth_cache[base_target] = (stamp, by_loc)
        return by_loc

    def truth_series(self, base_target: str, location: str, start: str, end: str) -> List[Tuple[str, float]]:
        return [(d, v) for d, v in self._truth(base_target).get(str(location), []) if start <= d <= end]

    @staticmethod
    def season_window(season: str, candidate_dates: Set[str], calendar: Optional[Any] = None) -> Tuple[str, str]:
        """The forecast window of a season: the candidate weeks submissions used, else October through May."""
        start, end = default_window(season, calendar=calendar)
        if candidate_dates:
            start = min(start, min(candidate_dates))
            end = max(candidate_dates)
        return start, end

    def observed(self, base_target: str, location: str, season: str, window: Tuple[str, str]) -> Optional[Dict[str, Any]]:
        return observed_peak(self._truth(base_target).get(str(location), []), window)

    # ---- the Season Peak view ---------------------------------------------------------------------------

    def _snapshot(fn):
        """Scan the model list once for the whole request: scan_models() checks every model folder's
        mtime, and a season view asks for it once per model and round (hundreds of times)."""
        def wrapped(self, *args, **kwargs):
            if getattr(self._tls, "models", None) is not None:
                return fn(self, *args, **kwargs)
            self._tls.models = self.loader.scan_models()
            try:
                return fn(self, *args, **kwargs)
            finally:
                self._tls.models = None
        return wrapped

    @_snapshot
    def season_view(self, base_target: str, location: str, reference_date: str, model_ids: List[str],
                    skill_scope: str = "location", common: bool = False) -> Dict[str, Any]:
        loader = self.loader
        pt = peak_targets_for(base_target)
        cal = loader.get_calendar()
        season = cal.season_for_date(reference_date)
        cal_start, cal_end = cal.season_bounds(season)
        locations = loader.get_locations()
        geo = loader.get_geo_graph()
        state_locs = geo.resolve_pool("all", active_ids=locations.keys()) or [l for l in locations if l != "US"]
        agg_locs = sorted(geo.aggregate_locations_in_scope(active_ids=locations.keys()))

        out: Dict[str, Any] = {
            "base_target": base_target,
            "targets": pt,
            "available": self.is_available(base_target),
            "location": location,
            "location_name": locations.get(location, {}).get("name", location),
            "reference_date": reference_date,
            "data_cutoff": _shift(reference_date, -7),
            "season": season,
            "models": [],
            "rounds": {},
            "missing": [],
            "peak_rounds": [],
            "latest_peak_round": None,
        }
        if not pt:
            return out

        # Single-pass parallel peak scan + summarization across models (file-stamped LRU cached per model/season)
        need_states = skill_scope == "states"
        loc_str = str(location)
        req_locs_list = sorted(set(state_locs) | set(agg_locs) | {loc_str}) if need_states else [loc_str]
        req_locs_set = set(req_locs_list)
        pt_vals = list(pt.values())
        pt_vals_set = set(pt_vals)
        models_snapshot = getattr(self._tls, "models", None) or loader.scan_models()
        can_use_pq_cache = type(self)._scan is PeakService._scan

        candidate_ids: List[str] = []
        skipped_missing: Set[str] = set()
        for mid in model_ids:
            info = models_snapshot.get(mid)
            if info is None or loader.ensemble_mgr.get_config(mid):
                skipped_missing.add(mid)
                continue
            if "peak_targets" in info and not (set(info.get("peak_targets") or ()) & pt_vals_set):
                skipped_missing.add(mid)
                continue
            candidate_ids.append(mid)

        def _get_cached_all(pq_key: str, stamp: Tuple[int, int]) -> Optional[Tuple[Optional[str], Dict[Tuple[str, str], Dict[str, Any]]]]:
            key = (pq_key, base_target, season)
            with self._summary_cache_lock:
                entry = self._all_summary_cache.get(key)
                if entry is not None and entry[0] == stamp:
                    self._all_summary_cache.move_to_end(key)
                    return entry[1], entry[2]
            return None

        def _put_cached_all(pq_key: str, stamp: Tuple[int, int], latest_d: Optional[str], summ: Dict[Tuple[str, str], Dict[str, Any]]) -> None:
            key = (pq_key, base_target, season)
            with self._summary_cache_lock:
                self._all_summary_cache[key] = (stamp, latest_d, summ)
                self._all_summary_cache.move_to_end(key)
                while len(self._all_summary_cache) > _ALL_SUMMARY_CACHE_MAX:
                    self._all_summary_cache.popitem(last=False)

        def _get_cached_loc(pq_key: str, stamp: Tuple[int, int]) -> Optional[Tuple[Optional[str], Dict[Tuple[str, str], Dict[str, Any]]]]:
            key = (pq_key, base_target, season, loc_str)
            with self._summary_cache_lock:
                entry = self._loc_summary_cache.get(key)
                if entry is not None and entry[0] == stamp:
                    self._loc_summary_cache.move_to_end(key)
                    return entry[1], entry[2]
            return None

        def _put_cached_loc(pq_key: str, stamp: Tuple[int, int], latest_d: Optional[str], summ: Dict[Tuple[str, str], Dict[str, Any]]) -> None:
            key = (pq_key, base_target, season, loc_str)
            with self._summary_cache_lock:
                self._loc_summary_cache[key] = (stamp, latest_d, summ)
                self._loc_summary_cache.move_to_end(key)
                while len(self._loc_summary_cache) > _LOC_SUMMARY_CACHE_MAX:
                    self._loc_summary_cache.popitem(last=False)

        def _load_uncached_pq_model(
            item: Tuple[str, Path, str, Tuple[int, int]],
        ) -> Tuple[str, Optional[str], Optional[Dict[Tuple[str, str], Dict[str, Any]]]]:
            mid, pq_path, pq_key, stamp = item
            try:
                lf = pl.scan_parquet(pq_path)
                names = set(lf.collect_schema().names())
                sel = [c for c in ("reference_date", "location", "target", "output_type", "output_type_id", "value") if c in names]
                base_lf = lf.filter(pl.col("target").is_in(pt_vals))
                if need_states:
                    df_all = base_lf.select(sel).collect()
                    if df_all.is_empty():
                        return mid, None, None
                    unique_dates = [str(d) for d in df_all.get_column("reference_date").drop_nulls().unique().to_list()]
                    if not unique_dates:
                        return mid, None, None
                    latest_d = max(unique_dates)
                    in_season = [d for d in unique_dates if cal.season_for_date(d) == season]
                    if not in_season:
                        _put_cached_all(pq_key, stamp, latest_d, {})
                        return mid, latest_d, {}
                    full_summ = self._summaries(df_all.filter(pl.col("reference_date").is_in(in_season)), pt, None)
                    _put_cached_all(pq_key, stamp, latest_d, full_summ)
                    return mid, latest_d, {k: v for k, v in full_summ.items() if k[1] in req_locs_set}

                unique_dates = [
                    str(d)
                    for d in base_lf.select("reference_date").drop_nulls().unique().collect().get_column("reference_date").to_list()
                ]
                if not unique_dates:
                    return mid, None, None
                latest_d = max(unique_dates)
                in_season = [d for d in unique_dates if cal.season_for_date(d) == season]
                if not in_season:
                    _put_cached_loc(pq_key, stamp, latest_d, {})
                    return mid, latest_d, {}
                df_sub = base_lf.filter(
                    pl.col("reference_date").is_in(in_season)
                    & (pl.col("location").cast(pl.String) == loc_str)
                ).select(sel).collect()
                loc_summ = self._summaries(df_sub, pt, None)
                _put_cached_loc(pq_key, stamp, latest_d, loc_summ)
                return mid, latest_d, dict(loc_summ)
            except Exception as exc:
                logger.warning("Could not read peak forecasts of %s: %s", mid, exc)
                return mid, None, None

        def _load_via_scan(mid: str) -> Tuple[str, Optional[str], Optional[Dict[Tuple[str, str], Dict[str, Any]]]]:
            lf = self._scan(mid, models=models_snapshot)
            if lf is None:
                return mid, None, None
            try:
                names = set(lf.collect_schema().names())
                sel = [c for c in ("reference_date", "location", "target", "output_type", "output_type_id", "value") if c in names]
                df_all = lf.filter(pl.col("target").is_in(pt_vals)).select(sel).collect()
                if df_all.is_empty():
                    return mid, None, None
                unique_dates = [str(d) for d in df_all.get_column("reference_date").drop_nulls().unique().to_list()]
                if not unique_dates:
                    return mid, None, None
                latest_d = max(unique_dates)
                in_season = [d for d in unique_dates if cal.season_for_date(d) == season]
                if not in_season:
                    return mid, latest_d, {}
                df_sub = df_all.filter(
                    pl.col("reference_date").is_in(in_season)
                    & pl.col("location").cast(pl.String).is_in(req_locs_list)
                )
                return mid, latest_d, self._summaries(df_sub, pt, None)
            except Exception as exc:
                logger.warning("Could not read peak forecasts of %s: %s", mid, exc)
                return mid, None, None

        per_model: Dict[str, Dict[Tuple[str, str], Dict[str, Any]]] = {}
        candidates: Set[str] = set()
        latest_any: Optional[str] = None
        loaded: Dict[str, Tuple[Optional[str], Optional[Dict[Tuple[str, str], Dict[str, Any]]]]] = {}
        model_stamps: Dict[str, Tuple[str, Tuple[int, int]]] = {}

        if can_use_pq_cache:
            uncached_items: List[Tuple[str, Path, str, Tuple[int, int]]] = []
            for mid in candidate_ids:
                pq_path = self._peak_parquet_path(mid, models=models_snapshot)
                if pq_path is None:
                    loaded[mid] = (None, None)
                    continue
                try:
                    st = pq_path.stat()
                except OSError:
                    loaded[mid] = (None, None)
                    continue
                pq_key = str(pq_path.resolve())
                stamp = (st.st_mtime_ns, st.st_size)
                model_stamps[mid] = (pq_key, stamp)
                all_hit = _get_cached_all(pq_key, stamp)
                if all_hit is not None:
                    c_latest, full_summ = all_hit
                    filtered = (
                        {k: v for k, v in full_summ.items() if k[1] in req_locs_set}
                        if need_states
                        else {k: v for k, v in full_summ.items() if k[1] == loc_str}
                    )
                    loaded[mid] = (c_latest, filtered)
                    continue
                if not need_states:
                    loc_hit = _get_cached_loc(pq_key, stamp)
                    if loc_hit is not None:
                        loaded[mid] = (loc_hit[0], dict(loc_hit[1]))
                        continue
                uncached_items.append((mid, pq_path, pq_key, stamp))
            if uncached_items:
                for mid, latest_d, summ in ordered_map(_load_uncached_pq_model, uncached_items):
                    loaded[mid] = (latest_d, summ)
        else:
            for mid, latest_d, summ in ordered_map(_load_via_scan, candidate_ids):
                loaded[mid] = (latest_d, summ)

        for mid in model_ids:
            if mid in skipped_missing:
                out["missing"].append(mid)
                continue
            latest_d, summ = loaded.get(mid, (None, None))
            if summ is None:
                out["missing"].append(mid)
                continue
            if latest_d:
                latest_any = max(latest_any or "", latest_d)
            per_model[mid] = summ
            for s in summ.values():
                if "timing" in s:
                    candidates.update(s["timing"]["dates"])
        out["latest_peak_round"] = latest_any

        window = self.season_window(season, candidates, calendar=cal)
        out["window"] = list(window)
        out["observed"] = self.observed(base_target, location, season, window)
        out["truth"] = [{"date": d, "value": v} for d, v in self.truth_series(base_target, location, cal_start, cal_end)]
        out["peak_rounds"] = sorted({ref for summ in per_model.values() for (ref, loc) in summ if loc == location})

        # Current round and round-by-round evolution for the shown location
        for mid in model_ids:
            if mid not in per_model:
                continue
            summ = per_model[mid]
            cur = summ.get((reference_date, location), {})
            entry = {"model_id": mid, "has_round": bool(cur), "timing": cur.get("timing"), "size": cur.get("size")}
            if out["observed"] and out["observed"]["final"]:
                entry["scores"] = {
                    "timing": score_timing(cur.get("timing"), out["observed"]["dates"]) if cur.get("timing") else None,
                    "size": score_size(cur.get("size"), out["observed"]["value"]) if cur.get("size") else None,
                }
            out["models"].append(entry)
            rounds = []
            for (ref, loc), s in sorted(summ.items()):
                if loc != location:
                    continue
                t, z = s.get("timing"), s.get("size")
                rounds.append({
                    "reference_date": ref,
                    "timing": {k: t[k] for k in ("dates", "probs", "median", "mode", "mode_prob", "i50", "i90")} if t else None,
                    "size": {k: z[k] for k in ("median", "i50", "i90", "i95")} if z else None,
                })
            out["rounds"][mid] = rounds

        out["skill"] = self._skill(base_target, season, window, per_model, [location] if not need_states else state_locs,
                                   common, scope=skill_scope, model_stamps=model_stamps)
        return out

    def _skill(self, base_target: str, season: str, window: Tuple[str, str],
               per_model: Dict[str, Dict[Tuple[str, str], Dict[str, Any]]], locations: List[str],
               common: bool, scope: str,
               model_stamps: Optional[Dict[str, Tuple[str, Tuple[int, int]]]] = None) -> Dict[str, Any]:
        """Season-level peak skill per model over every round (and location in scope) with a final observed peak."""
        truth_by_loc = self._truth(base_target)
        observed = {loc: observed_peak(truth_by_loc.get(str(loc), []), window) for loc in locations}
        final = {loc: o for loc, o in observed.items() if o and o["final"]}
        res: Dict[str, Any] = {"scope": scope, "final": bool(final), "locations": len(final),
                               "pending_locations": len([o for o in observed.values() if o and not o["final"]]),
                               "window_end": window[1], "common": common, "models": []}
        if not final:
            return res

        def tasks(mid: str, kind: str) -> Set[Tuple[str, str]]:
            return {k for k, s in per_model.get(mid, {}).items() if k[1] in final and s.get(kind)}

        shared: Dict[str, Set[Tuple[str, str]]] = {}
        shared_models: Dict[str, Set[str]] = {}
        excluded_common: Set[str] = set()
        if common:
            from viz.core.metrics import largest_common_subset
            for kind in ("timing", "size"):
                sets = {m: tasks(m, kind) for m in per_model if tasks(m, kind)}
                if len(sets) >= 2:
                    inc, common_keys = largest_common_subset(sets)
                    if len(inc) >= 2 and common_keys:
                        shared[kind] = common_keys
                        shared_models[kind] = set(inc)
                        excluded_common.update(m for m in sets if m not in shared_models[kind])
                    else:
                        shared[kind] = set()
                        shared_models[kind] = set()
                        excluded_common.update(sets.keys())
                else:
                    shared[kind] = sets[next(iter(sets))] if sets else set()
                    shared_models[kind] = set(sets.keys())
        if excluded_common:
            res["common_excluded"] = sorted(excluded_common)

        final_sig = tuple((loc, obs["value"], tuple(obs["dates"])) for loc, obs in sorted(final.items()))

        for mid, summ in per_model.items():
            ms = (model_stamps or {}).get(mid)
            scored_map: Optional[Dict[Tuple[str, str], Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]]] = None
            score_key = (ms[0], ms[1], base_target, season, window, final_sig) if ms is not None else None
            if score_key is not None:
                with self._summary_cache_lock:
                    hit = self._score_cache.get(score_key)
                    if hit is not None:
                        self._score_cache.move_to_end(score_key)
                        scored_map = hit
            if scored_map is None:
                scored_map = {}
                for (ref, loc), s in summ.items():
                    obs = final.get(loc)
                    if obs is None:
                        continue
                    t_sc = score_timing(s["timing"], obs["dates"]) if s.get("timing") else None
                    s_sc = score_size(s["size"], obs["value"]) if s.get("size") else None
                    if s_sc is not None:
                        s_sc["wis_pct"] = s_sc["wis"] / obs["value"] * 100.0 if obs["value"] > 0 else None
                    if t_sc is not None or s_sc is not None:
                        scored_map[(ref, loc)] = (t_sc, s_sc)
                if score_key is not None:
                    with self._summary_cache_lock:
                        self._score_cache[score_key] = scored_map
                        self._score_cache.move_to_end(score_key)
                        while len(self._score_cache) > _SCORE_CACHE_MAX:
                            self._score_cache.popitem(last=False)

            t_scores, s_scores = [], []
            t_allowed = shared.get("timing") if common else None
            s_allowed = shared.get("size") if common else None
            t_model_ok = (mid in shared_models["timing"]) if common else True
            s_model_ok = (mid in shared_models["size"]) if common else True
            for key_rl, (t_sc, s_sc) in scored_map.items():
                if t_sc is not None and t_model_ok and (not common or key_rl in t_allowed):
                    t_scores.append(t_sc)
                if s_sc is not None and s_model_ok and (not common or key_rl in s_allowed):
                    s_scores.append(s_sc)
            if not t_scores and not s_scores:
                continue
            res["models"].append({
                "model_id": mid,
                "n_timing": len(t_scores),
                "n_size": len(s_scores),
                "rps": _mean([s["rps"] for s in t_scores]),
                "log_score": _mean([s["log_score"] for s in t_scores]),
                "abs_week_error": _mean([abs(s["week_error"]) for s in t_scores]),
                "timing_in50": _mean([float(s["in50"]) for s in t_scores]),
                "timing_in90": _mean([float(s["in90"]) for s in t_scores]),
                "size_wis": _mean([s["wis"] for s in s_scores]),
                "size_wis_pct": _mean([s["wis_pct"] for s in s_scores]),
                "size_abs_pct_error": _mean([abs(s["pct_error"]) if s["pct_error"] is not None else None for s in s_scores]),
                "size_in50": _mean([float(s["in50"]) if s["in50"] is not None else None for s in s_scores]),
                "size_in90": _mean([float(s["in90"]) if s["in90"] is not None else None for s in s_scores]),
            })
        res["models"].sort(key=lambda r: (r["rps"] is None, r["rps"] if r["rps"] is not None else 0))
        return res

    # ---- fan chart overlay ------------------------------------------------------------------------------

    def round_overlay(self, base_target: str, location: str, reference_date: str, model_ids: List[str]) -> Optional[Dict[str, Any]]:
        """Peak timing and size of one round, for the markers drawn on the fan chart."""
        pt = peak_targets_for(base_target)
        if not pt or not self.is_available(base_target):
            return None
        cutoff = _shift(reference_date, -7)
        models, candidates = [], set()
        for mid in model_ids:
            df = self._rows(mid, base_target, location=location, ref_dates=[reference_date])
            if df.is_empty():
                continue
            s = self._summaries(df, pt, cutoff).get((reference_date, str(location)), {})
            if not s:
                continue
            if s.get("timing"):
                candidates.update(s["timing"]["dates"])
                s["timing"] = {k: s["timing"][k] for k in ("median", "mode", "mode_prob", "i50", "i90", "p_passed")}
            if s.get("size"):
                s["size"] = {k: s["size"][k] for k in ("median", "i50", "i90", "i95")}
            models.append({"model_id": mid, **s})
        cal = self.loader.get_calendar()
        season = cal.season_for_date(reference_date)
        window = self.season_window(season, candidates, calendar=cal)
        return {"targets": pt, "models": models, "observed": self.observed(base_target, location, season, window),
                "window": list(window)}

    # ---- spatial map ------------------------------------------------------------------------------------

    @_snapshot
    def map_layer(self, base_target: str, reference_date: str, model_id: str) -> Dict[str, Any]:
        """Per-location peak timing and size of one model and round, for the choropleth layers."""
        pt = peak_targets_for(base_target)
        locations = self.loader.get_locations()
        out: Dict[str, Any] = {"model_id": model_id, "reference_date": reference_date, "targets": pt, "locations": {}}
        if not pt:
            return out
        cal = self.loader.get_calendar()
        season = cal.season_for_date(reference_date)
        summ: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None
        if type(self)._scan is PeakService._scan:
            pq_path = self._peak_parquet_path(model_id)
            if pq_path is not None:
                try:
                    st = pq_path.stat()
                    cache_key = (str(pq_path.resolve()), base_target, season)
                    stamp = (st.st_mtime_ns, st.st_size)
                    with self._summary_cache_lock:
                        entry = self._all_summary_cache.get(cache_key)
                        if entry is not None and entry[0] == stamp:
                            self._all_summary_cache.move_to_end(cache_key)
                            summ = {k: v for k, v in entry[2].items() if k[0] == reference_date}
                except OSError:
                    pass
        if summ is None:
            df = self._rows(model_id, base_target, ref_dates=[reference_date])
            summ = self._summaries(df, pt, _shift(reference_date, -7))
        candidates = {d for s in summ.values() if s.get("timing") for d in s["timing"]["dates"]}
        window = self.season_window(season, candidates, calendar=cal)
        out["window"] = list(window)
        truth_by_loc = self._truth(base_target)
        for (ref, loc), s in summ.items():
            pop = (locations.get(loc) or {}).get("population")
            t, z = s.get("timing"), s.get("size")
            obs = observed_peak(truth_by_loc.get(str(loc), []), window)
            out["locations"][loc] = {
                "timing": {k: t[k] for k in ("median", "mode", "mode_prob", "i50", "i90", "p_passed")} if t else None,
                "size": {k: z[k] for k in ("median", "i50", "i90")} if z else None,
                "size_per_100k": (z["median"] / pop * 1e5) if z and pop else None,
                "observed": obs,
            }
        return out
