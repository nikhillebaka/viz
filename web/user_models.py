"""Per-session (Tier 1) and per-user (Tier 2) single-model upload store."""

from __future__ import annotations

import hmac
from pathlib import Path
import re
import shutil
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from viz.core.ingest import (
    MAX_SINGLE_MODEL_UNCOMPRESSED_BYTES,
    SingleModelIncompatibleError,
    SingleModelTooLargeError,
    ingest_single_model,
    validate_model_id as _core_validate_model_id,
)
from viz.core.overlay import OverlayModel, RequestOverlay
from viz.core.yaml_lite import (
    MetadataTooLargeError,
    MetadataValidationError,
    validate_metadata_yaml_text as _core_validate_metadata_yaml_text,
)
from viz.web.auth import RequestIdentity
from viz.web.bundle import (
    RateLimitExceededError,
    StorageBudgetExceededError,
    UploadConflictError,
    UploadIncompatibleError,
    UploadTooLargeError,
    UploadValidationError,
)
from viz.web.config import WebConfig
from viz.web.storage import (
    TOUCH_INTERVAL_SECONDS,
    TieredQuotaPool,
    atomic_write_json,
    atomic_write_text,
    dir_bytes,
    prune_empty_parents,
    read_json,
    utcnow_iso,
)

_HUB_DIR_SAFE_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def validate_model_id(raw: Any) -> str:
    """Validate a single-model identifier or raise UploadValidationError."""
    try:
        return _core_validate_model_id(raw)
    except ValueError as exc:
        raise UploadValidationError(str(exc)) from exc


def validate_metadata_yaml_text(raw_text: Any) -> Dict[str, Any]:
    """Validate metadata YAML text and map core errors to web HTTP upload errors."""
    if not isinstance(raw_text, str):
        raise UploadValidationError("Metadata content must be UTF-8 text.")
    try:
        return _core_validate_metadata_yaml_text(raw_text)
    except MetadataTooLargeError as exc:
        raise UploadTooLargeError(str(exc)) from exc
    except MetadataValidationError as exc:
        raise UploadIncompatibleError(str(exc)) from exc


def _safe_hub_dir_seg(hub_id: str) -> str:
    clean = str(hub_id or "").strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean or not _HUB_DIR_SAFE_RE.match(clean):
        raise UploadValidationError("Invalid target hub identifier.")
    return clean


def ingest_uploaded_model(
    staging_dir: Path,
    out_dir: Path,
    *,
    model_id: str,
    ctx: Any,
    mgr: Any = None,
    max_uncompressed_bytes: int = MAX_SINGLE_MODEL_UNCOMPRESSED_BYTES,
) -> Dict[str, Any]:
    """Validate and ingest a staged single-model upload bundle against `ctx`, mapping errors for HTTP."""
    clean_mid = validate_model_id(model_id)
    try:
        return ingest_single_model(
            staging_dir,
            out_dir,
            model_id=clean_mid,
            ctx=ctx,
            mgr=mgr,
            max_uncompressed_bytes=max_uncompressed_bytes,
        )
    except (SingleModelTooLargeError, MetadataTooLargeError) as exc:
        raise UploadTooLargeError(str(exc)) from exc
    except SingleModelIncompatibleError as exc:
        raise UploadIncompatibleError(str(exc), suggested_hub=exc.suggested_hub) from exc
    except MetadataValidationError as exc:
        raise UploadIncompatibleError(str(exc)) from exc
    except ValueError as exc:
        raise UploadValidationError(str(exc)) from exc


class UserModelStore:
    """
    Manages per-session (Tier 1) and per-user (Tier 2) single-model uploads keyed by `(owner, hub_id, model_id)`.
    Quota accounting and locking are shared cleanly across hubs and models via `TieredQuotaPool`.
    """

    def __init__(
        self,
        data_dir: Path,
        cfg: WebConfig,
        *,
        quota_pool: Optional[TieredQuotaPool] = None,
    ):
        self.data_dir = Path(data_dir).resolve()
        self.cfg = cfg
        self._pool = quota_pool or TieredQuotaPool(self.data_dir, cfg)
        self.ephem_root = self._pool.model_ephem_root
        self.users_root = self._pool.model_users_root
        self._last_touch: Dict[Tuple[str, str, str], float] = {}

    def _owner_info(self, identity: RequestIdentity, tier: str) -> Tuple[str, str, Path]:
        clean_tier = "persistent" if (tier == "persistent" and identity.user is not None) else "ephem"
        if clean_tier == "persistent":
            assert identity.user is not None
            return clean_tier, identity.user.user_hash, self.users_root / identity.user.user_hash
        if not identity.sid_hash:
            raise UploadValidationError("Missing session hash for ephemeral model upload.")
        return clean_tier, identity.sid_hash, self.ephem_root / identity.sid_hash

    def _owner_roots(self, identity: RequestIdentity) -> Tuple[str, List[Tuple[str, str, Path]]]:
        owner_parts: List[str] = []
        roots: List[Tuple[str, str, Path]] = []
        if identity.user is not None:
            owner_parts.append(f"user:{identity.user.user_hash}")
            roots.append(("persistent", identity.user.user_hash, self.users_root / identity.user.user_hash))
        if identity.sid_hash:
            owner_parts.append(f"sid:{identity.sid_hash}")
            roots.append(("ephem", identity.sid_hash, self.ephem_root / identity.sid_hash))
        return "|".join(owner_parts), roots

    def _model_dir(self, owner_dir: Path, hub_id: str, model_id: str) -> Path:
        hub_seg = _safe_hub_dir_seg(hub_id)
        mid_seg = validate_model_id(model_id)
        root_bound = owner_dir.resolve()
        target = (root_bound / hub_seg / mid_seg).resolve()
        if root_bound not in target.parents:
            raise UploadValidationError("Invalid model workspace path.")
        return target

    @staticmethod
    def _iter_owner_models(owner_dir: Path) -> List[Tuple[Path, Dict[str, Any], int]]:
        items: List[Tuple[Path, Dict[str, Any], int]] = []
        if not owner_dir.is_dir():
            return items
        for hub_dir in owner_dir.iterdir():
            if not hub_dir.is_dir():
                continue
            for m_dir in hub_dir.iterdir():
                if not m_dir.is_dir():
                    continue
                items.append((m_dir, read_json(m_dir / "meta.json") or {}, dir_bytes(m_dir)))
        return items

    def ephem_total_bytes(self) -> int:
        return dir_bytes(self.ephem_root) if self.ephem_root.is_dir() else 0

    def user_bytes(self, user_hash: str) -> int:
        if not user_hash:
            return 0
        u_dir = (self.users_root / user_hash).resolve()
        return dir_bytes(u_dir) if (self.users_root in u_dir.parents and u_dir.is_dir()) else 0

    def save_model(
        self,
        staged_model_dir: Path,
        *,
        hub_id: str,
        model_info: Dict[str, Any],
        identity: RequestIdentity,
        tier: str = "ephem",
        client_ip_hash: Optional[str] = None,
        existing_model_ids: Optional[Set[str]] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        clean_tier, owner_hash, owner_dir = self._owner_info(identity, tier)
        clean_hub = _safe_hub_dir_seg(hub_id)
        model_id = validate_model_id(model_info.get("model_id"))
        incoming_bytes = dir_bytes(staged_model_dir)

        with self._pool.lock:
            self.reap_expired(now=ts)

            taken_lower = {str(m).lower() for m in (existing_model_ids or set())}
            existing_overlay = self.overlay_for(clean_hub, identity, now=ts)
            taken_lower.update(m.lower() for m in existing_overlay.models.keys())
            if model_id.lower() in taken_lower:
                raise UploadConflictError(
                    f"A model named '{model_id}' already exists in this hub. Rename your model to upload it."
                )

            own_items = self._iter_owner_models(owner_dir)
            if clean_tier == "persistent":
                if len(own_items) >= self.cfg.user_max_models:
                    raise UploadTooLargeError(
                        f"Account limit reached ({self.cfg.user_max_models} saved models). Remove an existing uploaded model first."
                    )
                if self._pool.user_persistent_bytes(owner_hash) + incoming_bytes > self.cfg.user_quota_bytes:
                    raise UploadTooLargeError(
                        f"Account storage quota ({self.cfg.user_quota_bytes // (1024 * 1024)} MB) exceeded."
                    )
                if self._pool.total_persistent_bytes() + incoming_bytes > self.cfg.users_max_total_bytes:
                    raise StorageBudgetExceededError("Server persistent storage is full; try temporary storage.")
            else:
                if len(own_items) >= self.cfg.ephem_max_models_per_session:
                    raise UploadTooLargeError(
                        f"Session limit reached ({self.cfg.ephem_max_models_per_session} temporary models). Remove one before adding another."
                    )
                if client_ip_hash and self._pool.ephem_ip_bytes(client_ip_hash) + incoming_bytes > self.cfg.ephem_max_bytes_per_ip:
                    raise RateLimitExceededError(
                        "Temporary upload storage quota reached for your address; remove an existing upload or wait for it to expire."
                    )
                if self._pool.total_ephem_bytes() + incoming_bytes > self.cfg.ephem_max_total_bytes:
                    raise StorageBudgetExceededError("Temporary upload scratch storage is currently full; try again shortly.")

            dest_dir = self._model_dir(owner_dir, clean_hub, model_id)
            dest_dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            has_meta_file = (staged_model_dir / "metadata.yml").is_file()
            meta: Dict[str, Any] = {
                "version": 1,
                "model_id": model_id,
                "hub_id": clean_hub,
                "tier": clean_tier,
                "owner_hash": owner_hash,
                "created_at": ts,
                "last_accessed_at": ts,
                "expires_at": (ts + self.cfg.ephem_ttl_seconds) if clean_tier == "ephem" else None,
                "dates": list(model_info.get("dates") or []),
                "seasons": list(model_info.get("seasons") or []),
                "targets": list(model_info.get("targets") or []),
                "output_types": list(model_info.get("output_types") or ["quantile"]),
                "extra_task_ids": list(model_info.get("extra_task_ids") or []),
                "has_samples": bool(model_info.get("has_samples", False)),
                "has_pmf": bool(model_info.get("has_pmf", False)),
                "from_samples": bool(model_info.get("from_samples", False)),
                "peak_targets": list(model_info.get("peak_targets") or []),
                "peak_dates": list(model_info.get("peak_dates") or []),
                "has_metadata": has_meta_file,
                "warnings": list(model_info.get("warnings") or []),
                "file_count": int(model_info.get("file_count") or 0),
                "bytes": int(incoming_bytes),
            }
            if clean_tier == "ephem" and client_ip_hash:
                meta["client_ip_hash"] = client_ip_hash

            if dest_dir.exists():
                shutil.rmtree(dest_dir, ignore_errors=True)
            atomic_write_json(staged_model_dir / "meta.json", meta)
            shutil.move(str(staged_model_dir), str(dest_dir))
            self._last_touch[(owner_hash, clean_hub, model_id)] = ts

        return self._public_summary(meta, now=ts)

    def _public_summary(self, meta: Dict[str, Any], *, hub_label: Optional[str] = None, now: float) -> Dict[str, Any]:
        tier = str(meta.get("tier") or "ephem")
        exp = meta.get("expires_at")
        ttl_rem = max(0, int(round(float(exp) - now))) if tier == "ephem" and exp is not None else None
        dates = list(meta.get("dates") or [])
        return {
            "model_id": meta.get("model_id"),
            "hub_id": meta.get("hub_id"),
            "hub_label": hub_label or meta.get("hub_id"),
            "tier": tier,
            "has_metadata": bool(meta.get("has_metadata", False)),
            "rounds": len(dates),
            "targets": list(meta.get("targets") or []),
            "bytes": int(meta.get("bytes") or 0),
            "ttl_seconds_remaining": ttl_rem,
            "created_at": utcnow_iso(meta.get("created_at")),
            "last_accessed_at": utcnow_iso(meta.get("last_accessed_at")),
        }

    def overlay_for(
        self,
        hub_id: Optional[str],
        identity: RequestIdentity,
        *,
        now: Optional[float] = None,
    ) -> RequestOverlay:
        ts = time.time() if now is None else float(now)
        clean_hub = (hub_id or "").strip()
        owner_key, roots = self._owner_roots(identity)
        if not clean_hub or not roots:
            return RequestOverlay(owner_key=owner_key or None, hub_id=clean_hub or None, models={})
        try:
            hub_seg = _safe_hub_dir_seg(clean_hub)
        except UploadValidationError:
            return RequestOverlay(owner_key=owner_key or None, hub_id=clean_hub or None, models={})

        models: Dict[str, OverlayModel] = {}
        with self._pool.lock:
            for tier, owner_hash, owner_dir in roots:
                hub_dir = (owner_dir / hub_seg).resolve()
                if owner_dir.resolve() not in hub_dir.parents or not hub_dir.is_dir():
                    continue
                for m_dir in sorted(hub_dir.iterdir()):
                    if not m_dir.is_dir():
                        continue
                    meta_json = m_dir / "meta.json"
                    meta = read_json(meta_json)
                    if not meta or not hmac.compare_digest(str(meta.get("owner_hash") or ""), owner_hash):
                        continue
                    if meta.get("hub_id") != clean_hub:
                        continue
                    exp = float(meta.get("expires_at") or 0.0)
                    if tier == "ephem" and exp and ts >= exp:
                        shutil.rmtree(m_dir, ignore_errors=True)
                        self._last_touch.pop((owner_hash, clean_hub, m_dir.name), None)
                        prune_empty_parents(m_dir.parent, self.ephem_root)
                        continue
                    mid = str(meta.get("model_id") or m_dir.name)
                    if mid in models:
                        continue
                    touch_key = (owner_hash, clean_hub, mid)
                    if ts - self._last_touch.get(touch_key, 0.0) >= TOUCH_INTERVAL_SECONDS or now is not None:
                        meta["last_accessed_at"] = ts
                        if tier == "ephem":
                            meta["expires_at"] = ts + self.cfg.ephem_ttl_seconds
                        atomic_write_json(meta_json, meta)
                        self._last_touch[touch_key] = ts

                    c_dir = m_dir / "cache"
                    yaml_path = m_dir / "metadata.yml"
                    q_pq = c_dir / "quantiles.parquet"
                    s_pq = c_dir / "samples.parquet"
                    p_pq = c_dir / "pmf.parquet"
                    pk_pq = c_dir / "peak.parquet"
                    ttl_rem = max(0.0, float(meta["expires_at"]) - ts) if tier == "ephem" and meta.get("expires_at") is not None else None
                    models[mid] = OverlayModel(
                        model_id=mid,
                        hub_id=clean_hub,
                        meta=meta,
                        quantiles_parquet=q_pq if q_pq.is_file() else None,
                        samples_parquet=s_pq if s_pq.is_file() else None,
                        pmf_parquet=p_pq if p_pq.is_file() else None,
                        peak_parquet=pk_pq if pk_pq.is_file() else None,
                        metadata_path=yaml_path if yaml_path.is_file() else None,
                        tier=tier,
                        ttl_seconds_remaining=ttl_rem,
                        bytes=int(meta.get("bytes") or 0),
                        warnings=list(meta.get("warnings") or []),
                    )

        return RequestOverlay(owner_key=owner_key or None, hub_id=clean_hub, models=models)

    def _locate_owned_model_dir(
        self,
        hub_id: str,
        model_id: str,
        identity: RequestIdentity,
        *,
        now: Optional[float] = None,
    ) -> Optional[Tuple[Path, Dict[str, Any], str, str]]:
        ts = time.time() if now is None else float(now)
        clean_hub = _safe_hub_dir_seg(hub_id)
        clean_mid = validate_model_id(model_id)
        _, candidates = self._owner_roots(identity)

        for tier, owner_hash, owner_dir in candidates:
            m_dir = self._model_dir(owner_dir, clean_hub, clean_mid)
            if not m_dir.is_dir():
                continue
            meta = read_json(m_dir / "meta.json")
            if not meta or not hmac.compare_digest(str(meta.get("owner_hash") or ""), owner_hash):
                continue
            if meta.get("hub_id") != clean_hub or meta.get("model_id") != clean_mid:
                continue
            exp = float(meta.get("expires_at") or 0.0)
            if tier == "ephem" and exp and ts >= exp:
                shutil.rmtree(m_dir, ignore_errors=True)
                self._last_touch.pop((owner_hash, clean_hub, clean_mid), None)
                prune_empty_parents(m_dir.parent, self.ephem_root)
                continue
            return m_dir, meta, owner_hash, tier
        return None

    def attach_metadata(
        self,
        hub_id: str,
        model_id: str,
        raw_text: str,
        identity: RequestIdentity,
        *,
        now: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        validate_metadata_yaml_text(raw_text)
        with self._pool.lock:
            located = self._locate_owned_model_dir(hub_id, model_id, identity, now=ts)
            if located is None:
                return None
            m_dir, meta, owner_hash, tier = located
            atomic_write_text(m_dir / "metadata.yml", raw_text)
            meta["has_metadata"] = True
            meta["last_accessed_at"] = ts
            meta["updated_at"] = utcnow_iso(ts)
            if tier == "ephem":
                meta["expires_at"] = ts + self.cfg.ephem_ttl_seconds
            meta["bytes"] = dir_bytes(m_dir)
            atomic_write_json(m_dir / "meta.json", meta)
            self._last_touch[(owner_hash, meta["hub_id"], meta["model_id"])] = ts
            return self._public_summary(meta, now=ts)

    def delete_model(self, hub_id: str, model_id: str, identity: RequestIdentity) -> bool:
        with self._pool.lock:
            located = self._locate_owned_model_dir(hub_id, model_id, identity)
            if located is None:
                return False
            m_dir, meta, owner_hash, tier = located
            shutil.rmtree(m_dir, ignore_errors=True)
            self._last_touch.pop((owner_hash, str(meta.get("hub_id")), str(meta.get("model_id"))), None)
            prune_empty_parents(m_dir.parent, self.users_root if tier == "persistent" else self.ephem_root)
            return True

    def delete_for_hub(self, hub_id: str) -> int:
        """Delete all uploaded single models attached to a deleted or expired private hub."""
        try:
            hub_seg = _safe_hub_dir_seg(hub_id)
        except UploadValidationError:
            return 0
        deleted = 0
        with self._pool.lock:
            for root in (self.ephem_root, self.users_root):
                if not root.is_dir():
                    continue
                for owner_dir in list(root.iterdir()):
                    if not owner_dir.is_dir():
                        continue
                    h_dir = owner_dir / hub_seg
                    if h_dir.is_dir():
                        for m_dir in list(h_dir.iterdir()):
                            if m_dir.is_dir():
                                deleted += 1
                                self._last_touch.pop((owner_dir.name, hub_seg, m_dir.name), None)
                        shutil.rmtree(h_dir, ignore_errors=True)
                    prune_empty_parents(owner_dir, root)
        return deleted

    def list_for_identity(
        self,
        identity: RequestIdentity,
        *,
        hub_labels: Optional[Dict[str, str]] = None,
        now: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        labels = hub_labels or {}
        out: List[Dict[str, Any]] = []
        seen: Set[Tuple[str, str]] = set()
        _, roots = self._owner_roots(identity)

        with self._pool.lock:
            for tier, owner_hash, owner_dir in roots:
                if not owner_dir.is_dir():
                    continue
                for m_dir, meta, _ in self._iter_owner_models(owner_dir):
                    hid = meta.get("hub_id")
                    mid = meta.get("model_id")
                    if not hid or not mid or not hmac.compare_digest(str(meta.get("owner_hash") or ""), owner_hash):
                        continue
                    exp = float(meta.get("expires_at") or 0.0)
                    if tier == "ephem" and exp and ts >= exp:
                        shutil.rmtree(m_dir, ignore_errors=True)
                        self._last_touch.pop((owner_hash, str(hid), str(mid)), None)
                        prune_empty_parents(m_dir.parent, self.ephem_root)
                        continue
                    key = (str(hid), str(mid))
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append(self._public_summary(meta, hub_label=labels.get(str(hid)), now=ts))

        out.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("model_id") or "")))
        return out

    def reap_expired(self, *, now: Optional[float] = None) -> int:
        ts = time.time() if now is None else float(now)
        if not self.ephem_root.is_dir():
            return 0
        deleted = 0
        with self._pool.lock:
            for sess_dir in list(self.ephem_root.iterdir()):
                if not sess_dir.is_dir():
                    continue
                for hub_dir in list(sess_dir.iterdir()):
                    if not hub_dir.is_dir():
                        continue
                    for m_dir in list(hub_dir.iterdir()):
                        if not m_dir.is_dir():
                            continue
                        meta = read_json(m_dir / "meta.json")
                        if not meta:
                            try:
                                age = ts - m_dir.stat().st_mtime
                            except OSError:
                                age = 0.0
                            if age >= 60.0:
                                shutil.rmtree(m_dir, ignore_errors=True)
                                deleted += 1
                            continue
                        exp = float(meta.get("expires_at") or 0.0)
                        if exp and ts >= exp:
                            shutil.rmtree(m_dir, ignore_errors=True)
                            self._last_touch.pop((sess_dir.name, hub_dir.name, m_dir.name), None)
                            deleted += 1
                    prune_empty_parents(hub_dir, self.ephem_root)
                prune_empty_parents(sess_dir, self.ephem_root)
        return deleted
