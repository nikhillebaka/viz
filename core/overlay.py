"""Request-scoped model and synthetic ensemble overlay (mode-agnostic across local and web)."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple


@dataclass(frozen=True)
class OverlayModel:
    """Single uploaded model bound to one active session/user on top of a base hub."""

    model_id: str
    hub_id: str
    meta: Dict[str, Any]
    quantiles_parquet: Optional[Path] = None
    samples_parquet: Optional[Path] = None
    pmf_parquet: Optional[Path] = None
    peak_parquet: Optional[Path] = None
    metadata_path: Optional[Path] = None
    tier: str = "ephem"
    ttl_seconds_remaining: Optional[float] = None
    bytes: int = 0
    warnings: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class RequestOverlay:
    """
    Request-scoped overlay carrying both private uploaded models and the session/user owner key
    for per-visitor synthetic ensembles. Default in local mode is empty (`owner_key=None, models={}`).
    """

    owner_key: Optional[str] = None
    hub_id: Optional[str] = None
    models: Dict[str, OverlayModel] = field(default_factory=dict)

    @property
    def has_models(self) -> bool:
        return bool(self.models)

    def signature(self) -> Tuple[Optional[str], Tuple[Tuple[str, str, int], ...]]:
        """Cache-key stamp reflecting owner key, uploaded model IDs, metadata presence, and size."""
        items = tuple(
            (mid, str((ent.meta or {}).get("updated_at") or (ent.meta or {}).get("created_at") or ""), int(ent.bytes))
            for mid, ent in sorted(self.models.items())
        )
        return (self.owner_key, items)

    def get(self, model_id: str) -> Optional[OverlayModel]:
        return self.models.get(model_id)

    def parquet_path(self, model_id: str, kind: str = "quantiles") -> Optional[Path]:
        ent = self.models.get(model_id)
        if ent is None:
            return None
        attr = f"{kind}_parquet"
        p = getattr(ent, attr, None)
        if p is not None and p.is_file():
            return p
        return None

    def metadata_path(self, model_id: str) -> Optional[Path]:
        ent = self.models.get(model_id)
        if ent is not None and ent.metadata_path is not None and ent.metadata_path.is_file():
            return ent.metadata_path
        return None

    def with_owner(self, owner_key: Optional[str]) -> "RequestOverlay":
        return RequestOverlay(owner_key=owner_key, hub_id=self.hub_id, models=self.models)

    def with_models(self, hub_id: Optional[str], models: Dict[str, OverlayModel]) -> "RequestOverlay":
        return RequestOverlay(owner_key=self.owner_key, hub_id=hub_id, models=models)


_EMPTY_OVERLAY = RequestOverlay()
_REQUEST_OVERLAY: ContextVar[RequestOverlay] = ContextVar("viz_request_overlay", default=_EMPTY_OVERLAY)


def current_overlay() -> RequestOverlay:
    """Return the active RequestOverlay (empty in local mode)."""
    return _REQUEST_OVERLAY.get()


def set_overlay(overlay: Optional[RequestOverlay]) -> Any:
    """Bind `overlay` to the current execution context and return the ContextVar reset token."""
    return _REQUEST_OVERLAY.set(overlay if overlay is not None else _EMPTY_OVERLAY)


def reset_overlay(token: Any) -> None:
    """Restore the previous RequestOverlay using the token returned by `set_overlay`."""
    if token is not None:
        _REQUEST_OVERLAY.reset(token)


@contextmanager
def request_overlay_scope(overlay: Optional[RequestOverlay]) -> Iterator[None]:
    """Bind `overlay` to the current context for the duration of the `with` block."""
    token = set_overlay(overlay)
    try:
        yield
    finally:
        reset_overlay(token)
