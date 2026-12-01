"""Streaming VZB1 bundle extraction, strict Hubverse path allowlist, validation, and rate limiting."""

from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import struct
import socket
import threading
import time
from typing import Any, BinaryIO, Deque, Dict, List, Optional, Set, Tuple
import zlib

import polars as pl

from viz.core.cache_manager import NULL_VALUES
from viz.core.ingest import (
    CSV_SCHEMA_OVERRIDES,
    RESERVED_MODEL_IDS,
    SingleModelIncompatibleError,
    SingleModelTooLargeError,
    inspect_parquet_limits,
)
from viz.core.paths import inspect_local_hub, is_hub_dir
from viz.core.yaml_lite import MAX_METADATA_FILE_BYTES
from viz.remote.hubs import assess_compatibility
from viz.web.config import WebConfig

logger = logging.getLogger("viz.web.bundle")

VZB1_MAGIC = b"VZB1"
_MAX_PATH_LEN = 240
_CHUNK_SIZE = 65536
MAX_CONFIG_JSON_BYTES = 4 * 1024 * 1024
_SAFE_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_COMPACT_CSV_SCHEMA = {**CSV_SCHEMA_OVERRIDES, "horizon": pl.Int32, "value": pl.Float64}


class UploadTooLargeError(Exception):
    """Raised with HTTP 413 when an upload exceeds compressed, uncompressed, count, or quota limits."""


class UploadValidationError(Exception):
    """Raised with HTTP 400 when a bundle payload is malformed or attempts disallowed/unsafe paths."""


class UploadIncompatibleError(Exception):
    """Raised with HTTP 422 when an uploaded directory or model is not compatible with a Hubverse hub."""

    def __init__(self, message: str, *, suggested_hub: Optional[Dict[str, str]] = None):
        super().__init__(message)
        self.suggested_hub = suggested_hub


class UploadConflictError(Exception):
    """Raised with HTTP 409 when a single-model upload conflicts with an existing model ID."""


class UploadTimeoutError(UploadValidationError):
    """Raised with HTTP 408 when an upload body arrives too slowly (wall-clock deadline exceeded)."""


class RateLimitExceededError(Exception):
    """Raised with HTTP 429 when an IP exceeds upload frequency/storage limits or server concurrency is saturated."""


class StorageBudgetExceededError(Exception):
    """Raised with HTTP 507 when server ephemeral scratch or global persistent storage is full."""


@dataclass(frozen=True)
class BundleStats:
    compressed_bytes: int
    uncompressed_bytes: int
    extracted_bytes: int
    file_count: int


def _normalize_safe_relpath(raw_path: Any, *, max_depth: int) -> Optional[List[str]]:
    """Validate common path safety invariants and split into normalized segments."""
    if not isinstance(raw_path, str):
        return None
    if "\x00" in raw_path or "\\" in raw_path or ":" in raw_path:
        return None
    clean = raw_path.strip()
    if not clean or clean.startswith("/") or clean.endswith("/") or len(clean) > _MAX_PATH_LEN:
        return None
    if any(ord(c) < 32 for c in clean):
        return None

    parts = clean.split("/")
    if not parts or len(parts) > max_depth:
        return None
    for seg in parts:
        if not seg or seg in (".", "..") or seg.startswith(".") or not _SAFE_SEG_RE.match(seg):
            return None
    return parts


def validate_hubverse_relpath(raw_path: Any) -> Optional[str]:
    """
    Validate and normalize a candidate relative path inside a Hubverse hub folder.

    Returns a normalized POSIX relative path (e.g. `model-output/Team-Mod/2025-11-01-Team-Mod.parquet`)
    or `None` if the path contains traversal, unsafe characters, hidden files, symlinks/drives, or lies
    outside the strict Hubverse file allowlist.
    """
    parts = _normalize_safe_relpath(raw_path, max_depth=5)
    if parts is None:
        return None

    norm = "/".join(parts)
    top = parts[0]
    ext = Path(parts[-1]).suffix.lower()

    if top == "hub-config":
        return norm if len(parts) == 2 and ext == ".json" else None
    if top == "model-metadata":
        return norm if len(parts) == 2 and ext in (".yml", ".yaml", ".json") else None
    if top in ("model-output", "local-output"):
        if len(parts) != 3 or parts[1].lower() in RESERVED_MODEL_IDS:
            return None
        return norm if ext in (".parquet", ".csv") else None
    if top == "target-data":
        return norm if len(parts) in (2, 3) and ext in (".parquet", ".csv") else None
    if top == "auxiliary-data":
        return norm if len(parts) in (2, 3, 4) and ext in (".csv", ".json", ".parquet") else None

    return None


def validate_model_upload_relpath(raw_path: Any) -> Optional[str]:
    """
    Validate and normalize a candidate relative path inside a single-model upload bundle.

    Allowed:
      - `forecasts/<subpath>` (2–4 segments) ending in `.parquet`, `.csv`, or `.csv.gz`
      - `metadata.yml`, `metadata.yaml`, or `metadata.json` (1 segment)
    """
    parts = _normalize_safe_relpath(raw_path, max_depth=4)
    if parts is None:
        return None

    norm = "/".join(parts)
    if len(parts) == 1:
        ext = Path(parts[0]).suffix.lower()
        return norm if parts[0].lower().startswith("metadata.") and ext in (".yml", ".yaml", ".json") else None

    if parts[0] == "forecasts" and 2 <= len(parts) <= 4:
        low_name = parts[-1].lower()
        if low_name.endswith(".parquet") or low_name.endswith(".csv") or low_name.endswith(".csv.gz"):
            return norm

    return None


class _BoundedDecompressStream:
    """Buffered streaming reader enforcing compressed and uncompressed byte limits chunk-by-chunk."""

    def __init__(
        self,
        rfile: BinaryIO,
        content_length: int,
        *,
        is_gzip: bool,
        max_compressed: int,
        max_uncompressed: int,
        deadline: Optional[float] = None,
        sock: Any = None,
    ):
        self._rfile = rfile
        self._deadline = deadline
        self._sock = sock
        self._remaining = content_length
        self._is_gzip = is_gzip
        self._max_compressed = max_compressed
        self._max_uncompressed = max_uncompressed
        self._decomp = zlib.decompressobj(16 + zlib.MAX_WBITS) if is_gzip else None
        self._buf = bytearray()
        self._pos = 0
        self.compressed_bytes = 0
        self.uncompressed_bytes = 0
        self._eof = False

    def _read_with_deadline(self, n: int) -> bytes:
        """Read from the socket, failing once the upload's overall wall-clock deadline has passed."""
        if self._deadline is not None:
            left = self._deadline - time.monotonic()
            if left <= 0:
                raise UploadTimeoutError("Upload timed out: the request body arrived too slowly")
            if self._sock is not None:
                try:
                    self._sock.settimeout(max(0.1, min(60.0, left)))
                except OSError:
                    pass
        try:
            if hasattr(self._rfile, "read1"):
                return self._rfile.read1(n)
            return self._rfile.read(n)
        except (TimeoutError, socket.timeout) as exc:
            raise UploadTimeoutError("Upload timed out: the request body arrived too slowly") from exc

    def _fill(self) -> bool:
        if self._pos >= len(self._buf):
            self._buf.clear()
            self._pos = 0
        elif self._pos > _CHUNK_SIZE:
            del self._buf[:self._pos]
            self._pos = 0

        if self._eof:
            return False

        while True:
            if self._decomp is not None and self._decomp.unconsumed_tail:
                cap = min(262144, max(1, (self._max_uncompressed - self.uncompressed_bytes) + 1))
                try:
                    out = self._decomp.decompress(self._decomp.unconsumed_tail, max_length=cap)
                except zlib.error as exc:
                    raise UploadValidationError("Invalid gzip upload stream") from exc
                if out:
                    self._account_uncompressed(len(out))
                    self._buf.extend(out)
                    return True

            if self._remaining <= 0:
                if self._decomp is not None:
                    cap = min(262144, max(1, (self._max_uncompressed - self.uncompressed_bytes) + 1))
                    try:
                        tail = self._decomp.flush(cap)
                    except zlib.error as exc:
                        raise UploadValidationError("Corrupt gzip upload stream") from exc
                    if tail:
                        self._account_uncompressed(len(tail))
                        self._buf.extend(tail)
                self._eof = True
                return len(self._buf) > self._pos

            chunk = self._read_with_deadline(min(_CHUNK_SIZE, self._remaining))
            if not chunk:
                raise UploadValidationError("Unexpected end of upload stream")
            self._remaining -= len(chunk)
            self.compressed_bytes += len(chunk)
            if self.compressed_bytes > self._max_compressed:
                raise UploadTooLargeError(
                    f"Compressed upload exceeds {self._max_compressed // (1024 * 1024)} MB limit"
                )

            if self._decomp is not None:
                cap = min(262144, max(1, (self._max_uncompressed - self.uncompressed_bytes) + 1))
                try:
                    out = self._decomp.decompress(chunk, max_length=cap)
                except zlib.error as exc:
                    raise UploadValidationError("Invalid gzip upload stream") from exc
                if out:
                    self._account_uncompressed(len(out))
                    self._buf.extend(out)
                    return True
                continue

            self._account_uncompressed(len(chunk))
            self._buf.extend(chunk)
            return True

    def _account_uncompressed(self, n: int) -> None:
        self.uncompressed_bytes += n
        if self.uncompressed_bytes > self._max_uncompressed:
            raise UploadTooLargeError(
                f"Uncompressed upload exceeds {self._max_uncompressed // (1024 * 1024)} MB limit"
            )

    def read_exact(self, n: int) -> bytes:
        """Read exactly `n` decompressed bytes or raise UploadValidationError."""
        out = bytearray()
        while len(out) < n:
            avail = len(self._buf) - self._pos
            if avail <= 0:
                if not self._fill():
                    raise UploadValidationError("Truncated VZB1 bundle stream")
                avail = len(self._buf) - self._pos
            take = min(n - len(out), avail)
            out.extend(self._buf[self._pos:self._pos + take])
            self._pos += take
        return bytes(out)

    def copy_exact_to(self, n: int, fd: int) -> None:
        """Stream `n` decompressed bytes directly into an open file descriptor without full buffering."""
        left = n
        while left > 0:
            avail = len(self._buf) - self._pos
            if avail <= 0:
                if not self._fill():
                    raise UploadValidationError("Truncated VZB1 file payload")
                avail = len(self._buf) - self._pos
            take = min(left, avail)
            chunk = self._buf[self._pos:self._pos + take]
            written = 0
            while written < len(chunk):
                written += os.write(fd, chunk[written:] if written else chunk)
            self._pos += take
            left -= take

    def drain_eof_check(self) -> None:
        """Consume any remaining gzip trailer bytes and verify no unexpected trailing VZB1 data exists."""
        while not self._eof:
            self._fill()
        if len(self._buf) > self._pos:
            raise UploadValidationError("Unexpected trailing data after VZB1 terminator")


def _safe_write_dest(dest_root: Path, rel_posix: str) -> Path:
    parts = rel_posix.split("/")
    cur = dest_root
    for folder in parts[:-1]:
        cur = cur / folder
        if cur.is_symlink():
            raise UploadValidationError("Symlinks are not permitted")
        cur.mkdir(mode=0o700, exist_ok=True)
    target = (dest_root / rel_posix).resolve()
    if dest_root not in target.parents:
        raise UploadValidationError("Resolved path escaped staging root")
    return target


def extract_vzb1_stream(
    rfile: BinaryIO,
    content_length: int,
    dest_dir: Path,
    cfg: WebConfig,
    *,
    is_gzip: bool = True,
    sock: Any = None,
    path_validator: Any = validate_hubverse_relpath,
    metadata_prefixes: Tuple[str, ...] = ("model-metadata/",),
) -> BundleStats:
    """
    Stream-parse a VZB1 archive (optionally gzipped) directly to `dest_dir` with strict security caps.

    Wire format (little-endian):
      `b"VZB1"` + N × (`uint32 path_len`, `UTF-8 path`, `uint64 file_len`, `file_len bytes`) + `uint32(0)`
    """
    if content_length <= 0:
        raise UploadValidationError("Empty upload body")
    if content_length > cfg.max_compressed_bytes:
        raise UploadTooLargeError(
            f"Upload size ({content_length // (1024 * 1024)} MB) exceeds {cfg.max_compressed_bytes // (1024 * 1024)} MB limit"
        )

    dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest_root = dest_dir.resolve()
    # Whole-body deadline: at least 2 minutes, otherwise sized for the minimum accepted throughput, so a
    # client trickling bytes cannot hold one of the few upload slots indefinitely.
    min_rate = max(1, int(getattr(cfg, "upload_min_bytes_per_sec", 128 * 1024)))
    deadline = time.monotonic() + max(120.0, content_length / float(min_rate))
    stream = _BoundedDecompressStream(
        rfile,
        content_length,
        is_gzip=is_gzip,
        max_compressed=cfg.max_compressed_bytes,
        max_uncompressed=cfg.max_uncompressed_bytes,
        deadline=deadline,
        sock=sock,
    )

    magic = stream.read_exact(4)
    if magic != VZB1_MAGIC:
        raise UploadValidationError("Invalid upload bundle format (expected VZB1 stream)")

    seen_paths: Set[str] = set()
    extracted_bytes = 0
    file_count = 0
    o_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        o_flags |= os.O_NOFOLLOW

    while True:
        path_len = struct.unpack("<I", stream.read_exact(4))[0]
        if path_len == 0:
            break
        if path_len > _MAX_PATH_LEN:
            raise UploadValidationError("Archive member path too long")

        file_count += 1
        if file_count > cfg.max_files:
            raise UploadTooLargeError(f"Upload exceeds {cfg.max_files} file limit")

        raw_path_bytes = stream.read_exact(path_len)
        try:
            raw_path = raw_path_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise UploadValidationError("Archive member path is not valid UTF-8") from exc

        rel = path_validator(raw_path)
        if rel is None:
            raise UploadValidationError(f"Disallowed file path in hub bundle: '{raw_path}'")
        if rel in seen_paths:
            raise UploadValidationError(f"Duplicate file path in hub bundle: '{rel}'")
        seen_paths.add(rel)

        file_len = struct.unpack("<Q", stream.read_exact(8))[0]
        if any(rel.startswith(p) for p in metadata_prefixes) and file_len > MAX_METADATA_FILE_BYTES:
            raise UploadTooLargeError(
                f"Model metadata file '{rel}' exceeds {MAX_METADATA_FILE_BYTES // 1024} KB limit"
            )
        if rel.startswith("hub-config/") and rel.lower().endswith(".json") and file_len > MAX_CONFIG_JSON_BYTES:
            raise UploadTooLargeError(
                f"Hub config file '{rel}' exceeds {MAX_CONFIG_JSON_BYTES // (1024 * 1024)} MB limit"
            )
        if file_len > cfg.max_uncompressed_bytes or (extracted_bytes + file_len) > cfg.max_uncompressed_bytes:
            raise UploadTooLargeError(
                f"Extracted upload size exceeds {cfg.max_uncompressed_bytes // (1024 * 1024)} MB limit"
            )

        target = _safe_write_dest(dest_root, rel)
        fd = os.open(target, o_flags, 0o600)
        try:
            stream.copy_exact_to(file_len, fd)
        finally:
            os.close(fd)
        extracted_bytes += file_len

    stream.drain_eof_check()
    return BundleStats(
        compressed_bytes=stream.compressed_bytes,
        uncompressed_bytes=stream.uncompressed_bytes,
        extracted_bytes=extracted_bytes,
        file_count=file_count,
    )


def extract_model_vzb1_stream(
    rfile: BinaryIO,
    content_length: int,
    dest_dir: Path,
    cfg: WebConfig,
    *,
    is_gzip: bool = True,
    sock: Any = None,
) -> BundleStats:
    """Stream-parse a single-model VZB1 bundle (forecasts + optional metadata file)."""
    return extract_vzb1_stream(
        rfile,
        content_length,
        dest_dir,
        cfg,
        is_gzip=is_gzip,
        sock=sock,
        path_validator=validate_model_upload_relpath,
        metadata_prefixes=("metadata.",),
    )


def _probe_readable_table(path: Path) -> None:
    ext = path.suffix.lower()
    if ext == ".parquet":
        try:
            inspect_parquet_limits(path)
        except SingleModelTooLargeError as exc:
            raise UploadTooLargeError(str(exc)) from exc
        except SingleModelIncompatibleError as exc:
            raise UploadIncompatibleError(str(exc)) from exc
        pl.scan_parquet(path).limit(1).collect()
    elif ext == ".csv":
        pl.scan_csv(path, infer_schema_length=0, null_values=NULL_VALUES).limit(2).collect()


def validate_extracted_hub(staging_dir: Path) -> Dict[str, Any]:
    """Verify the uploaded directory is a readable, compatible Hubverse hub."""
    if not is_hub_dir(staging_dir):
        raise UploadIncompatibleError(
            "Selected folder is not a Hubverse hub (expected hub-config/tasks.json, model-output/, or target-data/)."
        )

    forecast_files = []
    for sub in ("model-output", "local-output"):
        d = staging_dir / sub
        if d.is_dir():
            forecast_files.extend(
                p for p in d.rglob("*")
                if p.is_file() and p.suffix.lower() in (".parquet", ".csv")
            )
    truth_dir = staging_dir / "target-data"
    truth_files = (
        [p for p in truth_dir.rglob("*") if p.is_file() and p.suffix.lower() in (".parquet", ".csv")]
        if truth_dir.is_dir() else []
    )
    if not forecast_files:
        raise UploadIncompatibleError(
            "Hub folder contains no forecast tables under model-output/ or local-output/."
        )

    tasks_file = staging_dir / "hub-config" / "tasks.json"
    if tasks_file.is_file():
        if tasks_file.stat().st_size > MAX_CONFIG_JSON_BYTES:
            raise UploadTooLargeError("hub-config/tasks.json exceeds size limit")
        admin_file = staging_dir / "hub-config" / "admin.json"
        try:
            tasks = json.loads(tasks_file.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.debug("Invalid tasks.json in uploaded hub: %s", exc)
            raise UploadIncompatibleError("Unreadable or invalid hub-config/tasks.json") from exc
        if not isinstance(tasks, dict):
            raise UploadIncompatibleError("hub-config/tasks.json must contain a JSON object")
        admin: Dict[str, Any] = {}
        if admin_file.is_file():
            if admin_file.stat().st_size > MAX_CONFIG_JSON_BYTES:
                raise UploadTooLargeError("hub-config/admin.json exceeds size limit")
            try:
                loaded_admin = json.loads(admin_file.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.debug("Invalid admin.json in uploaded hub: %s", exc)
                raise UploadIncompatibleError("Unreadable or invalid hub-config/admin.json") from exc
            if not isinstance(loaded_admin, dict):
                raise UploadIncompatibleError("hub-config/admin.json must contain a JSON object")
            admin = loaded_admin
        try:
            compat = assess_compatibility(admin, tasks)
        except Exception as exc:
            logger.debug("Incompatible schema in uploaded hub: %s", exc)
            raise UploadIncompatibleError("Malformed hub-config/tasks.json structure") from exc
        if not compat.get("supported"):
            raise UploadIncompatibleError(str(compat.get("reason") or "Hub schema is not compatible with viz."))

    # Check Parquet footer/schema limits on every uploaded Parquet file before indexing
    for pq_file in Path(staging_dir).rglob("*.parquet"):
        if pq_file.is_file():
            try:
                inspect_parquet_limits(pq_file)
            except SingleModelTooLargeError as exc:
                raise UploadTooLargeError(str(exc)) from exc
            except SingleModelIncompatibleError as exc:
                raise UploadIncompatibleError(str(exc)) from exc

    # Spot-check up to 3 data files so corrupt payloads fail cleanly on upload
    for sample_file in (forecast_files[:2] + truth_files[:1]):
        try:
            _probe_readable_table(sample_file)
        except (UploadTooLargeError, UploadIncompatibleError):
            raise
        except Exception as exc:
            logger.debug("Table probe failed for %s: %s", sample_file, exc)
            raise UploadIncompatibleError(
                f"Could not read Hubverse table '{sample_file.relative_to(staging_dir)}'"
            ) from exc

    try:
        info = inspect_local_hub(staging_dir)
    except Exception as exc:
        logger.debug("Hub indexing failed for uploaded staging dir: %s", exc)
        raise UploadIncompatibleError("Uploaded directory could not be indexed as a Hubverse hub.") from exc
    if not info.get("valid"):
        raise UploadIncompatibleError("Uploaded directory could not be indexed as a Hubverse hub.")
    return info


def compact_uploaded_csvs(staging_dir: Path) -> int:
    """
    Stream-convert uploaded Hubverse CSV forecast files under model-output/ and local-output/ into
    zstd-compressed Parquet files and remove the raw CSVs so disk/quota overhead is ~15x smaller.
    Returns the final byte footprint of `staging_dir`.
    """
    root = Path(staging_dir).resolve()
    csv_files: list[Path] = []
    for sub in ("model-output", "local-output"):
        d = root / sub
        if d.is_dir():
            csv_files.extend(
                p for p in d.rglob("*")
                if p.is_file()
                and p.suffix.lower() == ".csv"
                and not p.name.startswith(".")
                and not p.with_suffix(".parquet").exists()
            )

    def _convert(csv_path: Path) -> None:
        dest_pq = csv_path.with_suffix(".parquet")
        tmp_pq = csv_path.with_name(f".{csv_path.stem}.tmp.{os.getpid()}.{threading.get_ident()}.parquet")
        try:
            try:
                pl.scan_csv(
                    csv_path,
                    schema_overrides=_COMPACT_CSV_SCHEMA,
                    null_values=NULL_VALUES,
                    ignore_errors=False,
                ).sink_parquet(tmp_pq, compression="zstd")
            except Exception:
                pl.scan_csv(
                    csv_path,
                    infer_schema_length=0,
                    null_values=NULL_VALUES,
                ).sink_parquet(tmp_pq, compression="zstd")
            os.replace(tmp_pq, dest_pq)
            try:
                os.chmod(dest_pq, 0o600)
            except OSError:
                pass
            csv_path.unlink(missing_ok=True)
        except Exception as exc:
            logger.debug("Skipping CSV->Parquet compaction for %s: %s", csv_path, exc)
        finally:
            tmp_pq.unlink(missing_ok=True)

    if csv_files:
        max_workers = min(2, len(csv_files))
        if max_workers <= 1:
            for p in csv_files:
                _convert(p)
        else:
            with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="viz-compact") as pool:
                list(pool.map(_convert, csv_files))

    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())


class SlidingWindowLimiter:
    """Thread-safe per-key sliding-window rate limiter."""

    def __init__(self, rate_per_window: int, window_seconds: float = 60.0):
        self._rate = max(1, int(rate_per_window))
        self._window = max(1.0, float(window_seconds))
        self._lock = threading.Lock()
        self._hits: Dict[str, Deque[float]] = {}
        self._last_prune = 0.0

    def _prune_stale_unlocked(self, cutoff: float, ts: float) -> None:
        if len(self._hits) <= 256 and abs(ts - self._last_prune) < self._window:
            return
        self._last_prune = ts
        stale_keys: List[str] = []
        for ip_key, q in self._hits.items():
            while q and q[0] <= cutoff:
                q.popleft()
            if not q:
                stale_keys.append(ip_key)
        for ip_key in stale_keys:
            del self._hits[ip_key]

    def check_and_record(self, key: str, *, now: Optional[float] = None) -> bool:
        """Record a hit if below the limit and return True; return False when rate-limited."""
        ts = time.time() if now is None else float(now)
        cutoff = ts - self._window
        norm_key = (key or "unknown").strip() or "unknown"
        with self._lock:
            self._prune_stale_unlocked(cutoff, ts)
            q = self._hits.setdefault(norm_key, deque())
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self._rate:
                if not q:
                    self._hits.pop(norm_key, None)
                return False
            q.append(ts)
            return True

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()


class UploadRateLimiter:
    """Thread-safe per-IP sliding window rate limiter + global concurrency cap for uploads."""

    def __init__(self, rate_per_min: int, max_concurrent: int):
        self._window = SlidingWindowLimiter(rate_per_min, window_seconds=60.0)
        self._sem = threading.Semaphore(max(1, int(max_concurrent)))

    def acquire(self, client_ip: str, *, now: Optional[float] = None) -> None:
        """Reserve an upload slot or raise RateLimitExceededError."""
        if not self._sem.acquire(blocking=False):
            raise RateLimitExceededError("Server is busy processing other hub uploads; please retry shortly.")
        if not self._window.check_and_record(client_ip, now=now):
            self._sem.release()
            raise RateLimitExceededError("Too many uploads from your address; please wait a minute and try again.")

    def release(self) -> None:
        """Release the global upload concurrency slot."""
        self._sem.release()
