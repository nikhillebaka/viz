"""
The indicator store: immutable, versioned snapshots of every observation, document and derived table.

Layout under <data_dir>/indicators/:

    CURRENT                      the live version ("v000012"), replaced atomically
    snapshots/v000012/
        manifest.json            version, build time, per-source fingerprint/rows/health
        registry.json            pathogens, indicators, sources (static and hub-derived)
        places.parquet           the places table, hub places included
        obs/<source>.parquet     observations (schema.OBS_SCHEMA)
        stats/<source>.parquet   per-series statistics (stats.STATS_SCHEMA)
        docs/<source>.parquet    documents (schema.DOC_SCHEMA)
        links/<source>.parquet   series identity -> forecast hub targets
        held/<source>.parquet    place codes that did not resolve, with row counts
        series.parquet           every source's stats, concatenated: the coverage index
        records.parquet          search records (search.RECORD_SCHEMA)
    changes/v000012.parquet      series added, changed or removed in that version (append-only)

A build asks each adapter for its sources' fingerprints, rebuilds only sources whose inputs changed,
and hard-links the rest from the previous snapshot. Readers resolve CURRENT once and keep using that
snapshot until a newer one exists, so they never see a half-written build. Old snapshots beyond
KEEP_SNAPSHOTS are deleted.

Bad input never replaces good data: a batch that names unknown indicators or pathogens, or shrinks
sharply with no explanation, is rejected and the source keeps its previous rows, with the reason in
the manifest. Rows are flagged rather than dropped when a value is suspect; rows that cannot be
placed are held and counted.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import polars as pl

from viz.core.indicators import schema as S
from viz.core.indicators.places import Place, PlaceIndex, places_from_frame, reference_index
from viz.core.indicators.registry import (
    INDICATOR_BY_ID,
    PATHOGEN_BY_ID,
    SOURCE_BY_ID,
    Source,
    registry_snapshot,
)
from viz.core.indicators.search import EntityIndex, build_records
from viz.core.indicators.stats import STATS_SCHEMA, series_stats

logger = logging.getLogger(__name__)

KEEP_SNAPSHOTS = 3
SHRINK_GUARD_MIN_ROWS = 200
SHRINK_GUARD_RATIO = 0.5
TRANSIENT_RETRY_S = 3600.0
_SAFE = re.compile(r"[^A-Za-z0-9_.\-]+")


@dataclass
class Batch:
    """One source's output from an adapter."""

    source: Source
    obs: Optional[pl.DataFrame] = None  # schema.RAW_SCHEMA
    docs: Optional[pl.DataFrame] = None  # schema.DOC_SCHEMA minus updated_v/text_hash
    places: List[Place] = field(default_factory=list)  # places this source introduces
    links: Optional[pl.DataFrame] = None  # schema.LINK_SCHEMA
    notes: List[str] = field(default_factory=list)
    # False where a smaller batch is expected (a hub dropped a target): skip the shrink guard
    shrink_guard: bool = True


@dataclass
class Plan:
    """A source an adapter can produce: its inputs' fingerprint, and how to build it."""

    source_id: str
    fingerprint: str
    build: Callable[[], Batch]
    adapter: str = ""


class BatchRejected(ValueError):
    pass


def _file_name(source_id: str) -> str:
    return _SAFE.sub("_", source_id) + ".parquet"


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_parquet(df: pl.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.stem}.", suffix=".parquet.tmp")
    os.close(fd)
    try:
        df.write_parquet(tmp, compression="zstd", statistics=True)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _frame_hash(df: pl.DataFrame) -> str:
    if df.height == 0:
        return "empty"
    h = df.hash_rows(seed=0)
    return hashlib.sha256(h.sort().to_numpy().tobytes() + str(df.schema).encode()).hexdigest()[:24]


# ---------------------------------------------------------------------------------------------- build


def standardize(batch: Batch, places: PlaceIndex, version: int, previous: Optional[pl.DataFrame]) -> Tuple[pl.DataFrame, pl.DataFrame, Dict[str, Any]]:
    """
    RAW_SCHEMA rows to OBS_SCHEMA rows: resolve places, check the batch, flag suspect values, dedupe,
    and carry each unchanged row's updated_v from `previous`. Returns (obs, held, health).
    Raises BatchRejected when the batch must not replace the source's previous data.
    """
    sid = batch.source.id
    raw = batch.obs if batch.obs is not None else S.empty(S.RAW_SCHEMA)
    missing = [c for c in S.RAW_SCHEMA if c not in raw.columns]
    if missing:
        raise BatchRejected(f"missing columns {missing}")
    raw = raw.select([pl.col(c).cast(t) for c, t in S.RAW_SCHEMA.items()])
    health: Dict[str, Any] = {"rows_in": raw.height}

    bad_ind = sorted(set(raw["indicator_id"].drop_nulls().unique().to_list()) - set(INDICATOR_BY_ID))
    bad_path = sorted(set(raw["pathogen_id"].drop_nulls().unique().to_list()) - set(PATHOGEN_BY_ID))
    if bad_ind or bad_path:
        raise BatchRejected(f"unknown indicators {bad_ind} / pathogens {bad_path}")
    # A source value the adapter could not map (a new pathogen name) is null: count those rows, keep the rest.
    unmapped = raw.filter(pl.col("indicator_id").is_null() | pl.col("pathogen_id").is_null())
    raw = raw.filter(pl.col("indicator_id").is_not_null() & pl.col("pathogen_id").is_not_null())
    health["unmapped_rows"] = int(unmapped.height)

    # Places: resolve each distinct (scheme, code, within) once.
    combos = raw.select("place_scheme", "place_code", "place_within").unique()
    keys = []
    for scheme, code, within in combos.iter_rows():
        try:
            keys.append(places.resolve(scheme or "key", code, within=within) if code is not None else None)
        except ValueError:
            keys.append(None)
    combos = combos.with_columns(pl.Series("place_key", keys, dtype=pl.Utf8))
    raw = raw.join(combos, on=["place_scheme", "place_code", "place_within"], how="left", nulls_equal=True)
    unplaced = raw.filter(pl.col("place_key").is_null())
    held = (
        unplaced.group_by("place_scheme", "place_code").agg(pl.len().cast(pl.Int64).alias("rows"))
        .with_columns(pl.lit(sid).alias("source_id")).select("source_id", "place_scheme", "place_code", "rows")
        .sort("rows", descending=True)
    )
    raw = raw.filter(pl.col("place_key").is_not_null())
    health["held_rows"] = int(unplaced.height)

    # Periods: both ends required, start <= end.
    bad_period = raw.filter(pl.col("period_end").is_null() | pl.col("period_start").is_null() | (pl.col("period_start") > pl.col("period_end")))
    raw = raw.filter(pl.col("period_end").is_not_null() & pl.col("period_start").is_not_null() & (pl.col("period_start") <= pl.col("period_end")))
    health["bad_period_rows"] = int(bad_period.height)

    # Values: non-finite numbers become null and are flagged; rows with nothing at all are dropped.
    def addflag(df: pl.DataFrame, cond: pl.Expr, name: str) -> pl.DataFrame:
        return df.with_columns(
            pl.when(cond.fill_null(False)).then(pl.col("flags").list.concat(pl.lit([name], dtype=pl.List(pl.Utf8))))
            .otherwise(pl.col("flags")).alias("flags")
        )

    raw = addflag(raw, pl.col("value").is_nan() | pl.col("value").is_infinite(), "nonfinite")
    raw = raw.with_columns([
        pl.when(pl.col(c).is_nan() | pl.col(c).is_infinite()).then(None).otherwise(pl.col(c)).alias(c)
        for c in ("value", "lower", "upper", "num", "den")
    ])
    empty_rows = raw.filter(pl.col("value").is_null() & pl.col("value_text").is_null())
    raw = raw.filter(pl.col("value").is_not_null() | pl.col("value_text").is_not_null())
    health["empty_rows"] = int(empty_rows.height)

    reg = pl.DataFrame(
        [{"indicator_id": i.id, "_lo": i.valid_range[0], "_hi": i.valid_range[1], "_min_den": i.min_den,
          "_cum": i.cumulative, "_cats": list(i.categories)} for i in INDICATOR_BY_ID.values()],
        schema={"indicator_id": pl.Utf8, "_lo": pl.Float64, "_hi": pl.Float64, "_min_den": pl.Float64, "_cum": pl.Boolean,
                "_cats": pl.List(pl.Utf8)},
    )
    raw = raw.join(reg, on="indicator_id", how="left")
    raw = addflag(raw, (pl.col("value") < pl.col("_lo")) | (pl.col("value") > pl.col("_hi")), "out_of_range")
    raw = addflag(raw, pl.col("num").is_not_null() & pl.col("den").is_not_null() & (pl.col("num") > pl.col("den")), "num_gt_den")
    raw = addflag(raw, pl.col("_min_den").is_not_null() & pl.col("den").is_not_null() & (pl.col("den") < pl.col("_min_den")), "small_n")
    raw = addflag(raw, pl.col("lower").is_not_null() & pl.col("upper").is_not_null() & (pl.col("lower") > pl.col("upper")), "bad_interval")
    raw = addflag(raw, pl.col("value_text").is_not_null() & (pl.col("_cats").list.len() > 0)
                  & ~pl.col("_cats").list.contains(pl.col("value_text")), "unknown_category")

    strata_vals = raw["strata"].fill_null("").unique().to_list()
    raw = raw.with_columns(
        pl.col("strata").fill_null("").replace_strict({v: S.canonical_strata(v) for v in strata_vals}, return_dtype=pl.Utf8).alias("strata"),
        pl.lit(sid).alias("source_id"),
    )
    raw = raw.with_columns(
        pl.concat_str(["source_id", "indicator_id", "pathogen_id", "place_key", "strata"], separator="|").alias("series_key")
    )

    # One row per (series, period): the latest publication wins.
    before = raw.height
    raw = raw.with_row_index("_i").sort(["series_key", "period_start", "period_end", "as_of", "_i"], nulls_last=False)
    raw = raw.unique(subset=["series_key", "period_start", "period_end"], keep="last", maintain_order=True).drop("_i")
    health["duplicate_rows"] = before - raw.height

    raw = raw.sort(["series_key", "period_end"])
    raw = addflag(raw, pl.col("_cum") & (pl.col("value") < pl.col("value").shift(1).over("series_key")), "cum_decrease")

    obs = raw.with_columns(pl.col("flags").list.unique(maintain_order=True)).with_columns(pl.lit(version, dtype=pl.Int64).alias("updated_v"))
    obs = obs.select([pl.col(c).cast(t) for c, t in S.OBS_SCHEMA.items()])

    if previous is not None and previous.height and "updated_v" in previous.columns:
        cmp = ["value", "lower", "upper", "num", "den", "value_text", "flags", "as_of"]
        prev = previous.select(["series_key", "period_start", "period_end", *cmp, "updated_v"]).rename(
            {c: f"_p_{c}" for c in [*cmp, "updated_v"]}
        )
        j = obs.join(prev, on=["series_key", "period_start", "period_end"], how="left")
        same = pl.lit(True)
        for c in cmp:
            same = same & ((pl.col(c) == pl.col(f"_p_{c}")) | (pl.col(c).is_null() & pl.col(f"_p_{c}").is_null())).fill_null(False)
        j = j.with_columns(pl.when(pl.col("_p_updated_v").is_not_null() & same).then(pl.col("_p_updated_v")).otherwise(pl.col("updated_v")).alias("updated_v"))
        obs = j.select(list(S.OBS_SCHEMA))

    health["rows"] = obs.height
    health["series"] = obs["series_key"].n_unique() if obs.height else 0
    flag_counts = obs.select(pl.col("flags").explode().drop_nulls().value_counts(sort=True)).unnest("flags") if obs.height else None
    health["flags"] = {r[0]: int(r[1]) for r in flag_counts.iter_rows()} if flag_counts is not None and flag_counts.height else {}
    if obs.height:
        health["latest_period"] = str(obs["period_end"].max())
    return obs, held, health


def standardize_docs(batch: Batch, version: int, previous: Optional[pl.DataFrame]) -> pl.DataFrame:
    raw = batch.docs
    if raw is None or raw.height == 0:
        return S.empty(S.DOC_SCHEMA)
    docs = raw.with_columns(pl.lit(batch.source.id).alias("source_id"))
    docs = docs.with_columns(
        pl.struct(["title", "sections"]).map_elements(
            lambda s: hashlib.sha256(json.dumps(s, sort_keys=True, default=str).encode()).hexdigest()[:20], return_dtype=pl.Utf8,
        ).alias("text_hash"),
        pl.lit(version, dtype=pl.Int64).alias("updated_v"),
    ).unique(subset=["doc_id"], keep="last", maintain_order=True)
    docs = docs.select([pl.col(c).cast(t) for c, t in S.DOC_SCHEMA.items()])
    if previous is not None and previous.height:
        prev = previous.select("doc_id", pl.col("text_hash").alias("_ph"), pl.col("updated_v").alias("_pv"))
        docs = docs.join(prev, on="doc_id", how="left").with_columns(
            pl.when(pl.col("_ph") == pl.col("text_hash")).then(pl.col("_pv")).otherwise(pl.col("updated_v")).alias("updated_v")
        ).select(list(S.DOC_SCHEMA))
    return docs.sort("published", descending=True, nulls_last=True)


class Snapshot:
    """A read-only view of one store version, loaded lazily and cached by IndicatorStore."""

    def __init__(self, root: Path, version: int):
        self.root = root
        self.version = version
        self.manifest: Dict[str, Any] = json.loads((root / "manifest.json").read_text())
        self.registry: Dict[str, Any] = json.loads((root / "registry.json").read_text())
        self.series: pl.DataFrame = pl.read_parquet(root / "series.parquet")
        self.places: pl.DataFrame = pl.read_parquet(root / "places.parquet")
        self._records: Optional[pl.DataFrame] = None
        self._index: Optional[EntityIndex] = None
        self._place_index: Optional[PlaceIndex] = None
        self._lock = threading.Lock()

    @property
    def records(self) -> pl.DataFrame:
        with self._lock:
            if self._records is None:
                self._records = pl.read_parquet(self.root / "records.parquet")
            return self._records

    @property
    def index(self) -> EntityIndex:
        recs = self.records
        with self._lock:
            if self._index is None:
                self._index = EntityIndex(recs)
            return self._index

    @property
    def place_index(self) -> PlaceIndex:
        with self._lock:
            if self._place_index is None:
                self._place_index = reference_index().with_extra(places_from_frame(self.places))
            return self._place_index

    def source_files(self, kind: str) -> List[Path]:
        d = self.root / kind
        return sorted(d.glob("*.parquet")) if d.is_dir() else []

    def observations(self, series_keys: Sequence[str], start: Optional[date] = None, end: Optional[date] = None) -> pl.DataFrame:
        """Rows for the given series, from only the source files they live in."""
        if not series_keys:
            return S.empty(S.OBS_SCHEMA)
        by_source: Dict[str, List[str]] = {}
        for k in series_keys:
            parts = S.parse_series_key(k)
            if parts:
                by_source.setdefault(parts["source_id"], []).append(k)
        frames = []
        for sid, keys in by_source.items():
            p = self.root / "obs" / _file_name(sid)
            if not p.is_file():
                continue
            q = pl.scan_parquet(p).filter(pl.col("series_key").is_in(keys))
            if start is not None:
                q = q.filter(pl.col("period_end") >= start)
            if end is not None:
                q = q.filter(pl.col("period_end") <= end)
            frames.append(q.collect())
        return pl.concat(frames) if frames else S.empty(S.OBS_SCHEMA)

    def documents(self) -> pl.DataFrame:
        files = self.source_files("docs")
        return pl.concat([pl.read_parquet(f) for f in files]) if files else S.empty(S.DOC_SCHEMA)

    def links(self) -> pl.DataFrame:
        files = self.source_files("links")
        return pl.concat([pl.read_parquet(f) for f in files]) if files else S.empty(S.LINK_SCHEMA)

    def held(self) -> pl.DataFrame:
        files = self.source_files("held")
        return pl.concat([pl.read_parquet(f) for f in files]) if files else pl.DataFrame(
            schema={"source_id": pl.Utf8, "place_scheme": pl.Utf8, "place_code": pl.Utf8, "rows": pl.Int64})


class IndicatorStore:
    """Builds and serves indicator snapshots under <data_dir>/indicators."""

    def __init__(self, data_dir: Path | str, adapters: Sequence[Any] = ()):
        self.root = Path(data_dir) / "indicators"
        self.adapters = list(adapters)
        self._build_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._snapshot: Optional[Snapshot] = None
        self._pending = False
        self._worker: Optional[threading.Thread] = None
        self.last_error: Optional[str] = None
        self.last_build_seconds: Optional[float] = None
        self._maint_stop = threading.Event()
        self._maint_thread: Optional[threading.Thread] = None

    def start_maintenance(self, interval_s: float = 600.0) -> None:
        """Check for changed inputs now and every `interval_s` (hub truth syncs, file updates). A check
        whose fingerprints all match costs milliseconds and writes nothing."""
        if self._maint_thread is not None and self._maint_thread.is_alive():
            return
        self._maint_stop.clear()

        def loop() -> None:
            while not self._maint_stop.is_set():
                self.request_rebuild()
                self._maint_stop.wait(max(30.0, float(interval_s)))

        self._maint_thread = threading.Thread(target=loop, name="indicator-maintenance", daemon=True)
        self._maint_thread.start()

    def stop_maintenance(self) -> None:
        self._maint_stop.set()

    # -------------------------------------------------------------------------------------- reading

    def current_version(self) -> Optional[int]:
        try:
            txt = (self.root / "CURRENT").read_text().strip()
        except OSError:
            return None
        m = re.fullmatch(r"v(\d+)", txt)
        return int(m.group(1)) if m else None

    def snapshot(self) -> Optional[Snapshot]:
        """The live snapshot, or None before the first build."""
        v = self.current_version()
        if v is None:
            return None
        with self._state_lock:
            if self._snapshot is not None and self._snapshot.version == v:
                return self._snapshot
        root = self.root / "snapshots" / f"v{v:06d}"
        try:
            snap = Snapshot(root, v)
        except (OSError, ValueError, pl.exceptions.PolarsError) as exc:
            logger.warning("Indicator snapshot v%s unreadable: %s", v, exc)
            return self._snapshot
        with self._state_lock:
            self._snapshot = snap
        return snap

    # -------------------------------------------------------------------------------------- building

    def request_rebuild(self, *, reason: str = "") -> None:
        """Rebuild in a background thread; calls made while one runs fold into one more build."""
        with self._state_lock:
            self._pending = True
            if self._worker is not None and self._worker.is_alive():
                return
            self._worker = threading.Thread(target=self._drain, name="indicator-store", daemon=True)
            self._worker.start()
        if reason:
            logger.info("Indicator store rebuild requested: %s", reason)

    def _drain(self) -> None:
        while True:
            with self._state_lock:
                if not self._pending:
                    self._worker = None
                    return
                self._pending = False
            try:
                self.build()
                snap = self.snapshot()
                if snap is not None:
                    _ = snap.index  # warm the search index off the request path
            except Exception as exc:  # a failed build leaves the previous snapshot live
                logger.exception("Indicator store build failed")
                self.last_error = str(exc)

    def wait_idle(self, timeout: float = 60.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._state_lock:
                w = self._worker
            if w is None or not w.is_alive():
                return True
            w.join(0.05)
        return False

    def build(self, *, force: bool = False) -> Dict[str, Any]:
        """Build a new snapshot if any source's inputs changed (or `force`). Returns the manifest."""
        with self._build_lock:
            t0 = time.time()
            prev_v = self.current_version()
            prev_root = self.root / "snapshots" / f"v{prev_v:06d}" if prev_v is not None else None
            prev_manifest: Dict[str, Any] = {}
            if prev_root is not None:
                try:
                    prev_manifest = json.loads((prev_root / "manifest.json").read_text())
                except (OSError, ValueError):
                    prev_root, prev_manifest = None, {}
            prev_sources: Dict[str, Any] = dict(prev_manifest.get("sources") or {})
            if prev_manifest and prev_manifest.get("schema_version") != S.STORE_SCHEMA_VERSION:
                force = True  # files laid out by an older store version are rebuilt, never carried forward

            plans: List[Plan] = []
            adapter_errors: Dict[str, str] = {}
            for ad in self.adapters:
                name = getattr(ad, "name", type(ad).__name__)
                try:
                    for p in ad.plan():
                        p.adapter = p.adapter or name
                        plans.append(p)
                except Exception as exc:
                    logger.warning("Indicator adapter %s failed to plan: %s", name, exc)
                    adapter_errors[name] = str(exc)
            planned = {p.source_id for p in plans}

            def _needs(p: Plan) -> bool:
                m = prev_sources.get(p.source_id) or {}
                if force or m.get("fingerprint") == p.fingerprint:
                    return force
                if m.get("attempted_fingerprint") != p.fingerprint:
                    return True
                # The same inputs failed before: a rejection waits for new inputs; an unexpected error retries hourly.
                return bool(m.get("transient")) and time.time() - float(m.get("attempted_at") or 0) > TRANSIENT_RETRY_S

            changed = [p for p in plans if _needs(p)]
            # A source is removed only when its own adapter planned successfully and no longer lists it.
            # Sources of an adapter that failed, or is not configured in this process, keep their data.
            healthy = {getattr(ad, "name", type(ad).__name__) for ad in self.adapters} - set(adapter_errors)
            removed = {sid for sid, m in prev_sources.items() if sid not in planned and m.get("adapter") in healthy}
            if prev_root is not None and not changed and not removed and not force:
                with self._state_lock:
                    self.last_error = None
                return prev_manifest

            # Past CURRENT and any snapshot directory a crashed build left behind, so one failure never blocks the next.
            existing = [int(p.name[1:]) for p in (self.root / "snapshots").glob("v*") if p.is_dir() and p.name[1:].isdigit()]
            version = max([prev_v or 0, *existing]) + 1
            stage = self.root / "snapshots" / f".v{version:06d}.building"
            final = self.root / "snapshots" / f"v{version:06d}"
            shutil.rmtree(stage, ignore_errors=True)
            stage.mkdir(parents=True)

            places = reference_index()
            extra_places: List[Place] = []
            if prev_root is not None and (prev_root / "places.parquet").is_file():
                prev_places = pl.read_parquet(prev_root / "places.parquet").filter(pl.col("origin") != "reference")
                prev_extra = {p.key: p for p in places_from_frame(prev_places)}
            else:
                prev_extra = {}

            sources_meta: Dict[str, Any] = {}
            dyn_sources: Dict[str, Source] = {}
            change_rows: List[dict] = []
            adapter_of = {p.source_id: p.adapter for p in plans}

            # Unchanged sources: link their files forward.
            changed_ids = {p.source_id for p in changed}
            for sid, meta in prev_sources.items():
                if sid in changed_ids or sid in removed:
                    continue
                for kind in ("obs", "stats", "docs", "links", "held"):
                    f = prev_root / kind / _file_name(sid) if prev_root is not None else None
                    if f is not None and f.is_file():
                        _link_or_copy(f, stage / kind / _file_name(sid))
                sources_meta[sid] = meta
                if meta.get("dynamic_source"):
                    dyn_sources[sid] = Source(**{k: v for k, v in meta["dynamic_source"].items() if k in Source.__dataclass_fields__})
                for k in meta.get("place_keys") or []:
                    if k in prev_extra:
                        extra_places.append(prev_extra[k])

            # Changed sources: build, standardise, validate.
            for plan in changed:
                sid = plan.source_id
                prev_meta = prev_sources.get(sid) or {}
                prev_obs_path = prev_root / "obs" / _file_name(sid) if prev_root is not None else None
                prev_obs = pl.read_parquet(prev_obs_path) if prev_obs_path is not None and prev_obs_path.is_file() else None
                meta: Dict[str, Any] = {"fingerprint": plan.fingerprint, "adapter": adapter_of.get(sid), "built_v": version}
                try:
                    batch = plan.build()
                    if batch.source.id != sid:
                        raise BatchRejected(f"adapter returned source {batch.source.id!r} for plan {sid!r}")
                    if sid not in SOURCE_BY_ID:
                        dyn_sources[sid] = batch.source
                        meta["dynamic_source"] = {k: (dict(v) if k == "extra" else v) for k, v in batch.source.__dict__.items()}
                    # Resolve against reference places and this source's own, so a source never depends on build order.
                    idx = places.with_extra(batch.places) if batch.places else places
                    obs, held, health = standardize(batch, idx, version, prev_obs)
                    docs = standardize_docs(batch, version, None if prev_root is None else (
                        pl.read_parquet(prev_root / "docs" / _file_name(sid)) if (prev_root / "docs" / _file_name(sid)).is_file() else None))
                    prev_rows = int(prev_meta.get("rows") or 0)
                    if batch.shrink_guard and prev_obs is not None and prev_rows >= SHRINK_GUARD_MIN_ROWS and obs.height < prev_rows * SHRINK_GUARD_RATIO:
                        raise BatchRejected(f"{obs.height} rows after standardising, previously {prev_rows}; keeping previous data")
                    if obs.height == 0 and docs.height == 0:
                        raise BatchRejected("no usable rows")
                    stats = series_stats(obs)
                    _write_parquet(obs, stage / "obs" / _file_name(sid))
                    _write_parquet(stats, stage / "stats" / _file_name(sid))
                    if docs.height:
                        _write_parquet(docs, stage / "docs" / _file_name(sid))
                    if held.height:
                        _write_parquet(held, stage / "held" / _file_name(sid))
                    if batch.links is not None and batch.links.height:
                        links = self._resolve_links(batch.links, idx, sid)
                        _write_parquet(links, stage / "links" / _file_name(sid))
                    used_places = set(obs["place_key"].unique().to_list()) if obs.height else set()
                    new_places = [p for p in batch.places if p.key in used_places or p.key in places]
                    extra_places.extend(p for p in new_places if p.key not in places)
                    meta.update(health)
                    meta.update({"ok": True, "error": None, "attempted_fingerprint": None, "transient": None, "docs": docs.height, "notes": batch.notes[:50],
                                 "place_keys": sorted(p.key for p in new_places if p.key not in places),
                                 "content_hash": _frame_hash(obs.drop("updated_v"))})
                    change_rows.extend(self._diff_series(sid, prev_obs, obs, version))
                except Exception as exc:
                    reason = str(exc) if isinstance(exc, BatchRejected) else f"{type(exc).__name__}: {exc}"
                    logger.warning("Indicator source %s not updated: %s", sid, reason)
                    meta = dict(prev_meta) if prev_meta else {"fingerprint": None, "adapter": adapter_of.get(sid), "rows": 0}
                    meta.update({"ok": False, "error": reason, "last_attempt_v": version, "attempted_fingerprint": plan.fingerprint,
                                 "fingerprint": prev_meta.get("fingerprint"), "attempted_at": time.time(),
                                 "transient": not isinstance(exc, BatchRejected)})
                    if not prev_meta.get("dynamic_source"):
                        dyn_sources.pop(sid, None)
                    for kind in ("obs", "stats", "docs", "links", "held"):  # drop anything this attempt staged
                        try:
                            (stage / kind / _file_name(sid)).unlink()
                        except FileNotFoundError:
                            pass
                    if prev_root is not None:
                        for kind in ("obs", "stats", "docs", "links", "held"):
                            f = prev_root / kind / _file_name(sid)
                            if f.is_file():
                                _link_or_copy(f, stage / kind / _file_name(sid))
                    for k in (prev_meta.get("place_keys") or []):
                        if k in prev_extra:
                            extra_places.append(prev_extra[k])
                    if prev_meta.get("dynamic_source"):
                        dyn_sources[sid] = Source(**{k: v for k, v in prev_meta["dynamic_source"].items() if k in Source.__dataclass_fields__})
                sources_meta[sid] = meta

            for sid in removed:
                change_rows.append({"version": version, "source_id": sid, "series_key": None, "change": "source_removed", "rows": 0})

            # Global tables.
            place_idx = places.with_extra(extra_places)
            places_df = place_idx.frame()
            _write_parquet(places_df, stage / "places.parquet")
            stats_files = sorted((stage / "stats").glob("*.parquet")) if (stage / "stats").is_dir() else []
            series = pl.concat([pl.read_parquet(f) for f in stats_files]) if stats_files else pl.DataFrame(schema=STATS_SCHEMA)
            _write_parquet(series, stage / "series.parquet")
            reg = registry_snapshot(dyn_sources.values())
            (stage / "registry.json").write_text(json.dumps(reg, indent=1, sort_keys=True, default=str))
            records = build_records(series, places_df, reg)
            _write_parquet(records, stage / "records.parquet")

            manifest = {
                "schema_version": S.STORE_SCHEMA_VERSION,
                "version": version,
                "built_at": datetime.now(timezone.utc).isoformat(),
                "previous_version": prev_v,
                "sources": sources_meta,
                "adapter_errors": adapter_errors,
                "totals": {
                    "series": int(series.height),
                    "rows": int(sum(int(m.get("rows") or 0) for m in sources_meta.values())),
                    "places_with_data": int(series["place_key"].n_unique()) if series.height else 0,
                    "records": int(records.height),
                    "documents": int(sum(int(m.get("docs") or 0) for m in sources_meta.values())),
                },
            }
            (stage / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True, default=str))

            os.replace(stage, final)
            if change_rows:
                ch = pl.DataFrame(change_rows, schema={"version": pl.Int64, "source_id": pl.Utf8, "series_key": pl.Utf8,
                                                        "change": pl.Utf8, "rows": pl.Int64})
                _write_parquet(ch, self.root / "changes" / f"v{version:06d}.parquet")
            _atomic_write_bytes(self.root / "CURRENT", f"v{version:06d}\n".encode())
            self._prune()
            self.last_build_seconds = round(time.time() - t0, 3)
            with self._state_lock:
                self.last_error = None
            logger.info("Indicator store v%d built in %.2fs (%d sources rebuilt, %d series)",
                        version, self.last_build_seconds, len(changed), series.height)
            return manifest

    @staticmethod
    def _resolve_links(links: pl.DataFrame, idx: PlaceIndex, sid: str) -> pl.DataFrame:
        """Keep links whose place exists and whose truth series belongs to this source."""
        return links.filter(
            pl.col("place_key").is_in(list(idx.by_key)) & pl.col("truth_series_key").str.starts_with(sid + "|")
        ).select([pl.col(c).cast(t) for c, t in S.LINK_SCHEMA.items()])

    @staticmethod
    def _diff_series(sid: str, prev: Optional[pl.DataFrame], cur: pl.DataFrame, version: int) -> List[dict]:
        """Series added, changed (any row's updated_v is this version) or removed, for the change log."""
        out: List[dict] = []
        cur_keys = cur.group_by("series_key").agg((pl.col("updated_v") == version).sum().alias("n"), pl.len().alias("len")) if cur.height else None
        prev_len = dict(prev.group_by("series_key").len().iter_rows()) if prev is not None and prev.height else {}
        prev_keys = set(prev_len)
        if cur_keys is not None:
            for k, n, ln in cur_keys.iter_rows():
                if k not in prev_keys:
                    out.append({"version": version, "source_id": sid, "series_key": k, "change": "added", "rows": int(n)})
                elif n or ln < prev_len[k]:  # new or revised rows, or rows the source retracted
                    out.append({"version": version, "source_id": sid, "series_key": k, "change": "changed",
                                "rows": int(n) + max(0, prev_len[k] - int(ln))})
        cur_set = set(cur["series_key"].unique().to_list()) if cur.height else set()
        for k in prev_keys - cur_set:
            out.append({"version": version, "source_id": sid, "series_key": k, "change": "removed", "rows": 0})
        return out

    def _prune(self) -> None:
        snaps = sorted(p for p in (self.root / "snapshots").glob("v*") if p.is_dir())
        for old in snaps[:-KEEP_SNAPSHOTS]:
            shutil.rmtree(old, ignore_errors=True)
        for stale in (self.root / "snapshots").glob(".v*.building"):
            if time.time() - stale.stat().st_mtime > 3600:
                shutil.rmtree(stale, ignore_errors=True)

    # -------------------------------------------------------------------------------------- queries

    def status(self) -> Dict[str, Any]:
        snap = self.snapshot()
        out: Dict[str, Any] = {"version": None, "building": bool(self._worker and self._worker.is_alive()), "error": self.last_error}
        if snap is None:
            return out
        m = snap.manifest
        out.update({
            "version": m.get("version"), "built_at": m.get("built_at"), "totals": m.get("totals"),
            "adapter_errors": m.get("adapter_errors") or {}, "last_build_seconds": self.last_build_seconds,
            "sources": {
                sid: {k: meta.get(k) for k in ("ok", "error", "rows", "series", "docs", "held_rows", "latest_period", "flags", "built_v", "notes")}
                for sid, meta in sorted((m.get("sources") or {}).items())
            },
        })
        return out

    def changes_since(self, version: int) -> pl.DataFrame:
        files = sorted((self.root / "changes").glob("v*.parquet")) if (self.root / "changes").is_dir() else []
        frames = [pl.read_parquet(f) for f in files if int(f.stem[1:]) > version]
        return pl.concat(frames) if frames else pl.DataFrame(schema={"version": pl.Int64, "source_id": pl.Utf8, "series_key": pl.Utf8,
                                                                    "change": pl.Utf8, "rows": pl.Int64})


def series_query(series: pl.DataFrame, snap: Snapshot, *, place: Optional[str] = None, within: Optional[str] = None,
                 pathogen: Optional[str] = None, indicator: Optional[str] = None, source: Optional[str] = None,
                 today: Optional[date] = None) -> pl.DataFrame:
    """Filter the coverage index. `pathogen` includes descendants; `within` includes every place under a group."""
    f = series
    if place:
        f = f.filter(pl.col("place_key") == place)
    if within:
        under = snap.places.filter(pl.col("ancestors").list.contains(within) | (pl.col("place_key") == within))["place_key"]
        f = f.filter(pl.col("place_key").is_in(under.to_list()))
    if pathogen:
        f = f.filter((pl.col("pathogen_id") == pathogen) | pl.col("pathogen_id").str.starts_with(pathogen + "."))
    if indicator:
        f = f.filter(pl.col("indicator_id") == indicator)
    if source:
        f = f.filter(pl.col("source_id") == source)
    t = today or date.today()
    return f.with_columns(
        (pl.lit(t) - pl.col("last_period")).dt.total_days().cast(pl.Int64).alias("age_days"),
        ((pl.lit(t) - pl.col("last_period")).dt.total_days() > (pl.col("cadence_days").fill_null(7) * 3).clip(lower_bound=21)).alias("stale"),
    )

