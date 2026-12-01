"""Shared atomic filesystem helpers and unified two-tier storage quota accounting for web uploads."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Dict, Optional

from viz.web.config import WebConfig

TOUCH_INTERVAL_SECONDS = 60.0


def utcnow_iso(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(time.time() if ts is None else ts, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def dir_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for root, _, files in os.walk(path):
        for fn in files:
            try:
                total += (Path(root) / fn).stat().st_size
            except OSError:
                pass
    return total


def read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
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


def prune_empty_parents(start_dir: Path, stop_root: Path) -> None:
    """Walk upwards from `start_dir` removing empty directories strictly below `stop_root`."""
    cur = start_dir
    bound = stop_root.resolve()
    while True:
        try:
            resolved = cur.resolve()
        except OSError:
            break
        if resolved == bound or bound not in resolved.parents:
            break
        try:
            if resolved.is_dir() and not any(resolved.iterdir()):
                resolved.rmdir()
            else:
                break
        except OSError:
            break
        cur = resolved.parent


class TieredQuotaPool:
    """
    Single-lock quota pool spanning both private uploaded hubs (`ephem/`, `users/`)
    and single-model overlays (`ephem_models/`, `user_models/`).
    """

    def __init__(self, data_dir: Path, cfg: WebConfig):
        self.data_dir = Path(data_dir).resolve()
        self.cfg = cfg
        self.lock = threading.RLock()
        self.hub_ephem_root = (cfg.scratch_dir / "ephem").resolve()
        self.hub_users_root = (self.data_dir / "users").resolve()
        self.model_ephem_root = (cfg.scratch_dir / "ephem_models").resolve()
        self.model_users_root = (self.data_dir / "user_models").resolve()

    def total_persistent_bytes(self) -> int:
        total = 0
        if self.hub_users_root.is_dir():
            total += dir_bytes(self.hub_users_root)
        if self.model_users_root.is_dir():
            total += dir_bytes(self.model_users_root)
        return total

    def user_persistent_bytes(self, user_hash: str) -> int:
        if not user_hash:
            return 0
        total = 0
        for root in (self.hub_users_root, self.model_users_root):
            u_dir = (root / user_hash).resolve()
            if root in u_dir.parents and u_dir.is_dir():
                total += dir_bytes(u_dir)
        return total

    def total_ephem_bytes(self) -> int:
        total = 0
        if self.hub_ephem_root.is_dir():
            total += dir_bytes(self.hub_ephem_root)
        if self.model_ephem_root.is_dir():
            total += dir_bytes(self.model_ephem_root)
        return total

    def ephem_ip_bytes(self, ip_hash: str, *, exclude_hub_dirs: Optional[set] = None) -> int:
        if not ip_hash:
            return 0
        excluded = exclude_hub_dirs or set()
        total = 0
        if self.hub_ephem_root.is_dir():
            for sess_dir in self.hub_ephem_root.iterdir():
                if not sess_dir.is_dir():
                    continue
                for ws_dir in sess_dir.iterdir():
                    if ws_dir.is_dir() and ws_dir not in excluded:
                        meta = read_json(ws_dir / "meta.json") or {}
                        if meta.get("client_ip_hash") == ip_hash:
                            total += dir_bytes(ws_dir)
        if self.model_ephem_root.is_dir():
            for sess_dir in self.model_ephem_root.iterdir():
                if not sess_dir.is_dir():
                    continue
                for hub_dir in sess_dir.iterdir():
                    if not hub_dir.is_dir():
                        continue
                    for m_dir in hub_dir.iterdir():
                        if m_dir.is_dir():
                            meta = read_json(m_dir / "meta.json") or {}
                            if meta.get("client_ip_hash") == ip_hash:
                                total += dir_bytes(m_dir)
        return total
