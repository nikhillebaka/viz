"""
Place-First Live Briefing assembler.

Combines Hubverse multi-hub forecasts, categorical PMFs, season peak outlooks,
local skill calibration, and cached live external surveillance/virology/clade
feeds into a strictly factual, place-first JSON payload served at
`/api/next/briefing`.
"""

from __future__ import annotations

from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import logging
import math
import threading
from typing import Any, Dict, List, Optional, Tuple

import polars as pl

from viz.core.briefing_feeds import (
    US_FIPS_TO_HHS,
    WHO_NH_VACCINE_REFERENCE,
    BriefingFeedStore,
    nextstrain_source,
)
from viz.core.catalog import display_model_name, rank_ensemble_candidates
from viz.core.geo import EUROPE_REF, HHS_REGIONS, US_STATES_REF
from viz.core.next_api import _resolve_effective_scale

_INTL_COUNTRY_NAMES: Dict[str, str] = {
    "CA": "Canada",
    "CN": "China",
    "CD": "DR Congo",
}

logger = logging.getLogger("viz.briefings")


def _finite(v: Any) -> bool:
    return v is not None and isinstance(v, (int, float)) and math.isfinite(float(v))


def _weekly_points(rows: Any, n: int) -> Tuple[List[Tuple[str, float]], bool]:
    """Return the last `n` weekly `(iso_date, value)` points of a series and whether it was sub-weekly.

    Weekly (or coarser) series come back unchanged. A daily series is sampled once per week, stepping back
    7 days from its latest date and taking the latest point inside each 7-day window, so a gap leaves a
    missing week, not a shifted one.
    """
    pts: Dict[date, float] = {}
    for raw_d, val in rows:
        if not _finite(val):
            continue
        try:
            d = date.fromisoformat(str(raw_d)[:10])
        except ValueError:
            continue
        pts[d] = float(val)
    days = sorted(pts)
    if not days:
        return [], False
    gaps = sorted((b - a).days for a, b in zip(days, days[1:]))
    if not gaps or gaps[len(gaps) // 2] >= 7:
        return [(d.isoformat(), pts[d]) for d in days[-n:]], False
    out: List[Tuple[str, float]] = []
    anchor = days[-1]
    for k in range(n):
        hi = anchor - timedelta(days=7 * k)
        lo = hi - timedelta(days=7)
        idx = bisect_right(days, hi) - 1
        if idx >= 0 and days[idx] > lo:
            out.append((days[idx].isoformat(), pts[days[idx]]))
        if days[0] > hi:
            break
    out.reverse()
    return out, True


def _pct_delta(cur: Optional[float], prev: Optional[float]) -> Optional[float]:
    if not _finite(cur) or not _finite(prev) or float(prev) == 0.0:
        return None
    return round(((float(cur) - float(prev)) / abs(float(prev))) * 100.0, 1)


def _fmt_num(val: Optional[float], unit: str = "", per_100k: bool = False) -> str:
    if not _finite(val):
        return "—"
    v = float(val)
    if "%" in unit:
        return f"{v:.2f}%" if abs(v) < 10 else f"{v:.1f}%"
    if abs(v) >= 1000 and not per_100k:
        return f"{int(round(v)):,}"
    if abs(v) >= 100:
        return f"{v:.0f}"
    if abs(v) >= 10:
        return f"{v:.1f}"
    return f"{v:.2f}"


def _short_unit(unit: str, per_100k: bool = False) -> str:
    u = (unit or "").strip()
    low = u.lower()
    if per_100k or "per 100" in low:
        return "per 100k"
    if "%" in u or low == "proportion":
        return "%"
    return u


def _fmt_date_short(iso: Optional[str], ref_iso: Optional[str] = None) -> str:
    if not iso:
        return ""
    try:
        d = date.fromisoformat(str(iso)[:10])
        ref_d = date.fromisoformat(str(ref_iso)[:10]) if ref_iso else date.today()
        if abs((ref_d - d).days) > 300:
            return f"{d.strftime('%b')} {d.day}, {d.year}"
        return f"{d.strftime('%b')} {d.day}"
    except ValueError:
        return str(iso)


def _clean_signal_label(t_short: str, pathogen_label: str, pathogen: str) -> str:
    s = (t_short or "").strip()
    low = s.lower()
    if any(k in low for k in ("flu", "covid", "rsv", "ili", "ari", "dengue", "bdbv", "ebola")):
        return s
    p = (pathogen_label or pathogen or "").strip()
    if not p or p.lower() in low:
        return s or p
    return f"{p} {s[0].lower() + s[1:]}" if len(s) > 1 else f"{p} {s}".strip()


def _pick_representative_model(
    ctx: Any,
    target_id: str,
    ref_date: Optional[str],
    *,
    hub_id: Optional[str] = None,
) -> Optional[str]:
    models = ctx.loader.scan_models()
    ranked = rank_ensemble_candidates(
        models,
        target_id,
        ref_date,
        get_meta=ctx.loader.get_model_metadata,
        hub_id=hub_id,
    )
    return ranked[0] if ranked else None


def _pick_latest_round_for_target(
    ctx: Any,
    target_id: str,
    *,
    hub_id: Optional[str] = None,
) -> Optional[str]:
    models = ctx.loader.scan_models()
    ranked = rank_ensemble_candidates(
        models,
        target_id,
        None,
        get_meta=ctx.loader.get_model_metadata,
        hub_id=hub_id,
    )
    latest_any: Optional[str] = None
    latest_official_ens: Optional[str] = None
    latest_any_ens: Optional[str] = None
    for mid in ranked:
        dates = (models.get(mid) or {}).get("dates") or []
        if not dates:
            continue
        m_max = max(dates)
        if latest_any is None or m_max > latest_any:
            latest_any = m_max
        meta = ctx.loader.get_model_metadata(mid) or {}
        low = mid.split(":", 1)[-1].lower()
        team, sep, suff = low.partition("-")
        is_official = bool(meta.get("ensemble_of_hub_models")) or (
            bool(sep)
            and (team.endswith("hub") or team == "respicast" or "hubensemble" in low)
            and ("ensemble" in suff or suff.endswith("_ens"))
        )
        is_ens = is_official or ("ensemble" in low) or low.endswith("_ens")
        if is_official and (latest_official_ens is None or m_max > latest_official_ens):
            latest_official_ens = m_max
        if is_ens and (latest_any_ens is None or m_max > latest_any_ens):
            latest_any_ens = m_max

    latest_ens = latest_official_ens or latest_any_ens
    if latest_any:
        if latest_ens:
            try:
                gap = (date.fromisoformat(latest_any[:10]) - date.fromisoformat(latest_ens[:10])).days
                if gap <= 14:
                    return latest_ens
            except ValueError:
                return latest_ens
        return latest_any
    for s in sorted(ctx.loader.get_forecast_seasons() or [], reverse=True):
        rs = ctx.loader.get_dates_for_season(s)
        if rs:
            return max(rs)
    return ctx.loader.get_latest_reference_date()


def _resolve_jurisdiction(place_info: Dict[str, Any]) -> Dict[str, Any]:
    """Determine country scope, US FIPS/HHS mapping, and Nextstrain region cleanly."""
    pkey = str(place_info.get("key") or "")
    geo_kind = str(place_info.get("geo_kind") or "")
    sfips = place_info.get("state_fips")

    is_us = (
        pkey == "US"
        or pkey in US_STATES_REF
        or sfips in US_STATES_REF
        or geo_kind in ("us-states", "us-metrocast")
    )
    if is_us:
        state_fips = pkey if pkey in US_STATES_REF else sfips
        hhs_num = US_FIPS_TO_HHS.get(state_fips) if state_fips and state_fips != "US" else None
        hhs_meta = HHS_REGIONS.get(hhs_num) if hhs_num else None
        feed_loc = state_fips if state_fips in US_STATES_REF else "US"
        feed_loc_name = US_STATES_REF.get(feed_loc, {}).get("name") or place_info.get("name") or "United States"
        return {
            "jurisdiction_scope": "us",
            "country_iso2": "US",
            "clade_region": "North America",
            "us_feed_loc": feed_loc,
            "us_feed_loc_name": feed_loc_name,
            "hhs_region": hhs_num,
            "hhs_region_label": hhs_meta["name"] if hhs_meta else None,
            "hhs_region_short": hhs_meta["short"] if hhs_meta else None,
        }

    if pkey == "GB" or pkey.startswith("GB-") or geo_kind == "uk-nations":
        return {
            "jurisdiction_scope": "gb",
            "country_iso2": "GB",
            "clade_region": "Europe",
            "us_feed_loc": None,
            "us_feed_loc_name": None,
            "hhs_region": None,
            "hhs_region_label": None,
            "hhs_region_short": None,
        }

    iso2 = pkey.split("-", 1)[0].upper() if pkey else None
    if iso2 and (iso2 in EUROPE_REF or geo_kind == "eu-countries"):
        return {
            "jurisdiction_scope": "eu",
            "country_iso2": iso2,
            "clade_region": "Europe",
            "us_feed_loc": None,
            "us_feed_loc_name": None,
            "hhs_region": None,
            "hhs_region_label": None,
            "hhs_region_short": None,
        }

    intl_iso2 = (
        "CA" if (geo_kind in ("ca-provinces", "ca-ontario") or pkey == "CA" or str(pkey).startswith("CA-") or str(pkey).startswith("CA:")) else
        "CD" if (geo_kind == "cd-provinces" or pkey == "CD" or str(pkey).startswith("CD-")) else
        "CN" if (geo_kind == "cn-national" or pkey == "CN") else
        None
    )
    intl_scope_map = {"CA": "ca", "CD": "cd", "CN": "cn"}
    intl_clade_map = {"CA": "North America"}
    return {
        "jurisdiction_scope": intl_scope_map.get(intl_iso2, "other"),
        "country_iso2": intl_iso2,
        "clade_region": intl_clade_map.get(intl_iso2),
        "us_feed_loc": None,
        "us_feed_loc_name": None,
        "hhs_region": None,
        "hhs_region_label": None,
        "hhs_region_short": None,
    }


def _match_place_key(requested: Optional[str], places: Dict[str, Dict[str, Any]]) -> Tuple[str, bool]:
    """Resolve user-supplied place key / abbr / name cleanly with deterministic default."""
    if not places:
        return "", False
    if requested:
        raw = requested.strip()
        if raw in places:
            return raw, False
        low = raw.lower()
        for k, info in places.items():
            if k.lower() == low or str(info.get("abbr") or "").lower() == low or str(info.get("name") or "").lower() == low:
                return k, False
            for h in info.get("hubs") or []:
                if str(h.get("location_id") or "").lower() == low:
                    return k, False

    if "US" in places:
        return "US", bool(requested)
    # Prefer national-level place or highest-population place in catalog
    countries = [k for k, v in places.items() if v.get("level") == "country"]
    pool = countries or list(places.keys())
    best = max(pool, key=lambda k: (float(places[k].get("population") or 0), k))
    return best, bool(requested)


class BriefingBuilder:
    """Builds cached, multi-hub Place-First Briefings enriched with live external feeds."""

    def __init__(self, hub_manager: Any, feed_store: BriefingFeedStore) -> None:
        self.mgr = hub_manager
        self.feed_store = feed_store
        self._lock = threading.Lock()
        self._cache: Dict[str, Tuple[str, Dict[str, Any]]] = {}

    def invalidate(self) -> None:
        with self._lock:
            self._cache.clear()

    def _get_provider_contexts(self) -> Dict[str, Any]:
        """Map active hub_id -> HubContext across workspace and synced remote hubs."""
        _, providers, _ = self.mgr.catalog._gather_providers()
        return {p["id"]: p["ctx"] for p in providers}

    def _compute_sparklines(
        self,
        ctx: Any,
        target_id: str,
        location_ids: List[str],
        per_100k_pops: Dict[str, Optional[float]],
        limit: int = 10,
        is_proportion: bool = False,
    ) -> Dict[str, Dict[str, Any]]:
        """Batch extract last `limit` observed values + 1-wk change across many peer locations in one query."""
        if not location_ids:
            return {}
        try:
            df = ctx.loader._weekly_truth(target_id)
            if df is None or df.is_empty():
                return {}
            sub = (
                df.filter(pl.col("location").cast(pl.Utf8).is_in([str(x) for x in location_ids]))
                .select(["location", "target_end_date", "value"])
                .sort(["location", "target_end_date"])
            )
            if sub.is_empty():
                return {}
            out: Dict[str, Dict[str, Any]] = {}
            for loc_id, group in sub.group_by("location", maintain_order=False):
                lid = str(loc_id[0] if isinstance(loc_id, tuple) else loc_id)
                tail_rows = group.tail(limit).select(["target_end_date", "value"]).iter_rows()
                dates: List[str] = []
                vals: List[float] = []
                pop = per_100k_pops.get(lid)
                scale = (1e5 / float(pop)) if (_finite(pop) and float(pop) > 1) else (100.0 if is_proportion else 1.0)
                for d, v in tail_rows:
                    if _finite(v):
                        dates.append(str(d)[:10])
                        vals.append(round(float(v) * scale, 3))
                if not vals:
                    continue
                cur = vals[-1]
                prev = vals[-2] if len(vals) >= 2 else None
                out[lid] = {
                    "dates": dates,
                    "values": vals,
                    "latest": cur,
                    "latest_date": dates[-1],
                    "pct_1wk": _pct_delta(cur, prev),
                }
            return out
        except Exception as exc:
            logger.debug("Sparkline query failed for %s: %s", target_id, exc)
            return {}

    def _build_signal_entry(
        self,
        ctx: Any,
        hub_id: str,
        hub_label: str,
        hub_short: str,
        location_id: str,
        population: Optional[float],
        stream_summary: Optional[Dict[str, Any]],
        target_id: str,
        cat_streams: List[Dict[str, Any]],
        pathogen: str,
        pathogen_label: str,
        concept_id: Optional[str] = None,
        geo_kind: Optional[str] = None,
        ctxs: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        tm = ctx.config.get_target_metadata(target_id)
        if tm.get("is_categorical"):
            return None

        ref_date = _pick_latest_round_for_target(ctx, target_id, hub_id=hub_id) or (stream_summary or {}).get("ref_date")
        if not ref_date:
            return None
        cal = ctx.loader.get_calendar()
        season = cal.season_for_date(ref_date)
        all_seasons = sorted(ctx.loader.get_forecast_seasons() or [season], reverse=True)
        curves_seasons = all_seasons[:4] if season in all_seasons else [season, *all_seasons[:3]]

        per_100k = bool(tm.get("per_100k_capable", False) and _finite(population) and float(population) > 1)
        ranked_models = rank_ensemble_candidates(
            ctx.loader.scan_models(),
            target_id,
            ref_date,
            get_meta=ctx.loader.get_model_metadata,
            hub_id=hub_id,
        )
        model_id = ranked_models[0] if ranked_models else None

        # 1. Observed + Prior Seasons via get_season_curves (resolve scale_factor after reading raw magnitudes)
        raw_observed: List[Dict[str, Any]] = []
        raw_prior_seasons: List[Dict[str, Any]] = []
        raw_values: List[float] = []
        week_dates: List[str] = []
        season_curves_data: Dict[str, Any] = {}
        try:
            season_curves_data = ctx.loader.get_season_curves(target_id, location_id, curves_seasons)
            week_dates = list(season_curves_data.get("week_dates") or [])
            for c in season_curves_data.get("curves") or []:
                s_name = c.get("season")
                pts = [
                    {
                        "week": int(p["week"]),
                        "date": str(p["date"])[:10],
                        "raw_value": float(p["value"]),
                        "phase": p.get("phase"),
                    }
                    for p in (c.get("points") or [])
                    if _finite(p.get("value"))
                ]
                if not pts:
                    continue
                raw_values.extend(p["raw_value"] for p in pts)
                if s_name == season:
                    raw_observed = pts
                else:
                    raw_prior_seasons.append({"season": s_name, "points": pts})
        except Exception as exc:
            logger.debug("Season curves failed for %s/%s: %s", target_id, location_id, exc)

        # Fall back to _weekly_truth tail if focal season not in get_season_curves yet
        if not raw_observed:
            try:
                wt = ctx.loader._weekly_truth(target_id)
                sub = wt.filter(pl.col("location") == str(location_id)).sort("target_end_date").tail(26)
                for idx, (d, v) in enumerate(sub.select(["target_end_date", "value"]).iter_rows()):
                    if _finite(v):
                        rv = float(v)
                        raw_values.append(rv)
                        raw_observed.append({
                            "week": idx + 1,
                            "date": str(d)[:10],
                            "raw_value": rv,
                            "phase": None,
                        })
            except Exception:
                pass

        if not raw_values and _finite((stream_summary or {}).get("observed")):
            raw_values.append(float(stream_summary["observed"]))

        hub_obs = (
            ctx.next_data._observed(target_id)
            if hasattr(ctx, "next_data") and hasattr(ctx.next_data, "_observed")
            else None
        )
        if not hub_obs and raw_values:
            hub_obs = {"raw": ([], raw_values)}
        eff_scale, resolved_unit = _resolve_effective_scale(tm, hub_obs)
        if eff_scale == "proportion" and (stream_summary or {}).get("scale") == "percentage":
            eff_scale = "percentage"
            resolved_unit = "%"
        is_proportion = (eff_scale == "proportion") and not per_100k
        is_percent = (eff_scale in ("proportion", "percentage")) and not per_100k
        scale_factor = (1e5 / float(population)) if per_100k else (100.0 if is_proportion else 1.0)
        unit = "%" if is_percent else _short_unit(resolved_unit or tm.get("unit") or "", per_100k=per_100k)

        observed: List[Dict[str, Any]] = [
            {
                "week": p["week"],
                "date": p["date"],
                "value": round(p["raw_value"] * scale_factor, 3),
                "raw_value": p["raw_value"],
                "phase": p.get("phase"),
            }
            for p in raw_observed
        ]
        prior_seasons: List[Dict[str, Any]] = []
        for c in raw_prior_seasons:
            scaled_pts = [
                {
                    "week": pt["week"],
                    "date": pt["date"],
                    "value": round(pt["raw_value"] * scale_factor, 3),
                }
                for pt in c["points"]
            ]
            aligned_pts = []
            for pt in scaled_pts:
                wk_idx = int(pt["week"]) - 1
                mapped_date = week_dates[wk_idx] if 0 <= wk_idx < len(week_dates) else None
                if mapped_date:
                    aligned_pts.append({
                        "week": pt["week"],
                        "date": mapped_date,
                        "orig_date": pt["date"],
                        "value": pt["value"],
                    })
            peak_pt = max(scaled_pts, key=lambda x: x["value"])
            prior_seasons.append({
                "season": c["season"],
                "peak_value": peak_pt["value"],
                "peak_date": peak_pt["date"],
                "peak_week": peak_pt["week"],
                "points": aligned_pts,
            })

        # 2. Representative Official Ensemble Forecast Fan (fall through ranked candidates if top lacks this location)
        fan_payload: Optional[Dict[str, Any]] = None
        for cand_mid in ranked_models[:12]:
            try:
                raw_fan = ctx.loader.get_model_fan_data(cand_mid, target_id, location_id, ref_date)
                if raw_fan and raw_fan.get("target_end_dates") and any(_finite(x) for x in (raw_fan.get("median") or [])):
                    model_id = cand_mid
                    def _scale_arr(arr: List[Optional[float]]) -> List[Optional[float]]:
                        return [round(float(x) * scale_factor, 3) if _finite(x) else None for x in arr]

                    fan_payload = {
                        "model_id": cand_mid,
                        "model_display": display_model_name(cand_mid),
                        "ref_date": ref_date,
                        "horizons": raw_fan["horizons"],
                        "target_end_dates": [str(d)[:10] for d in raw_fan["target_end_dates"]],
                        "median": _scale_arr(raw_fan["median"]),
                        "q50_lower": _scale_arr(raw_fan["q50_lower"]),
                        "q50_upper": _scale_arr(raw_fan["q50_upper"]),
                        "q80_lower": _scale_arr(raw_fan["q80_lower"]),
                        "q80_upper": _scale_arr(raw_fan["q80_upper"]),
                        "q95_lower": _scale_arr(raw_fan["q95_lower"]),
                        "q95_upper": _scale_arr(raw_fan["q95_upper"]),
                    }
                    break
            except Exception as exc:
                logger.debug("Fan fetch failed for %s/%s: %s", cand_mid, location_id, exc)

        # Latest observation & forecast summary stats
        latest_obs_pt = observed[-1] if observed else None
        prev_obs_pt = observed[-2] if len(observed) >= 2 else None
        latest_obs = latest_obs_pt["value"] if latest_obs_pt else (stream_summary or {}).get("observed")
        prev_obs = prev_obs_pt["value"] if prev_obs_pt else None
        obs_date = latest_obs_pt["date"] if latest_obs_pt else (stream_summary or {}).get("obs_date")
        pct_change_1wk = _pct_delta(latest_obs, prev_obs)

        fc_end_median = None
        fc_end_date = None
        fc_end_q95 = None
        fc_horizon = None
        fc_change_pct = None
        if fan_payload and fan_payload["median"]:
            horizons_list = fan_payload.get("horizons") or []
            # Prefer furthest non-null near-term horizon (<= 4 wk) so long-horizon hubs headline near-term outlooks
            near_idxs = [
                i for i, mv in enumerate(fan_payload["median"])
                if _finite(mv) and (i < len(horizons_list) and int(horizons_list[i]) <= 4)
            ]
            chosen_idx = (
                near_idxs[-1]
                if near_idxs
                else next(
                    (i for i in range(len(fan_payload["median"]) - 1, -1, -1) if _finite(fan_payload["median"][i])),
                    None,
                )
            )
            if chosen_idx is not None:
                mv = fan_payload["median"][chosen_idx]
                fc_end_median = mv
                fc_end_date = fan_payload["target_end_dates"][chosen_idx]
                fc_horizon = horizons_list[chosen_idx] if chosen_idx < len(horizons_list) else None
                fc_end_q95 = [fan_payload["q95_lower"][chosen_idx], fan_payload["q95_upper"][chosen_idx]]
                fc_change_pct = _pct_delta(mv, latest_obs)

        # 3. Matched Rate-Change Categorical PMF by semantic concept (never attach hosp rate-change to ED %)
        rate_change_pmf: Optional[Dict[str, Any]] = None
        tid_low = str(target_id or "").lower()
        cid_low = str(concept_id or "").lower()
        is_ed_prop = is_percent or ("ed" in tid_low and "hosp" not in tid_low)

        def _cat_matches(c: Dict[str, Any]) -> bool:
            c_tid = str(c.get("target_id") or "").lower()
            c_cid = str(c.get("concept_id") or "").lower()
            if is_ed_prop:
                return "ed" in c_tid or (c_cid and "ed" in c_cid)
            if "ed" in c_tid and "hosp" not in tid_low:
                return False
            c_path = str(c.get("pathogen") or "").lower()
            if not c_path:
                if "flu" in c_tid or "influenza" in c_tid:
                    c_path = "influenza"
                elif "covid" in c_tid:
                    c_path = "covid19"
                elif "rsv" in c_tid:
                    c_path = "rsv"
            if c_path and pathogen and c_path != str(pathogen).lower():
                return False
            if c_cid and cid_low:
                return c_cid.startswith(cid_low) or cid_low in c_cid
            return ("hosp" in c_tid and "hosp" in tid_low) or (c.get("hub_id") == hub_id and not c_path)

        matched_cats = sorted(
            [c for c in cat_streams if _cat_matches(c)],
            key=lambda c: (0 if c.get("hub_id") == hub_id else 1),
        )
        if matched_cats:
            cat_spec = matched_cats[0]
            try:
                cat_hub_id = cat_spec.get("hub_id") or hub_id
                pmf_ctx = (ctxs or {}).get(cat_hub_id, ctx)
                cat_loc = str(cat_spec.get("location_id") or location_id)
                cat_ref = _pick_latest_round_for_target(pmf_ctx, cat_spec["target_id"], hub_id=cat_hub_id) or ref_date
                pmf_season = pmf_ctx.loader.get_calendar().season_for_date(cat_ref)
                pmf_ranked = rank_ensemble_candidates(
                    pmf_ctx.loader.scan_models(),
                    cat_spec["target_id"],
                    cat_ref,
                    get_meta=pmf_ctx.loader.get_model_metadata,
                    hub_id=cat_hub_id,
                )
                pmf_models = [pmf_ranked[0]] if pmf_ranked else None
                pmf_res = pmf_ctx.next_data.pmf(
                    cat_spec["target_id"],
                    pmf_season,
                    cat_loc,
                    round_date=cat_ref,
                    models=pmf_models,
                )
                m_map = pmf_res.get("models") or {}
                if not m_map and pmf_models:
                    pmf_res = pmf_ctx.next_data.pmf(
                        cat_spec["target_id"],
                        pmf_season,
                        cat_loc,
                        round_date=cat_ref,
                    )
                    m_map = pmf_res.get("models") or {}
                if m_map:
                    chosen_m = next((m for m in pmf_ranked if m in m_map), next(iter(m_map.keys())))
                    by_ref = m_map.get(chosen_m) or {}
                    used_ref = cat_ref if cat_ref in by_ref else (max(by_ref.keys()) if by_ref else None)
                    r_map = by_ref.get(used_ref, {}) if used_ref else {}
                    if r_map:
                        sorted_hs = sorted(r_map.keys(), key=lambda x: int(x))
                        pref_h = "1" if "1" in r_map else sorted_hs[0]
                        slot = r_map[pref_h]
                        rate_change_pmf = {
                            "target_id": cat_spec["target_id"],
                            "label": cat_spec.get("short") or cat_spec.get("label") or cat_spec["target_id"],
                            "ref_date": used_ref or cat_ref,
                            "horizon": int(pref_h),
                            "target_end_date": slot.get("target_end_date"),
                            "model_id": display_model_name(chosen_m),
                            "categories": pmf_res.get("categories") or list((slot.get("probs") or {}).keys()),
                            "probs": slot.get("probs") or {},
                        }
            except Exception as exc:
                logger.debug("PMF briefing fetch failed for %s: %s", cat_spec.get("target_id"), exc)

        # 4. Season Peak Outlook via peaks.season_view (when target has peak targets)
        peak_outlook: Optional[Dict[str, Any]] = None
        if model_id and hasattr(ctx.loader, "peaks") and ctx.loader.peaks.is_available(target_id):
            try:
                pk_res = ctx.loader.peaks.season_view(
                    target_id,
                    str(location_id),
                    ref_date,
                    [model_id],
                    skill_scope="location",
                )
                if pk_res and pk_res.get("models"):
                    m_pk = pk_res["models"][0]
                    timing = m_pk.get("timing")
                    size = m_pk.get("size")
                    obs_pk = pk_res.get("observed")
                    if timing or size:
                        def _scale_val(val: Any) -> Optional[float]:
                            return round(float(val) * scale_factor, 3) if _finite(val) else None

                        def _scale_pair(pair: Any) -> Optional[List[Optional[float]]]:
                            if not isinstance(pair, (list, tuple)) or len(pair) < 2:
                                return None
                            return [_scale_val(pair[0]), _scale_val(pair[1])]

                        peak_outlook = {
                            "model_id": display_model_name(model_id),
                            "timing": {
                                "median": timing.get("median"),
                                "mode": timing.get("mode"),
                                "mode_prob": timing.get("mode_prob"),
                                "i50": timing.get("i50"),
                                "i90": timing.get("i90"),
                            } if timing else None,
                            "size": {
                                "median": _scale_val(size.get("median")),
                                "i50": _scale_pair(size.get("i50")),
                                "i90": _scale_pair(size.get("i90")),
                                "i95": _scale_pair(size.get("i95")),
                            } if size else None,
                            "observed": {
                                "value": _scale_val(obs_pk.get("value")),
                                "dates": obs_pk.get("dates"),
                                "final": bool(obs_pk.get("final")),
                            } if obs_pk else None,
                        }
            except Exception as exc:
                logger.debug("Peak outlook failed for %s/%s: %s", target_id, location_id, exc)

        t_short = tm.get("short_name") or tm.get("display_name") or target_id
        label = _clean_signal_label(t_short, pathogen_label, pathogen)
        return {
            "signal_id": f"{hub_id}::{target_id}",
            "hub_id": hub_id,
            "hub_label": hub_label,
            "hub_short": hub_short,
            "geo_kind": geo_kind or (stream_summary or {}).get("geo_kind"),
            "concept_id": concept_id,
            "target_id": target_id,
            "target_short": label,
            "label": label,
            "pathogen": pathogen,
            "pathogen_label": pathogen_label,
            "location_id": location_id,
            "season": season,
            "ref_date": ref_date,
            "obs_date": obs_date,
            "horizon_offset_days": int(cal.horizon_offset_days),
            "scale": eff_scale,
            "unit": unit,
            "raw_unit": tm.get("unit") or "",
            "per_100k": per_100k,
            "model_id": model_id,
            "model_display": display_model_name(model_id),
            "latest_obs": latest_obs,
            "prev_obs": prev_obs,
            "pct_change_1wk": pct_change_1wk,
            "forecast_end_median": fc_end_median,
            "forecast_end_date": fc_end_date,
            "forecast_end_q95": fc_end_q95,
            "forecast_horizon": fc_horizon,
            "forecast_change_pct": fc_change_pct,
            "activity": (stream_summary or {}).get("activity"),
            "observed": observed,
            "prior_seasons": prior_seasons,
            "fan": fan_payload,
            "rate_change_pmf": rate_change_pmf,
            "peak_outlook": peak_outlook,
            "calibration": None,  # populated separately for focal calibration section
        }

    def _evaluate_signal_calibration(
        self,
        ctx: Any,
        signal: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Evaluate local forecast skill at this place + target for the current season."""
        try:
            from viz.core.evaluation import EvaluationParams

            res = ctx.eval_engine.evaluate(
                EvaluationParams(
                    target=signal["target_id"],
                    location=str(signal["location_id"]),
                    season=signal["season"],
                )
            )
            ranked = [r for r in res.rankings if r.get("has_data_in_scope")]
            if not ranked:
                return None
            top_rows = []
            focal_entry = None
            err_scale = 100.0 if (signal.get("scale") == "proportion" and not signal.get("per_100k")) else 1.0
            for idx, r in enumerate(ranked):
                row = {
                    "rank": idx + 1,
                    "model_id": r.get("model_id"),
                    "relative_wis": round(float(r["relative_wis"]), 3) if _finite(r.get("relative_wis")) else None,
                    "wis": round(float(r["wis"]) * err_scale, 2) if _finite(r.get("wis")) else None,
                    "mae": round(float(r["mae"]) * err_scale, 2) if _finite(r.get("mae")) else None,
                    "cov50": round(float(r["cov50"]), 1) if _finite(r.get("cov50")) else None,
                    "cov95": round(float(r["cov95"]), 1) if _finite(r.get("cov95")) else None,
                    "count": int(r.get("count") or 0),
                    "rounds": int(r.get("scope_rounds_available") or 0),
                }
                if r.get("model_id") == signal.get("model_id"):
                    focal_entry = row
                if len(top_rows) < 6:
                    top_rows.append(row)

            # Ensure focal ensemble appears even if ranked below top 6
            if focal_entry and all(t["model_id"] != focal_entry["model_id"] for t in top_rows):
                top_rows.append(focal_entry)

            return {
                "signal_id": signal["signal_id"],
                "signal_label": signal["label"],
                "hub_id": signal["hub_id"],
                "target_id": signal["target_id"],
                "location_id": signal["location_id"],
                "season": signal["season"],
                "baseline_model": res.baseline_model,
                "focal_model": focal_entry,
                "total_models": len(ranked),
                "models": top_rows,
            }
        except Exception as exc:
            logger.debug("Local calibration eval failed for %s: %s", signal.get("signal_id"), exc)
            return None

    def _build_external_feeds_payload(
        self,
        juris: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Extract place-matched series from all locally cached external Parquet feeds."""
        scope = juris["jurisdiction_scope"]
        us_loc = juris["us_feed_loc"]
        us_loc_name = juris["us_feed_loc_name"]
        hhs_reg = juris["hhs_region"]
        iso2 = juris["country_iso2"]
        clade_region = juris["clade_region"]

        cfa_rt_items: List[Dict[str, Any]] = []
        wastewater_items: List[Dict[str, Any]] = []
        ed_visit_items: List[Dict[str, Any]] = []
        nrevss_items: List[Dict[str, Any]] = []
        flu_subtypes: Optional[Dict[str, Any]] = None
        ukhsa_items: List[Dict[str, Any]] = []
        clades_list: List[Dict[str, Any]] = []

        # 1. CDC CFA Rt (US state or National)
        if scope == "us" and us_loc:
            df_rt = self.feed_store.read_feed("cdc_cfa_rt")
            if df_rt is not None and df_rt.height > 0:
                sub = df_rt.filter(pl.col("location_id") == us_loc).sort("date")
                for (path_val,), grp in sub.group_by(["pathogen"], maintain_order=True):
                    tail = grp.tail(16)
                    pts = [
                        {
                            "date": str(r[0])[:10],
                            "median": round(float(r[1]), 3),
                            "lower": round(float(r[2]), 3) if _finite(r[2]) else None,
                            "upper": round(float(r[3]), 3) if _finite(r[3]) else None,
                            "p_growing": round(float(r[4]), 3) if _finite(r[4]) else None,
                            "category": r[5],
                        }
                        for r in tail.select(["date", "median", "lower", "upper", "p_growing", "category"]).iter_rows()
                    ]
                    if pts:
                        latest = pts[-1]
                        cfa_rt_items.append({
                            "pathogen": str(path_val),
                            "label": "Influenza" if path_val == "flu" else ("COVID-19" if path_val == "covid-19" else str(path_val).upper()),
                            "geo_scope": us_loc_name,
                            "latest": latest,
                            "series": pts,
                        })

        # 2. CDC NWSS Wastewater (US state or site-weighted US aggregate)
        if scope == "us" and us_loc:
            df_nw = self.feed_store.read_feed("cdc_nwss")
            if df_nw is not None and df_nw.height > 0:
                sub = df_nw.filter(pl.col("location_id") == us_loc).sort("week_end")
                for (path_val,), grp in sub.group_by(["pathogen"], maintain_order=True):
                    tail = grp.tail(16)
                    pts = [
                        {
                            "date": str(r[0])[:10],
                            "value": round(float(r[1]), 2),
                            "sites": int(r[2] or 0),
                            "is_national_agg": bool(r[3]),
                        }
                        for r in tail.select(["week_end", "wval", "sites", "is_national_agg"]).iter_rows()
                    ]
                    if pts:
                        cur = pts[-1]
                        prev = pts[-2] if len(pts) >= 2 else None
                        wastewater_items.append({
                            "pathogen": str(path_val),
                            "label": "Influenza A" if path_val == "flu" else ("SARS-CoV-2" if path_val == "covid-19" else "RSV"),
                            "geo_scope": us_loc_name if not cur["is_national_agg"] else f"{us_loc_name} (site-weighted avg)",
                            "latest_date": cur["date"],
                            "latest_wval": cur["value"],
                            "sites": cur["sites"],
                            "pct_1wk": _pct_delta(cur["value"], prev["value"] if prev else None),
                            "series": pts,
                        })

        # 3. CDC NSSP Emergency Dept. Visits %
        if scope == "us" and us_loc:
            df_ed = self.feed_store.read_feed("cdc_nssp_ed")
            if df_ed is not None and df_ed.height > 0:
                sub = df_ed.filter(pl.col("location_id") == us_loc).sort("week_end")
                for (path_val,), grp in sub.group_by(["pathogen"], maintain_order=True):
                    tail = grp.tail(16)
                    pts = [
                        {"date": str(r[0])[:10], "value": round(float(r[1]), 2)}
                        for r in tail.select(["week_end", "percent_visits"]).iter_rows()
                    ]
                    if pts:
                        cur = pts[-1]
                        prev = pts[-2] if len(pts) >= 2 else None
                        lbl = {"flu": "Influenza", "covid-19": "COVID-19", "rsv": "RSV", "ari": "Combined ARI"}.get(str(path_val), str(path_val))
                        ed_visit_items.append({
                            "pathogen": str(path_val),
                            "label": lbl,
                            "geo_scope": us_loc_name,
                            "latest_date": cur["date"],
                            "latest_pct": cur["value"],
                            "pct_1wk": _pct_delta(cur["value"], prev["value"] if prev else None),
                            "series": pts,
                        })

        # 4. CDC NREVSS National / Regional Lab Positivity (COVID-19 & RSV)
        if scope == "us":
            df_nr = self.feed_store.read_feed("cdc_nrevss")
            if df_nr is not None and df_nr.height > 0:
                # Prefer matching location_id, else national "US"
                sub = df_nr.filter(pl.col("location_id") == us_loc)
                geo_used = us_loc_name
                if sub.is_empty():
                    sub = df_nr.filter(pl.col("location_id") == "US")
                    geo_used = "United States (National sentinel labs)"
                sub = sub.sort("week_end")
                for (path_val,), grp in sub.group_by(["pathogen"], maintain_order=True):
                    tail = grp.tail(16)
                    pts = [
                        {"date": str(r[0])[:10], "value": round(float(r[1]), 2)}
                        for r in tail.select(["week_end", "percent_positivity"]).iter_rows()
                    ]
                    if pts:
                        cur = pts[-1]
                        prev = pts[-2] if len(pts) >= 2 else None
                        nrevss_items.append({
                            "pathogen": str(path_val),
                            "label": "COVID-19" if path_val == "covid-19" else ("RSV" if path_val == "rsv" else str(path_val).upper()),
                            "geo_scope": geo_used,
                            "latest_date": cur["date"],
                            "latest_pct": cur["value"],
                            "pct_1wk": _pct_delta(cur["value"], prev["value"] if prev else None),
                            "series": pts,
                        })

        # 5. Influenza Subtype Breakdown (Delphi HHS Clinical + WHO FluNet)
        df_who = self.feed_store.read_feed("who_flunet")
        df_delphi = self.feed_store.read_feed("delphi_fluview")

        if scope == "us":
            delphi_reg = f"hhs{hhs_reg}" if hhs_reg else "US"
            delphi_scope_label = juris.get("hhs_region_label") or "United States (National Clinical Labs)"
            delphi_series: List[Dict[str, Any]] = []
            if df_delphi is not None and df_delphi.height > 0:
                sub = df_delphi.filter(pl.col("region") == delphi_reg).sort("week_end").tail(16)
                if sub.is_empty() and delphi_reg != "US":
                    sub = df_delphi.filter(pl.col("region") == "US").sort("week_end").tail(16)
                    delphi_scope_label = "United States (National Clinical Labs)"
                for r in sub.select(["week_end", "total_specimens", "total_a", "total_b", "percent_positive", "percent_a", "percent_b"]).iter_rows():
                    delphi_series.append({
                        "date": str(r[0])[:10],
                        "specimens": int(r[1] or 0),
                        "inf_a": int(r[2] or 0),
                        "inf_b": int(r[3] or 0),
                        "pct_pos": round(float(r[4]), 2) if _finite(r[4]) else None,
                        "pct_a": round(float(r[5]), 2) if _finite(r[5]) else None,
                        "pct_b": round(float(r[6]), 2) if _finite(r[6]) else None,
                    })

            who_us_series: List[Dict[str, Any]] = []
            if df_who is not None and df_who.height > 0:
                sub_w = df_who.filter(pl.col("location_id") == "US").sort("week_start").tail(16)
                for r in sub_w.select(["week_start", "spec_processed", "ah1n1pdm09", "ah3n2", "a_unsubtyped", "inf_a", "inf_b", "rsv"]).iter_rows():
                    who_us_series.append({
                        "date": str(r[0])[:10],
                        "spec_processed": int(r[1] or 0),
                        "ah1n1pdm09": int(r[2] or 0),
                        "ah3n2": int(r[3] or 0),
                        "a_unsubtyped": int(r[4] or 0),
                        "inf_a": int(r[5] or 0),
                        "inf_b": int(r[6] or 0),
                        "rsv": int(r[7] or 0),
                    })

            if delphi_series or who_us_series:
                # Merge weekly WHO H1N1/H3N2 subtype composition with Delphi regional clinical positivity
                latest_d = delphi_series[-1] if delphi_series else None
                # Latest WHO week with positive flu detections
                latest_w = next((x for x in reversed(who_us_series) if (x["inf_a"] + x["inf_b"]) > 0), who_us_series[-1] if who_us_series else None)
                flu_subtypes = {
                    "source": "Delphi FluView Clinical + WHO FluNet",
                    "geo_scope": delphi_scope_label,
                    "subtyping_geo_scope": "United States (WHO FluNet)",
                    "latest_date": (latest_d or {}).get("date") or (latest_w or {}).get("date"),
                    "percent_positive": (latest_d or {}).get("pct_pos"),
                    "total_specimens": (latest_d or {}).get("specimens"),
                    "latest_counts": latest_w,
                    "delphi_latest": latest_d,
                    "series": who_us_series if who_us_series else delphi_series,
                    "clinical_series": delphi_series,
                }
        elif iso2 and df_who is not None and df_who.height > 0:
            sub_w = df_who.filter(pl.col("location_id") == iso2).sort("week_start").tail(16)
            geo_scope = (
                (str(sub_w["country_name"][-1]) if not sub_w.is_empty() and sub_w["country_name"][-1] else None)
                or EUROPE_REF.get(iso2, {}).get("name")
                or _INTL_COUNTRY_NAMES.get(iso2)
                or iso2
            )
            if sub_w.is_empty() and (scope in ("eu", "gb") or iso2 in EUROPE_REF):
                # Aggregate WHO European Region counts cleanly when country hasn't reported individually
                eur_df = df_who.filter(pl.col("who_region") == "EUR")
                if eur_df.height > 0:
                    sub_w = (
                        eur_df.group_by("week_start")
                        .agg([
                            pl.col("spec_processed").sum(),
                            pl.col("ah1n1pdm09").sum(),
                            pl.col("ah3n2").sum(),
                            pl.col("a_unsubtyped").sum(),
                            pl.col("inf_a").sum(),
                            pl.col("inf_b").sum(),
                            pl.col("rsv").sum(),
                            pl.col("flu_pos_num").sum(),
                            pl.col("flu_pos_den").sum(),
                        ])
                        .sort("week_start")
                        .tail(16)
                    )
                    geo_scope = "WHO European Region (aggregate)"
            if sub_w.height > 0:
                # Positivity uses only the source reports that include a tested denominator (see FEED_SCHEMAS)
                pos_by_week = {
                    str(wk)[:10]: (num, den)
                    for wk, num, den in sub_w.select(["week_start", "flu_pos_num", "flu_pos_den"]).iter_rows()
                }
                who_series = [
                    {
                        "date": str(r[0])[:10],
                        "spec_processed": int(r[1] or 0),
                        "ah1n1pdm09": int(r[2] or 0),
                        "ah3n2": int(r[3] or 0),
                        "a_unsubtyped": int(r[4] or 0),
                        "inf_a": int(r[5] or 0),
                        "inf_b": int(r[6] or 0),
                        "rsv": int(r[7] or 0),
                    }
                    for r in sub_w.select(["week_start", "spec_processed", "ah1n1pdm09", "ah3n2", "a_unsubtyped", "inf_a", "inf_b", "rsv"]).iter_rows()
                ]
                latest_w = next((x for x in reversed(who_series) if (x["inf_a"] + x["inf_b"]) > 0), who_series[-1])
                spec_nb = latest_w.get("spec_processed") or 0
                pos_num, pos_den = pos_by_week.get(latest_w["date"], (None, None))
                pct_pos = round((pos_num / pos_den) * 100.0, 2) if pos_den and pos_num is not None else None
                flu_subtypes = {
                    "source": "WHO RespiMart FluNet",
                    "geo_scope": geo_scope,
                    "subtyping_geo_scope": geo_scope,
                    "latest_date": latest_w["date"],
                    "percent_positive": pct_pos,
                    "total_specimens": spec_nb,
                    "latest_counts": latest_w,
                    "series": who_series,
                }

        # 6. UKHSA England / UK Respiratory PCR Positivity
        if scope == "gb":
            df_uk = self.feed_store.read_feed("ukhsa_resp")
            if df_uk is not None and df_uk.height > 0:
                for (path_val,), grp in df_uk.sort("week_end").group_by(["pathogen"], maintain_order=True):
                    # COVID-19 is published daily (a 7-day rolling average), the others weekly. Sample every
                    # series weekly so the trend spans 16 weeks and the change is week over week.
                    weekly_pts, was_daily = _weekly_points(grp.select(["week_end", "value"]).iter_rows(), 16)
                    pts = [{"date": d, "value": round(float(v), 2)} for d, v in weekly_pts]
                    if pts:
                        cur = pts[-1]
                        prev = pts[-2] if len(pts) >= 2 else None
                        ukhsa_items.append({
                            "pathogen": str(path_val),
                            "label": {"influenza": "Influenza", "covid-19": "COVID-19", "rsv": "RSV"}.get(str(path_val), str(path_val).title()),
                            "geo_scope": "England (UKHSA PCR testing, 7-day average)" if was_daily else "England (UKHSA PCR testing)",
                            "latest_date": cur["date"],
                            "latest_pct": cur["value"],
                            "pct_1wk": _pct_delta(cur["value"], prev["value"] if prev else None),
                            "series": pts,
                        })

        # 7. Nextstrain Clade Frequencies (regional North America / Europe)
        if clade_region:
            df_ns = self.feed_store.read_feed("nextstrain_clades")
            if df_ns is not None and df_ns.height > 0:
                sub = df_ns.filter(pl.col("region") == clade_region)
                for (path_val, sub_val), grp in sub.group_by(["pathogen", "subtype"], maintain_order=True):
                    dates = sorted({str(d)[:10] for d in grp.get_column("date").to_list()})
                    if not dates:
                        continue
                    dates = dates[-12:]
                    latest_dt = dates[-1]
                    # Keep clades ordered by latest date share (descending, Other last)
                    latest_rows = grp.filter(pl.col("date") == latest_dt)
                    latest_map = {
                        str(r[0]): round(float(r[1]) * 100.0, 1)
                        for r in latest_rows.select(["clade", "frequency"]).iter_rows()
                    }
                    all_clades = sorted(
                        {str(c) for c in grp.filter(pl.col("date").is_in(dates)).get_column("clade").to_list()},
                        key=lambda c: (c == "Other", -(latest_map.get(c, 0.0)), c),
                    )
                    date_idx = {d: i for i, d in enumerate(dates)}
                    series_by_clade: Dict[str, List[float]] = {c: [0.0] * len(dates) for c in all_clades}
                    for dt_s, cl_s, freq in grp.filter(pl.col("date").is_in(dates)).select(["date", "clade", "frequency"]).iter_rows():
                        di = date_idx.get(str(dt_s)[:10])
                        if di is not None and str(cl_s) in series_by_clade and _finite(freq):
                            series_by_clade[str(cl_s)][di] = round(float(freq) * 100.0, 1)
                    latest_shares = [
                        {"clade": c, "pct": latest_map[c]}
                        for c in all_clades
                        if c in latest_map and latest_map[c] > 0.0
                    ]
                    src = nextstrain_source(str(sub_val), clade_region)
                    clades_list.append({
                        "pathogen": str(path_val),
                        "subtype": str(sub_val),
                        "region": clade_region,
                        # shown with a link back; GISAID-based frequencies are credited to GISAID through Nextstrain
                        "source_url": src["url"],
                        "provenance": src["provenance"],
                        "latest_date": latest_dt,
                        "dates": dates,
                        "clades": all_clades,
                        "series_by_clade": series_by_clade,
                        "latest_shares": latest_shares,
                    })

        # 8. European ECDC ERVISS Surveillance (+ WHO FluNet positivity for non-US countries)
        ecdc_items: List[Dict[str, Any]] = []
        seen_ecdc_keys: set[Tuple[str, str]] = set()
        if scope in ("eu", "gb") or (iso2 and iso2 in EUROPE_REF):
            df_ecdc = self.feed_store.read_feed("ecdc_erviss")
            ecdc_specs = (
                ("sentinel_positivity", "flu", "Influenza sentinel positivity", "%"),
                ("sentinel_positivity", "covid-19", "SARS-CoV-2 sentinel positivity", "%"),
                ("sentinel_positivity", "rsv", "RSV sentinel positivity", "%"),
                ("ili_rate", "syndromic", "ILI consultation rate", "per 100k"),
                ("ari_rate", "syndromic", "ARI consultation rate", "per 100k"),
                ("sari_rate", "syndromic", "SARI hospitalization rate", "per 100k"),
            )
            if df_ecdc is not None and df_ecdc.height > 0:
                country_label = EUROPE_REF.get(iso2 or "", {}).get("name") or iso2 or "Europe"
                for ind, pval, lbl, unit in ecdc_specs:
                    sub = df_ecdc.filter(
                        (pl.col("location_id") == iso2) & (pl.col("indicator") == ind) & (pl.col("pathogen") == pval)
                    ).sort("week_end").tail(16) if iso2 else pl.DataFrame()
                    used_scope = country_label
                    if sub.is_empty():
                        sub = df_ecdc.filter(
                            (pl.col("location_id") == "EU") & (pl.col("indicator") == ind) & (pl.col("pathogen") == pval)
                        ).sort("week_end").tail(16)
                        used_scope = "EU/EEA (ECDC ERVISS)"
                    if sub.is_empty():
                        continue
                    pts = [
                        {"date": str(r[0])[:10], "value": round(float(r[1]), 2)}
                        for r in sub.select(["week_end", "value"]).iter_rows()
                    ]
                    if pts:
                        cur = pts[-1]
                        prev = pts[-2] if len(pts) >= 2 else None
                        seen_ecdc_keys.add((ind, pval))
                        ecdc_items.append({
                            "indicator": ind,
                            "pathogen": pval,
                            "label": lbl,
                            "unit": unit,
                            "source": "ECDC ERVISS",
                            "geo_scope": used_scope,
                            "latest_date": cur["date"],
                            "latest_value": cur["value"],
                            "pct_1wk": _pct_delta(cur["value"], prev["value"] if prev else None),
                            "series": pts,
                        })

        if scope != "us" and scope != "cd" and iso2 and df_who is not None and df_who.height > 0:
            sub_w = df_who.filter(pl.col("location_id") == iso2).sort("week_start").tail(16)
            country_label = (
                (str(sub_w["country_name"][-1]) if not sub_w.is_empty() and sub_w["country_name"][-1] else None)
                or EUROPE_REF.get(iso2, {}).get("name")
                or _INTL_COUNTRY_NAMES.get(iso2)
                or iso2
            )
            if not sub_w.is_empty():
                for pval, num_col, den_col, lbl in (
                    ("flu", "flu_pos_num", "flu_pos_den", "Influenza virological positivity"),
                    ("rsv", "rsv_pos_num", "rsv_pos_den", "RSV virological positivity"),
                ):
                    if ("sentinel_positivity", pval) in seen_ecdc_keys:
                        continue
                    pts = []
                    for wk_s, nv, dv in sub_w.select(["week_start", num_col, den_col]).iter_rows():
                        if dv and dv > 0 and nv is not None and nv >= 0:
                            pts.append({"date": str(wk_s)[:10], "value": round((float(nv) / float(dv)) * 100.0, 2)})
                    if pts:
                        cur = pts[-1]
                        prev = pts[-2] if len(pts) >= 2 else None
                        ecdc_items.append({
                            "indicator": "sentinel_positivity",
                            "pathogen": pval,
                            "label": lbl,
                            "unit": "%",
                            "source": "WHO FluNet",
                            "geo_scope": country_label,
                            "latest_date": cur["date"],
                            "latest_value": cur["value"],
                            "pct_1wk": _pct_delta(cur["value"], prev["value"] if prev else None),
                            "series": pts,
                        })

        return {
            "cfa_rt": cfa_rt_items,
            "wastewater": wastewater_items,
            "ed_visits": ed_visit_items,
            "nrevss_positivity": nrevss_items,
            "flu_subtypes": flu_subtypes,
            "ukhsa_positivity": ukhsa_items,
            "clades": clades_list,
            "ecdc_surveillance": ecdc_items,
        }

    def _build_peers_section(
        self,
        place_info: Dict[str, Any],
        juris: Dict[str, Any],
        catalog: Dict[str, Any],
        globe: Dict[str, Any],
        ctxs: Dict[str, Any],
        primary_sig: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Build child subregion table (e.g. HSAs or states) and regional peer table."""
        pkey = place_info["key"]
        regions = globe.get("regions") or {}
        places = catalog.get("places") or {}

        # Grab cached CFA Rt and NWSS latest per location_id for enrichment
        rt_by_loc: Dict[str, Dict[str, Any]] = {}
        df_rt = self.feed_store.read_feed("cdc_cfa_rt")
        focal_path = primary_sig["pathogen"] if primary_sig else "flu"
        if df_rt is not None and df_rt.height > 0:
            sub_rt = df_rt.filter(pl.col("pathogen") == focal_path).sort("date")
            for loc_id, dt_s, med, p_grow, cat in sub_rt.select(["location_id", "date", "median", "p_growing", "category"]).iter_rows():
                rt_by_loc[str(loc_id)] = {
                    "median": round(float(med), 2) if _finite(med) else None,
                    "p_growing": round(float(p_grow), 2) if _finite(p_grow) else None,
                    "category": cat,
                    "date": str(dt_s)[:10],
                }

        who_pos_by_loc: Dict[str, Dict[str, Any]] = {}
        df_who = self.feed_store.read_feed("who_flunet")
        if df_who is not None and df_who.height > 0:
            for loc_id, wk_s, pos_den, pos_num in df_who.sort("week_start").select(["location_id", "week_start", "flu_pos_den", "flu_pos_num"]).iter_rows():
                if pos_den and pos_den > 0 and pos_num is not None:
                    who_pos_by_loc[str(loc_id)] = {
                        "pct_pos": round((float(pos_num) / float(pos_den)) * 100.0, 1),
                        "date": str(wk_s)[:10],
                    }

        def _make_peer_rows(
            peer_keys: List[str],
            hub_id: Optional[str],
            target_id: Optional[str],
            use_per_100k: bool,
            is_proportion: bool = False,
        ) -> List[Dict[str, Any]]:
            # Map catalog place_key -> hub location_id for batch sparkline query
            loc_by_pkey: Dict[str, str] = {}
            pops_by_loc: Dict[str, Optional[float]] = {}
            for k in peer_keys:
                p_ent = places.get(k)
                if not p_ent:
                    continue
                if hub_id:
                    for h in p_ent.get("hubs") or []:
                        if h["hub_id"] == hub_id:
                            lid = str(h["location_id"])
                            loc_by_pkey[k] = lid
                            pops_by_loc[lid] = p_ent.get("population") if use_per_100k else None
                            break

            sparks: Dict[str, Dict[str, Any]] = {}
            if hub_id and target_id and hub_id in ctxs and loc_by_pkey:
                sparks = self._compute_sparklines(
                    ctxs[hub_id],
                    target_id,
                    list(set(loc_by_pkey.values())),
                    pops_by_loc,
                    is_proportion=is_proportion,
                )

            rows: List[Dict[str, Any]] = []
            for k in peer_keys:
                p_ent = places.get(k)
                g_reg = regions.get(k) or {}
                if not p_ent:
                    continue
                lid = loc_by_pkey.get(k)
                sp = sparks.get(lid or "") or {}
                # Fall back to matching globe stream stats if sparkline target differs
                matched_stream = next(
                    (s for s in (g_reg.get("streams") or []) if target_id and s.get("target_id") == target_id and s.get("hub_id") == hub_id),
                    None,
                )
                fallback_obs = (matched_stream or {}).get("observed")
                if fallback_obs is not None and is_proportion:
                    fallback_obs = round(float(fallback_obs) * 100.0, 3)
                val = sp.get("latest") if sp.get("latest") is not None else fallback_obs
                pct_1wk = sp.get("pct_1wk") if sp.get("pct_1wk") is not None else (matched_stream or {}).get("trend_pct")
                rt_info = rt_by_loc.get(k)
                who_info = who_pos_by_loc.get(k)
                rows.append({
                    "key": k,
                    "location_id": lid or k,
                    "name": p_ent["name"],
                    "abbr": p_ent["abbr"],
                    "level": p_ent["level"],
                    "value": val,
                    "activity": (matched_stream or {}).get("activity") or g_reg.get("composite_activity"),
                    "pct_1wk": pct_1wk,
                    "sparkline": sp.get("values") or [],
                    "rt": rt_info,
                    "who_pct_pos": (who_info or {}).get("pct_pos"),
                })
            # Sort descending by activity/value so highest intensity appears first
            rows.sort(
                key=lambda r: (
                    r["activity"] is None,
                    -(float(r["activity"]) if r["activity"] is not None else 0.0),
                    -(float(r["value"]) if r["value"] is not None else 0.0),
                    r["name"],
                )
            )
            return rows

        # Group 1: Direct subregions (e.g., states within US, HSAs within MA/TX/etc.)
        child_keys = [k for k in (place_info.get("children") or []) if k in places]
        subregion_rows: List[Dict[str, Any]] = []
        subregion_label = ""
        if child_keys:
            # Find shared non-categorical hub+target covering child keys
            sub_hub = None
            sub_target = None
            sub_unit = ""
            sub_per_100k = False
            sub_is_prop = False
            if primary_sig and any(
                h["hub_id"] == primary_sig["hub_id"]
                and any((t.get("target_id") or t.get("id")) == primary_sig["target_id"] for t in (h.get("targets") or []))
                for ch_k in child_keys
                for h in (places[ch_k].get("hubs") or [])
            ):
                sub_hub = primary_sig["hub_id"]
                sub_target = primary_sig["target_id"]
                sub_unit = primary_sig["unit"]
                sub_per_100k = primary_sig["per_100k"]
                sub_is_prop = (primary_sig.get("scale") == "proportion") and not sub_per_100k
            else:
                pair_counts: Dict[Tuple[str, str], int] = {}
                pair_meta: Dict[Tuple[str, str], Tuple[Dict[str, Any], Dict[str, Any]]] = {}
                for ch_k in child_keys:
                    ch_p = places[ch_k]
                    for h_ent in ch_p.get("hubs") or []:
                        hid = h_ent["hub_id"]
                        for t_ent in h_ent.get("targets") or []:
                            tid = t_ent.get("target_id") or t_ent.get("id")
                            if not tid or hid not in ctxs:
                                continue
                            tm0 = ctxs[hid].config.get_target_metadata(tid)
                            if tm0.get("is_categorical"):
                                continue
                            key_pair = (hid, tid)
                            pair_counts[key_pair] = pair_counts.get(key_pair, 0) + 1
                            pair_meta.setdefault(key_pair, (tm0, ch_p))
                if pair_counts:
                    def _pair_rank(item: Tuple[Tuple[str, str], int]) -> Tuple[Any, ...]:
                        (hid, tid), cnt = item
                        tm0, _ = pair_meta[(hid, tid)]
                        tid_low = tid.lower()
                        is_prop = tm0.get("scale") == "proportion" and not tm0.get("per_100k_capable")
                        is_flag = any(w in tid_low for w in ("hosp", "admission", "ili", "ari"))
                        return (cnt, 0 if is_prop else 1, 1 if is_flag else 0, tid)

                    (sub_hub, sub_target), _ = max(pair_counts.items(), key=_pair_rank)
                    tm0, sample_p = pair_meta[(sub_hub, sub_target)]
                    sub_obs_map = (
                        ctxs[sub_hub].next_data._observed(sub_target)
                        if hasattr(ctxs[sub_hub], "next_data") and hasattr(ctxs[sub_hub].next_data, "_observed")
                        else None
                    )
                    sub_eff_scale, sub_res_unit = _resolve_effective_scale(tm0, sub_obs_map)
                    sub_per_100k = bool(tm0.get("per_100k_capable")) and bool(sample_p.get("population"))
                    sub_is_prop = (sub_eff_scale == "proportion") and not sub_per_100k
                    sub_is_pct = (sub_eff_scale in ("proportion", "percentage")) and not sub_per_100k
                    sub_unit = "%" if sub_is_pct else _short_unit(sub_res_unit or tm0.get("unit") or "", per_100k=sub_per_100k)
            subregion_rows = _make_peer_rows(child_keys, sub_hub, sub_target, sub_per_100k, is_proportion=sub_is_prop)
            if pkey == "US":
                subregion_label = "By State"
            else:
                subregion_label = f"Within {place_info['name']}"
            return {
                "title": subregion_label,
                "unit": sub_unit,
                "focal_key": pkey,
                "hub_id": sub_hub,
                "target_id": sub_target,
                "ref_date": (primary_sig or {}).get("ref_date"),
                "model_id": (primary_sig or {}).get("model_id"),
                "rows": subregion_rows[:24],
                "total_count": len(subregion_rows),
            }

        # Only show spatial breakdown when the current place actually contains child sub-regions.
        return {"title": "", "unit": "", "focal_key": pkey, "rows": [], "total_count": 0}

    @staticmethod
    def _drc_national_and_zones(
        df_ocha: Optional[pl.DataFrame],
    ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
        if df_ocha is None or df_ocha.is_empty():
            return None, [], {"latest_date": None, "total_zones": 0, "active_zones_14d": 0, "rows": []}

        lvl0 = df_ocha.filter(pl.col("location_level") == "0")
        cases_map: Dict[str, float] = {}
        deaths_map: Dict[str, float] = {}
        susp_cases: Optional[Tuple[str, float]] = None
        susp_deaths: Optional[Tuple[str, float]] = None
        src_name = "INRB-UMIE"
        for dt_s, meas, cls, val, src in lvl0.sort("date").select(
            ["date", "measure", "classification", "value", "source"]
        ).iter_rows():
            dt = str(dt_s)[:10]
            if not _finite(val):
                continue
            fv = float(val)
            if cls == "confirmed" and meas == "cases":
                cases_map[dt] = fv
                if src:
                    src_name = str(src)
            elif cls == "confirmed" and meas == "deaths":
                deaths_map[dt] = fv
            elif cls == "suspected" and meas == "cases":
                susp_cases = (dt, fv)
            elif cls == "suspected" and meas == "deaths":
                susp_deaths = (dt, fv)

        all_dates = sorted(set(cases_map.keys()) | set(deaths_map.keys()))
        c_dates = sorted(cases_map.keys())
        d_dates = sorted(deaths_map.keys())

        def _window_delta(val_map: Dict[str, float], sdates: List[str], dt: str, days: int) -> Optional[float]:
            cur_v = val_map.get(dt)
            if cur_v is None or not sdates:
                return None
            target_prior = (date.fromisoformat(dt) - timedelta(days=days)).isoformat()
            idx = bisect_right(sdates, target_prior) - 1
            if idx < 0:
                return None
            p_dt = sdates[idx]
            gap = (date.fromisoformat(dt) - date.fromisoformat(p_dt)).days
            if gap <= 0 or gap > days + 5:
                return None
            raw_d = cur_v - val_map[p_dt]
            scaled = raw_d * (float(days) / float(gap)) if gap != days else raw_d
            return max(0.0, round(scaled))

        epi_curve: List[Dict[str, Any]] = []
        for dt in all_dates:
            c_val = cases_map.get(dt)
            d_val = deaths_map.get(dt)
            w7_c = _window_delta(cases_map, c_dates, dt, 7)
            w7_d = _window_delta(deaths_map, d_dates, dt, 7)
            epi_curve.append({
                "date": dt,
                "cum_cases": int(round(c_val)) if c_val is not None else None,
                "cum_deaths": int(round(d_val)) if d_val is not None else None,
                "new_cases_7d": int(w7_c) if w7_c is not None else None,
                "new_deaths_7d": int(w7_d) if w7_d is not None else None,
            })

        national: Optional[Dict[str, Any]] = None
        if c_dates:
            lat_dt = c_dates[-1]
            cum_c = int(round(cases_map[lat_dt]))
            cum_d = int(round(deaths_map.get(lat_dt, deaths_map.get(d_dates[-1], 0)))) if d_dates else 0
            new7 = _window_delta(cases_map, c_dates, lat_dt, 7)
            new14 = _window_delta(cases_map, c_dates, lat_dt, 14)
            new_d7 = _window_delta(deaths_map, d_dates, lat_dt, 7) if lat_dt in deaths_map else None
            prior7_dt = (date.fromisoformat(lat_dt) - timedelta(days=7)).isoformat()
            p7_idx = bisect_right(c_dates, prior7_dt) - 1
            prev7 = _window_delta(cases_map, c_dates, c_dates[p7_idx], 7) if p7_idx >= 0 else None
            national = {
                "date": lat_dt,
                "cum_cases": cum_c,
                "cum_deaths": cum_d,
                "cfr_pct": round((cum_d / cum_c) * 100.0, 1) if cum_c > 0 else None,
                "new_cases_7d": int(new7) if new7 is not None else None,
                "prev_cases_7d": int(prev7) if prev7 is not None else None,
                "pct_cases_7d": _pct_delta(new7, prev7),
                "new_cases_14d": int(new14) if new14 is not None else None,
                "new_deaths_7d": int(new_d7) if new_d7 is not None else None,
                "suspected_cases": int(round(susp_cases[1])) if susp_cases else None,
                "suspected_deaths": int(round(susp_deaths[1])) if susp_deaths else None,
                "suspected_date": susp_cases[0] if susp_cases else None,
                "source": src_name,
            }

        # Health-zone breakdown (location_level == "3")
        lvl3 = df_ocha.filter(
            (pl.col("location_level") == "3")
            & (pl.col("classification") == "confirmed")
            & pl.col("measure").is_in(["cases", "deaths"])
        )
        zones_payload: Dict[str, Any] = {"latest_date": None, "total_zones": 0, "active_zones_14d": 0, "rows": []}
        if not lvl3.is_empty():
            z_max_dt = str(lvl3["date"].max())[:10]
            z_14_dt = (date.fromisoformat(z_max_dt) - timedelta(days=14)).isoformat()
            latest_l3 = (
                lvl3.sort("date")
                .group_by(["location_code", "location_name", "measure"])
                .agg([pl.col("date").last().alias("date"), pl.col("value").last().alias("val")])
            )
            prior_l3 = (
                lvl3.filter((pl.col("measure") == "cases") & (pl.col("date") <= z_14_dt))
                .sort("date")
                .group_by(["location_code", "location_name"])
                .agg(pl.col("value").last().alias("prior_cases"))
            )
            zone_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
            for code, zname, meas, zdt, zval in latest_l3.iter_rows():
                key = (str(code), str(zname))
                ent = zone_map.setdefault(
                    key,
                    {"location_code": str(code), "name": str(zname), "latest_date": str(zdt)[:10], "cases": 0, "deaths": 0},
                )
                ent["latest_date"] = max(ent["latest_date"], str(zdt)[:10])
                if meas == "cases":
                    ent["cases"] = int(round(float(zval or 0)))
                elif meas == "deaths":
                    ent["deaths"] = int(round(float(zval or 0)))
            prior_map = {(str(c), str(n)): float(pv) for c, n, pv in prior_l3.iter_rows() if _finite(pv)}
            all_zones: List[Dict[str, Any]] = []
            for key, ent in zone_map.items():
                c_n = ent["cases"]
                d_n = ent["deaths"]
                pv = prior_map.get(key)
                c14 = max(0, int(round(c_n - pv))) if pv is not None else c_n
                all_zones.append({
                    **ent,
                    "cfr_pct": round((d_n / c_n) * 100.0, 1) if c_n > 0 else None,
                    "cases_14d": c14,
                })
            all_zones.sort(key=lambda r: (-r["cases"], -r["deaths"], r["name"]))
            zones_payload = {
                "latest_date": z_max_dt,
                "total_zones": sum(1 for r in all_zones if r["cases"] > 0),
                "active_zones_14d": sum(1 for r in all_zones if (r.get("cases_14d") or 0) > 0),
                "rows": all_zones[:20],
            }

        return national, epi_curve, zones_payload

    @staticmethod
    def _drc_delays_summary(df_del: Optional[pl.DataFrame]) -> Optional[Dict[str, Any]]:
        if df_del is None or df_del.is_empty():
            return None
        nat = df_del.filter(pl.col("location_name") == "DRC").sort("date", descending=True).head(8)
        nat_rows = [
            {
                "date": str(r["date"])[:10],
                "as_of": str(r["as_of"] or "")[:10],
                "median_days": float(r["median_days"]),
                "p75_days": float(r["p75_days"]),
                "p90_days": float(r["p90_days"]),
                "n_cases": int(r["n_cases"]),
            }
            for r in nat.iter_rows(named=True)
        ]
        max_n = max((r["n_cases"] for r in nat_rows), default=0)
        threshold = max(50, int(0.45 * max_n))
        for r in nat_rows:
            r["is_partial"] = bool(max_n > 0 and r["n_cases"] < threshold)
        mature_week = next((r for r in nat_rows if not r["is_partial"]), nat_rows[0] if nat_rows else None)

        prov_rows: List[Dict[str, Any]] = []
        sub_prov = df_del.filter(pl.col("location_name") != "DRC")
        if not sub_prov.is_empty():
            target_dt = mature_week["date"] if mature_week else None
            at_dt = sub_prov.filter(pl.col("date") == target_dt) if target_dt else pl.DataFrame()
            if at_dt.is_empty():
                at_dt = (
                    sub_prov.filter(pl.col("n_cases") >= 5)
                    .sort("date")
                    .group_by("location_name")
                    .last()
                )
            for r in at_dt.iter_rows(named=True):
                prov_rows.append({
                    "location_name": str(r["location_name"]),
                    "date": str(r["date"])[:10],
                    "median_days": float(r["median_days"]),
                    "p75_days": float(r["p75_days"]),
                    "p90_days": float(r["p90_days"]),
                    "n_cases": int(r["n_cases"]),
                })
            prov_rows.sort(key=lambda x: (-x["p90_days"], -x["median_days"], x["location_name"]))

        return {
            "as_of": nat_rows[0]["as_of"] if nat_rows else None,
            "mature_week": mature_week,
            "national_weeks": nat_rows,
            "by_province": prov_rows,
        }

    def _drc_hub_provinces(
        self,
        catalog: Dict[str, Any],
        ctxs: Dict[str, Any],
    ) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        places = catalog.get("places") or {}
        drc_ctx = None
        drc_hub_id = None
        cd_entry = places.get("CD")
        if cd_entry:
            for h in cd_entry.get("hubs") or []:
                hid = h.get("hub_id")
                if hid in ctxs:
                    drc_ctx = ctxs[hid]
                    drc_hub_id = hid
                    break
        if drc_ctx is None:
            for h in catalog.get("hubs") or []:
                hid = h.get("id")
                if h.get("geo_kind") == "cd-provinces" and hid in ctxs:
                    drc_ctx = ctxs[hid]
                    drc_hub_id = hid
                    break
        if drc_ctx is None:
            return [], None

        loc_name_map: Dict[str, Tuple[str, str]] = {}
        for k, ent in places.items():
            if not isinstance(ent, dict) or not (k == "CD" or str(k).startswith("CD-")):
                continue
            for h in ent.get("hubs") or []:
                if h.get("hub_id") == drc_hub_id:
                    loc_name_map[str(h.get("location_id"))] = (k, str(ent.get("name") or k))

        provinces: List[Dict[str, Any]] = []
        rt_summary: Optional[Dict[str, Any]] = None
        targets = drc_ctx.config.get_targets() or []
        case_tid = next((t for t in targets if "case" in t.lower() and "inc" in t.lower()), None)
        rt_tid = next((t for t in targets if "r_t" in t.lower()), None)

        if case_tid:
            try:
                wt = drc_ctx.loader._weekly_truth(case_tid)
                if wt is not None and wt.height > 0:
                    for (loc_id,), grp in wt.filter(pl.col("location") != "CD").sort("target_end_date").group_by(["location"], maintain_order=True):
                        lid = str(loc_id)
                        if lid.count("-") > 1:
                            continue
                        pairs = [
                            (str(d)[:10], float(v))
                            for d, v in grp.select(["target_end_date", "value"]).iter_rows()
                            if d and _finite(v)
                        ]
                        if not pairs:
                            continue
                        dts = [p[0] for p in pairs]
                        vals = [p[1] for p in pairs]
                        lat_v = vals[-1]
                        prev_v = vals[-2] if len(vals) >= 2 else None
                        tot_4wk = sum(vals[-4:])
                        tot_all = sum(vals)
                        pkey, pname = loc_name_map.get(lid, (lid, lid))
                        provinces.append({
                            "location_id": lid,
                            "place_key": pkey,
                            "name": pname,
                            "latest_date": dts[-1],
                            "latest_cases": int(round(lat_v)),
                            "pct_1wk": _pct_delta(lat_v, prev_v),
                            "cases_4wk": int(round(tot_4wk)),
                            "cum_hub_cases": int(round(tot_all)),
                        })
                    provinces.sort(key=lambda r: (-r["cases_4wk"], -r["latest_cases"], r["name"]))
            except Exception as exc:
                logger.debug("DRC province hub aggregation failed: %s", exc)

        if rt_tid:
            try:
                rt_wt = drc_ctx.loader._weekly_truth(rt_tid)
                if rt_wt is not None and rt_wt.height > 0:
                    cd_rt = rt_wt.filter(pl.col("location") == "CD").sort("target_end_date")
                    if not cd_rt.is_empty():
                        row = cd_rt.tail(1).to_dicts()[0]
                        if _finite(row.get("value")):
                            rt_summary = {
                                "date": str(row.get("target_end_date"))[:10],
                                "value": round(float(row["value"]), 2),
                                "source": "BDBV Hub truth",
                            }
            except Exception:
                pass

        return provinces, rt_summary

    def _build_drc_ebola_payload(
        self,
        juris: Dict[str, Any],
        catalog: Dict[str, Any],
        ctxs: Dict[str, Any],
        feed_status: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        if juris.get("jurisdiction_scope") != "cd":
            return None

        feeds_map = feed_status.get("feeds") or {}
        drc_feed_ids = ("drc_ebola_ocha", "who_don_drc", "bdbv_delays")
        feeds_cached = any((feeds_map.get(fid) or {}).get("cached") for fid in drc_feed_ids)

        df_ocha = self.feed_store.read_feed("drc_ebola_ocha")
        national, epi_curve, health_zones = self._drc_national_and_zones(df_ocha)

        df_don = self.feed_store.read_feed("who_don_drc")
        who_timeline: List[Dict[str, Any]] = []
        if df_don is not None and df_don.height > 0:
            for r in df_don.sort("date", descending=True).iter_rows(named=True):
                who_timeline.append({
                    "don_id": str(r.get("don_id") or ""),
                    "url_name": str(r.get("url_name") or ""),
                    "title": str(r.get("title") or ""),
                    "date": str(r.get("date") or "")[:10],
                    "url": str(r.get("url") or ""),
                    "overview": str(r.get("overview") or ""),
                    "summary": str(r.get("summary") or ""),
                    "epidemiology": str(r.get("epidemiology") or ""),
                    "assessment": str(r.get("assessment") or ""),
                    "response": str(r.get("response") or ""),
                    "advice": str(r.get("advice") or ""),
                })
        latest_don = who_timeline[0] if who_timeline else None

        delays = self._drc_delays_summary(self.feed_store.read_feed("bdbv_delays"))
        provinces, rt_summary = self._drc_hub_provinces(catalog, ctxs)

        links = [
            {
                "label": f"WHO {latest_don['don_id']}" if latest_don and latest_don.get("don_id") else "WHO Disease Outbreak News",
                "url": latest_don["url"] if latest_don and latest_don.get("url") else "https://www.who.int/emergencies/disease-outbreak-news",
            },
            {
                "label": "OCHA HDX / INRB-UMIE SitRep Data",
                "url": "https://data.humdata.org/dataset/republique-democratique-du-congo-cas-et-deces-d-ebola",
            },
            {
                "label": "BDBV Modeling Hub",
                "url": "https://github.com/InsightNet-US/BDBV-Modeling-Hub",
            },
            {
                "label": "Africa CDC Outbreak Briefs",
                "url": "https://africacdc.org/disease-outbreak/",
            },
        ]

        return {
            "feeds_cached": feeds_cached,
            "national": national,
            "epi_curve": epi_curve,
            "health_zones": health_zones,
            "latest_don": latest_don,
            "who_timeline": who_timeline,
            "reporting_delays": delays,
            "provinces": provinces,
            "rt_summary": rt_summary,
            "external_links": links,
        }

    @staticmethod
    def _compose_summary(
        place_info: Dict[str, Any],
        juris: Dict[str, Any],
        signals: List[Dict[str, Any]],
        ext: Dict[str, Any],
        drc_ebola: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Generate one concise, plain-English factual summary without boilerplate."""
        name = place_info["name"]
        sentences: List[str] = []

        lead = next((s for s in signals if _finite(s.get("latest_obs"))), signals[0] if signals else None)
        if lead and _finite(lead.get("latest_obs")):
            u = lead.get("unit") or ""
            obs_str = _fmt_num(lead.get("latest_obs"), u, lead.get("per_100k", False))
            unit_phrase = "of ED visits" if (u == "%" and "ed" in lead["label"].lower()) else (f" {u}".strip() if u and "%" not in u else "")
            if unit_phrase == "of ED visits":
                obs_phrase = f"{obs_str} of ED visits"
            elif unit_phrase:
                obs_phrase = f"{obs_str} {unit_phrase}"
            else:
                obs_phrase = obs_str
            date_clause = f" as of {_fmt_date_short(lead['obs_date'])}" if lead.get("obs_date") else ""
            delta = lead.get("pct_change_1wk")
            if delta is not None:
                if abs(delta) < 0.05:
                    delta_str = " (unchanged from the prior week)"
                else:
                    delta_str = f" ({delta:+.1f}% vs. prior week)"
            else:
                delta_str = ""

            fc_tail = ""
            if _finite(lead.get("forecast_end_median")) and lead.get("forecast_end_date"):
                fc_str = _fmt_num(lead["forecast_end_median"], u, lead.get("per_100k", False))
                fc_u = f" {unit_phrase}" if unit_phrase and unit_phrase != "of ED visits" else ""
                m_name = lead.get("model_display") or lead.get("model_id") or "The hub ensemble"
                fc_tail = f"; {m_name} projects {fc_str}{fc_u} by {_fmt_date_short(lead['forecast_end_date'])}."
            else:
                fc_tail = "."

            sentences.append(f"{lead['label']} in {name} stood at {obs_phrase}{date_clause}{delta_str}{fc_tail}")

            other = next(
                (s for s in signals if s is not lead and _finite(s.get("latest_obs")) and s.get("scale") != "proportion"),
                None,
            )
            rt_bits = [
                f"{item['label']} Rt {item['latest']['median']:.2f}"
                for item in (ext.get("cfa_rt") or [])[:3]
                if _finite((item.get("latest") or {}).get("median"))
            ]
            if other and rt_bits:
                ov = _fmt_num(other["latest_obs"], other.get("unit") or "", other.get("per_100k", False))
                ou = f" {other['unit']}" if other.get("unit") and "%" not in other["unit"] else ""
                sentences.append(f"{other['label']}: {ov}{ou}; CFA estimates {', '.join(rt_bits)}.")
            elif rt_bits:
                sentences.append(f"CDC CFA estimates {', '.join(rt_bits)}.")

        if drc_ebola:
            nat = drc_ebola.get("national")
            zones = drc_ebola.get("health_zones") or {}
            if nat and nat.get("cum_cases"):
                bits = [
                    f"{nat['cum_cases']:,} cumulative confirmed cases and {nat['cum_deaths']:,} confirmed deaths",
                ]
                if nat.get("cfr_pct") is not None:
                    bits[0] += f" ({nat['cfr_pct']:.1f}% case fatality rate)"
                meta_parts = [f"through {_fmt_date_short(nat['date'])}"]
                if zones.get("total_zones"):
                    meta_parts.append(f"across {zones['total_zones']} affected health zones")
                if nat.get("new_cases_7d") is not None:
                    meta_parts.append(f"with {nat['new_cases_7d']:,} confirmed cases added over the latest 7 days")
                sentences.append(
                    f"INRB-UMIE situation reports via OCHA record {bits[0]} {', '.join(meta_parts)}."
                )
            don = drc_ebola.get("latest_don")
            if don and don.get("don_id"):
                sentences.append(
                    f"WHO Disease Outbreak News ({don['don_id']}, {_fmt_date_short(don.get('date'))}) documents {don.get('title', '').rstrip('.')}."
                )
            mw = (drc_ebola.get("reporting_delays") or {}).get("mature_week")
            if mw and _finite(mw.get("median_days")):
                sentences.append(
                    f"Symptom-onset-to-report lag runs a median of {mw['median_days']:.0f} days "
                    f"(90th percentile {mw['p90_days']:.0f} days as of {_fmt_date_short(mw.get('date'))}), "
                    f"so recent weekly counts reflect incomplete reporting."
                )

        return {
            "headline": name,
            "paragraphs": sentences,
            "scope_note": (
                f"Wastewater, ED visits, and Rt reflect {juris['us_feed_loc_name']} or {juris['hhs_region_short']} surveillance."
                if place_info.get("level") not in ("state", "country", "nation") and juris["jurisdiction_scope"] == "us"
                else None
            ),
        }

    @staticmethod
    def _compose_kpis(
        place_info: Dict[str, Any],
        signals: List[Dict[str, Any]],
        ext: Dict[str, Any],
        drc_ebola: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        kpis: List[Dict[str, Any]] = []
        lead = next((s for s in signals if _finite(s.get("latest_obs"))), signals[0] if signals else None)
        if lead and _finite(lead.get("latest_obs")):
            u = lead.get("unit") or ""
            p100 = lead.get("per_100k", False)
            d1 = lead.get("pct_change_1wk")
            obs_dt = _fmt_date_short(lead.get("obs_date"))
            sub = " · ".join(x for x in [f"{d1:+.1f}% vs prior wk" if d1 is not None else None, obs_dt] if x)
            kpis.append({
                "label": lead["label"],
                "value": _fmt_num(lead.get("latest_obs"), u, p100),
                "unit": u if "%" not in u else "",
                "sub": sub,
                "signal_id": lead.get("signal_id"),
            })
            if _finite(lead.get("forecast_end_median")) and lead.get("forecast_end_date"):
                fd = lead.get("forecast_change_pct")
                fc_dt = _fmt_date_short(lead["forecast_end_date"])
                m_disp = lead.get("model_display") or "Ensemble"
                kpis.append({
                    "label": f"{m_disp} · {fc_dt}",
                    "value": _fmt_num(lead["forecast_end_median"], u, p100),
                    "unit": u if "%" not in u else "",
                    "sub": f"{fd:+.1f}% vs {obs_dt or 'latest'}" if fd is not None else m_disp,
                    "signal_id": lead.get("signal_id"),
                })

        if drc_ebola:
            nat = drc_ebola.get("national")
            zones = drc_ebola.get("health_zones") or {}
            mw = (drc_ebola.get("reporting_delays") or {}).get("mature_week")
            if nat and nat.get("cum_cases"):
                cfr_txt = f"{nat['cfr_pct']:.1f}% CFR" if nat.get("cfr_pct") is not None else None
                kpis.append({
                    "label": "Confirmed cases (OCHA)",
                    "value": f"{nat['cum_cases']:,}",
                    "unit": "",
                    "sub": " · ".join(x for x in [f"{nat['cum_deaths']:,} deaths", cfr_txt, _fmt_date_short(nat.get("date"))] if x),
                })
                if nat.get("new_cases_7d") is not None:
                    p7d = nat.get("pct_cases_7d")
                    kpis.append({
                        "label": "7d confirmed cases",
                        "value": f"{nat['new_cases_7d']:,}",
                        "unit": "",
                        "sub": " · ".join(x for x in [
                            f"{p7d:+.1f}% vs prior 7d" if p7d is not None else None,
                            f"{zones['active_zones_14d']} active zones" if zones.get("active_zones_14d") else None,
                        ] if x),
                    })
            if len(kpis) < 4 and mw and _finite(mw.get("median_days")):
                kpis.append({
                    "label": "Onset-to-report lag",
                    "value": f"{mw['median_days']:.0f}d",
                    "unit": "median",
                    "sub": f"P90 {mw['p90_days']:.0f}d · {_fmt_date_short(mw.get('date'))}",
                })

        raw_p = str(lead.get("pathogen") or "").lower() if lead else "flu"
        pref_p = "flu" if "flu" in raw_p else ("covid-19" if "covid" in raw_p else raw_p)

        cfa = ext.get("cfa_rt") or []
        if cfa:
            match_rt = next((r for r in cfa if r["pathogen"] == pref_p and _finite((r.get("latest") or {}).get("median"))), cfa[0])
            lat = match_rt.get("latest") or {}
            if _finite(lat.get("median")):
                pg = f"{int(round(lat['p_growing'] * 100))}% grow prob." if _finite(lat.get("p_growing")) else ""
                kpis.append({
                    "label": f"{match_rt['label']} Rt",
                    "value": f"{lat['median']:.2f}",
                    "unit": "",
                    "sub": " · ".join(x for x in [lat.get("category"), pg] if x),
                })

        sub_info = ext.get("flu_subtypes")
        if sub_info and sub_info.get("percent_positive") is not None:
            dt_s = _fmt_date_short(sub_info.get("latest_date"))
            kpis.append({
                "label": "Flu test positivity",
                "value": f"{sub_info['percent_positive']:.1f}%",
                "unit": "",
                "sub": " · ".join(x for x in [sub_info.get("geo_scope"), dt_s] if x),
            })

        nwss_list = ext.get("wastewater") or []
        if nwss_list and len(kpis) < 4:
            match = next((w for w in nwss_list if w["pathogen"] == pref_p), nwss_list[0])
            w_d = match.get("pct_1wk")
            kpis.append({
                "label": f"{match['label']} wastewater",
                "value": str(Decimal(str(match["latest_wval"])).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)),
                "unit": "WVAL",
                "sub": f"{match['sites']} sites · {w_d:+.1f}% wk/wk" if w_d is not None else f"{match['sites']} sites",
            })

        clades = ext.get("clades") or []
        if clades and len(kpis) < 4:
            m_cl = next((c for c in clades if c["pathogen"] == pref_p and c.get("latest_shares")), clades[0])
            if m_cl.get("latest_shares"):
                top_cl = m_cl["latest_shares"][0]
                kpis.append({
                    "label": f"Top {m_cl['subtype']} clade",
                    "value": top_cl["clade"],
                    "unit": f"{top_cl['pct']:.0f}%",
                    "sub": f"{m_cl['region']} · {_fmt_date_short(m_cl['latest_date'])}",
                })

        ecdc_list = ext.get("ecdc_surveillance") or []
        if ecdc_list and len(kpis) < 4:
            sent = [e for e in ecdc_list if e.get("indicator") == "sentinel_positivity"]
            ordered_sent = sorted(sent, key=lambda e: (0 if e.get("pathogen") == pref_p else 1))
            added_ecdc = 0
            for e in ordered_sent:
                if len(kpis) >= 4 or added_ecdc >= 2:
                    break
                if e.get("pathogen") == "flu" and any(
                    "positivity" in (k.get("label") or "").lower() and "flu" in (k.get("label") or "").lower()
                    for k in kpis
                ):
                    continue
                d1 = e.get("pct_1wk")
                dt_s = _fmt_date_short(e.get("latest_date"))
                short_lbl = {
                    "flu": "Flu sentinel positivity",
                    "covid-19": "SARS-CoV-2 positivity",
                    "rsv": "RSV sentinel positivity",
                }.get(e.get("pathogen"), e.get("label", "Positivity"))
                kpis.append({
                    "label": short_lbl,
                    "value": f"{e['latest_value']:.1f}%",
                    "unit": "",
                    "sub": " · ".join(x for x in [e.get("geo_scope"), f"{d1:+.1f}% wk/wk" if d1 is not None else dt_s] if x),
                })
                added_ecdc += 1

        return kpis[:4]

    def build_briefing(self, place_key: Optional[str] = None) -> Dict[str, Any]:
        """Construct complete factual Place-First Briefing payload for `place_key`."""
        catalog = self.mgr.catalog.build_catalog()
        globe = self.mgr.catalog.build_globe()
        feed_status = self.feed_store.get_status()
        places = catalog.get("places") or {}

        resolved_key, missing_req = _match_place_key(place_key, places)
        feed_stamp_sig = "|".join(
            f"{k}:{v.get('fetched_at') or ''}:{v.get('rows') or 0}"
            for k, v in sorted((feed_status.get("feeds") or {}).items())
        )
        cache_stamp = hashlib.sha1(
            f"{catalog.get('stamp','')}|{globe.get('stamp','')}|{feed_stamp_sig}".encode("utf-8")
        ).hexdigest()[:16]

        if resolved_key:
            with self._lock:
                cached = self._cache.get(resolved_key)
                if cached is not None and cached[0] == cache_stamp:
                    payload = dict(cached[1])
                    payload["requested_place_missing"] = missing_req
                    payload["feed_status"] = feed_status
                    return payload

        if not resolved_key or resolved_key not in places:
            return {
                "empty": True,
                "requested_place": place_key,
                "requested_place_missing": bool(place_key),
                "place": None,
                "place_chooser": [],
                "signals": [],
                "kpis": [],
                "peers": {"title": "Regional Comparison", "unit": "", "focal_key": None, "rows": [], "total_count": 0},
                "virology": {"feeds_cached": feed_status["any_cached"], "clades": [], "vaccine_reference": WHO_NH_VACCINE_REFERENCE},
                "calibration": [],
                "sources": {"hubs": [], "feeds": list((feed_status.get("feeds") or {}).values())},
                "feed_status": feed_status,
                "meta": {
                    "reporting_week": None,
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "cache_stamp": cache_stamp,
                },
            }

        place_info = places[resolved_key]
        globe_reg = (globe.get("regions") or {}).get(resolved_key) or {}
        juris = _resolve_jurisdiction(place_info)
        ctxs = self._get_provider_contexts()
        cat_streams = globe_reg.get("categorical_streams") or []
        stream_by_sig = {s["signal_id"]: s for s in (globe_reg.get("streams") or [])}

        raw_signals: List[Dict[str, Any]] = []
        contrib_hubs: List[Dict[str, Any]] = []
        hub_geo_kind = {
            h.get("id"): h.get("geo_kind")
            for h in (catalog.get("hubs") or [])
            if h.get("id")
        }
        for h_ent in place_info.get("hubs") or []:
            hid = h_ent["hub_id"]
            ctx = ctxs.get(hid)
            if ctx is None:
                continue
            lid = str(h_ent["location_id"])
            hub_latest_ref = None
            hub_latest_obs = None
            for t_ent in h_ent.get("targets") or []:
                tid = t_ent.get("target_id") or t_ent.get("id")
                if not tid:
                    continue
                sig_id = f"{hid}::{tid}"
                s_entry = self._build_signal_entry(
                    ctx=ctx,
                    hub_id=hid,
                    hub_label=h_ent["hub_label"],
                    hub_short=h_ent["hub_short"],
                    location_id=lid,
                    population=place_info.get("population"),
                    stream_summary=stream_by_sig.get(sig_id),
                    target_id=tid,
                    cat_streams=cat_streams,
                    pathogen=t_ent.get("pathogen") or h_ent["pathogen"],
                    pathogen_label=t_ent.get("pathogen_label") or h_ent["pathogen_label"],
                    concept_id=t_ent.get("concept_id"),
                    geo_kind=hub_geo_kind.get(hid),
                    ctxs=ctxs,
                )
                if s_entry is None:
                    continue
                # Drop empty signals lacking both recent observations and a forecast fan
                if s_entry.get("latest_obs") is None and s_entry.get("fan") is None:
                    continue
                raw_signals.append(s_entry)
                if s_entry.get("ref_date"):
                    hub_latest_ref = max(hub_latest_ref or "", s_entry["ref_date"])
                if s_entry.get("obs_date"):
                    hub_latest_obs = max(hub_latest_obs or "", s_entry["obs_date"])
            contrib_hubs.append({
                "hub_id": hid,
                "label": h_ent["hub_label"],
                "short": h_ent["hub_short"],
                "location_id": lid,
                "pathogen": h_ent["pathogen_label"],
                "latest_ref_date": hub_latest_ref,
                "latest_obs_date": hub_latest_obs,
            })

        # Deduplicate signals sharing a canonical concept at state/national level (e.g. FluSight + MetroCast)
        place_level = str(place_info.get("level") or "")
        deduped: Dict[Tuple[str, str], Dict[str, Any]] = {}
        def _cand_quality(s: Dict[str, Any]) -> Tuple[Any, ...]:
            is_substate_hub = s.get("geo_kind") == "us-metrocast"
            prefer_broad_hub = 0 if (is_substate_hub and place_level in ("state", "country", "nation")) else 1
            return (
                1 if s.get("fan") is not None else 0,
                prefer_broad_hub,
                1 if s.get("latest_obs") is not None else 0,
                s.get("obs_date") or "",
                len(s.get("observed") or []),
            )

        for s in raw_signals:
            dkey = (
                str(s.get("pathogen") or "").lower(),
                str(s.get("concept_id") or s.get("label") or s.get("signal_id")).lower(),
            )
            prev = deduped.get(dkey)
            if prev is None or _cand_quality(s) > _cand_quality(prev):
                deduped[dkey] = s

        signals = list(deduped.values())

        # Filter out archived (>1yr stale) fan-less signals when the place has fresher active signals
        if len(signals) > 1:
            obs_dates = [s.get("obs_date") for s in signals if s.get("obs_date")]
            if obs_dates:
                try:
                    newest_obs_d = date.fromisoformat(str(max(obs_dates))[:10])
                    fresh = []
                    for s in signals:
                        if s.get("fan") is None and s.get("obs_date"):
                            try:
                                age_days = (newest_obs_d - date.fromisoformat(str(s["obs_date"])[:10])).days
                                if age_days > 365:
                                    continue
                            except ValueError:
                                pass
                        fresh.append(s)
                    if fresh:
                        signals = fresh
                except ValueError:
                    pass

        has_any_fan = any(s.get("fan") is not None for s in signals)

        def _pathogen_rank(s: Dict[str, Any]) -> int:
            pl_low = f"{s.get('pathogen','')} {s.get('label','')}".lower()
            if "flu" in pl_low or "influenza" in pl_low:
                return 0
            if "covid" in pl_low:
                return 1
            if "rsv" in pl_low:
                return 2
            return 3

        def _signal_rank(s: Dict[str, Any]) -> Tuple[Any, ...]:
            tid_low = str(s.get("target_id") or "").lower()
            is_flagship = s.get("scale") != "proportion" and any(k in tid_low for k in ("hosp", "admission", "ili", "ari"))
            return (
                1 if (has_any_fan and s.get("fan") is None) else 0,
                s.get("latest_obs") is None,
                0 if is_flagship else (1 if s.get("scale") != "proportion" else 2),
                _pathogen_rank(s),
                s["label"],
            )

        signals.sort(key=_signal_rank)
        calibrations: List[Dict[str, Any]] = []

        ext = self._build_external_feeds_payload(juris)
        drc_ebola = self._build_drc_ebola_payload(juris, catalog, ctxs, feed_status)
        peers = self._build_peers_section(
            place_info,
            juris,
            catalog,
            globe,
            ctxs,
            signals[0] if signals else None,
        )
        summary = self._compose_summary(place_info, juris, signals, ext, drc_ebola=drc_ebola)
        kpis = self._compose_kpis(place_info, signals, ext, drc_ebola=drc_ebola)

        # Determine reporting week across signals + external feeds
        all_dates = [
            d for d in (
                [s.get("obs_date") for s in signals]
                + [s.get("ref_date") for s in signals]
                + [f.get("latest_week") for f in (feed_status.get("feeds") or {}).values()]
            )
            if d
        ]
        reporting_week = max(all_dates) if all_dates else None

        parent_key = place_info.get("parent_key")
        parent_ent = places.get(parent_key) if parent_key else None

        chooser = sorted(
            [
                {
                    "key": k,
                    "name": v["name"],
                    "abbr": v["abbr"],
                    "level": v["level"],
                    "geo_kind": v["geo_kind"],
                    "state_fips": v.get("state_fips"),
                    "parent_key": v.get("parent_key"),
                    "hub_count": len(v.get("hubs") or []),
                }
                for k, v in places.items()
            ],
            key=lambda x: (
                0 if x["key"] == "US" else (1 if x["level"] in ("country", "nation", "state") else 2),
                x["name"],
            ),
        )

        # Determine relevant seasons in WHO vaccine reference (normalize YYYY-YYYY -> YYYY-YY)
        def _norm_vacc_season(raw_s: Optional[str]) -> Optional[str]:
            if not raw_s:
                return None
            parts = str(raw_s).strip().split("-")
            if len(parts) == 2 and len(parts[0]) == 4 and len(parts[1]) == 4:
                return f"{parts[0]}-{parts[1][2:]}"
            return str(raw_s).strip()

        vacc_keys = {entry.get("season") for entry in WHO_NH_VACCINE_REFERENCE if entry.get("season")}
        current_vacc_season = max(vacc_keys) if vacc_keys else "2026-27"
        if signals:
            cand_vs = _norm_vacc_season(signals[0].get("season"))
            if cand_vs and cand_vs in vacc_keys:
                current_vacc_season = cand_vs

        payload: Dict[str, Any] = {
            "empty": False,
            "requested_place": place_key,
            "requested_place_missing": missing_req,
            "place": {
                "key": resolved_key,
                "name": place_info["name"],
                "abbr": place_info["abbr"],
                "level": place_info["level"],
                "geo_kind": place_info["geo_kind"],
                "state_fips": place_info.get("state_fips"),
                "population": place_info.get("population"),
                "parent": (
                    {"key": parent_ent["key"], "name": parent_ent["name"], "abbr": parent_ent["abbr"]}
                    if parent_ent
                    else None
                ),
                **juris,
            },
            "place_chooser": chooser,
            "meta": {
                "reporting_week": reporting_week,
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "cache_stamp": cache_stamp,
            },
            "summary": summary,
            "kpis": kpis,
            "signals": signals,
            "peers": peers,
            "drc_ebola": drc_ebola,
            "virology": {
                "feeds_cached": feed_status["any_cached"],
                "refreshing": feed_status["refreshing"],
                **ext,
                "vaccine_season": current_vacc_season if juris["jurisdiction_scope"] != "cd" else None,
                "vaccine_reference": WHO_NH_VACCINE_REFERENCE if juris["jurisdiction_scope"] != "cd" else [],
            },
            "calibration": calibrations,
            "sources": {
                "hubs": contrib_hubs,
                "feeds": list((feed_status.get("feeds") or {}).values()),
            },
            "feed_status": feed_status,
        }

        with self._lock:
            self._cache[resolved_key] = (cache_stamp, payload)
        return payload
