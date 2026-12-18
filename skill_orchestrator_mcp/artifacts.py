"""
Artifact Store

Stores large tool outputs out-of-band (on disk) and returns lightweight handles.
This supports "progressive disclosure" and reduces context pressure for MCP clients.

Cleanup (``sweep``) removes only artifacts whose own TTL has passed and output
the server stored by itself (``generated``) that nobody has read for a long
time. Anything stored on purpose without a TTL is kept forever, and so is
every artifact written before the ``generated`` marker existed.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from . import fileio

DEFAULT_MAX_ARTIFACT_BYTES = 5 * 1024 * 1024  # 5 MiB
DEFAULT_CHUNK_BYTES = 10_000  # for tool responses
_META_SUFFIX = ".meta.json"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="wb",
        delete=False,
        dir=str(path.parent),
        prefix=path.name + ".",
        suffix=".tmp",
    ) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp_path = Path(tmp.name)
    fileio.replace_file(tmp_path, path)


def _atomic_write_json(path: Path, data: Any) -> None:
    fileio.atomic_write_json(path, data)


def _generate_artifact_id() -> str:
    # Keep IDs short to avoid noisy outputs.
    return uuid.uuid4().hex[:12]


@dataclass(frozen=True)
class ArtifactRef:
    artifact_id: str
    meta_path: Path
    data_path: Path

    @property
    def resource_uri(self) -> str:
        return f"artifact://{self.artifact_id}"


class ArtifactStore:
    def __init__(
        self,
        artifacts_dir: Path,
        *,
        max_artifact_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
    ) -> None:
        self._dir = artifacts_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._max_bytes = max_artifact_bytes
        self._lock = threading.Lock()

    def put_text(
        self,
        content: str,
        *,
        mime_type: str = "text/plain",
        name: Optional[str] = None,
        ttl_seconds: Optional[int] = None,
        generated: bool = False,
    ) -> ArtifactRef:
        """Store text. ``generated`` marks output nobody asked to keep (see ``sweep``)."""
        data = content.encode("utf-8", errors="replace")
        if len(data) > self._max_bytes:
            truncated = data[: self._max_bytes]
            note = (
                f"\n\n... [artifact truncated to {self._max_bytes} bytes; "
                f"{len(data) - self._max_bytes} bytes omitted]"
            ).encode("utf-8")
            data = truncated + note

        artifact_id = _generate_artifact_id()
        ref = self._ref(artifact_id)

        expires_at: Optional[str] = None
        if ttl_seconds is not None:
            expires_at = (_utc_now() + timedelta(seconds=int(ttl_seconds))).isoformat()

        meta = {
            "id": artifact_id,
            "created_at": _utc_now_iso(),
            "expires_at": expires_at,
            "mime_type": mime_type,
            "name": name,
            "size_bytes": len(data),
            "generated": generated,
        }

        with self._lock:
            _atomic_write_bytes(ref.data_path, data)
            _atomic_write_json(ref.meta_path, meta)

        return ref

    def get_meta(self, artifact_id: str) -> Optional[Dict[str, Any]]:
        meta = self._read_meta(artifact_id)
        if meta is None:
            return None
        if self._is_expired(meta):
            self.delete(artifact_id)
            return None
        try:
            os.utime(self._ref(artifact_id).meta_path)  # last use, for sweep()
        except OSError:
            pass
        return meta

    def sweep(self, *, max_unused_seconds: Optional[float], references: Iterable[Path] = ()) -> int:
        """Delete artifacts that are safe to delete; returns how many.

        Those are artifacts whose TTL has passed, and (unless
        ``max_unused_seconds`` is None) generated ones without a TTL that were
        not written or read for that long and whose ID appears in none of the
        ``references`` files. If one of those can't be read, no unused
        artifact is deleted.
        """
        removed = 0
        unused: List[str] = []
        for path in self._dir.glob(f"?*{_META_SUFFIX}"):
            artifact_id = path.name[: -len(_META_SUFFIX)]
            meta = self._read_meta(artifact_id)
            if meta is None:
                continue
            if self._is_expired(meta):
                removed += self.delete(artifact_id)
            elif (
                max_unused_seconds is not None
                and meta.get("generated") is True
                and not meta.get("expires_at")
                and self._unused_for(path) > max_unused_seconds
            ):
                unused.append(artifact_id)

        if unused and max_unused_seconds is not None:
            for reference in references:
                try:
                    text = reference.read_bytes()
                except OSError:
                    return removed
                unused = [a for a in unused if a.encode() not in text]
            for artifact_id in unused:
                # Look again: it may have been read while we were searching.
                if self._unused_for(self._ref(artifact_id).meta_path) > max_unused_seconds:
                    removed += self.delete(artifact_id)
        return removed

    def get_text_chunk(
        self,
        artifact_id: str,
        *,
        start: int = 0,
        limit: int = DEFAULT_CHUNK_BYTES,
    ) -> Optional[Dict[str, Any]]:
        meta = self.get_meta(artifact_id)
        if meta is None:
            return None

        ref = self._ref(artifact_id)
        if not ref.data_path.exists():
            return None

        start = max(0, int(start))
        limit = max(1, int(limit))

        with ref.data_path.open("rb") as f:
            f.seek(start)
            chunk = f.read(limit)
            next_start = start + len(chunk)

        try:
            text = chunk.decode("utf-8", errors="replace")
        except Exception:
            text = repr(chunk)

        size = int(meta.get("size_bytes", 0) or 0)
        done = next_start >= size

        return {
            "meta": meta,
            "start": start,
            "limit": limit,
            "next_start": None if done else next_start,
            "done": done,
            "chunk": text,
        }

    def delete(self, artifact_id: str) -> bool:
        ref = self._ref(artifact_id)
        removed_any = False
        with self._lock:
            for p in (ref.data_path, ref.meta_path):
                try:
                    if p.exists():
                        p.unlink()
                        removed_any = True
                except Exception:
                    continue
        return removed_any

    # ------------------------- internal -------------------------

    def _read_meta(self, artifact_id: str) -> Optional[Dict[str, Any]]:
        try:
            with self._ref(artifact_id).meta_path.open("r", encoding="utf-8") as f:
                meta = json.load(f)
        except Exception:
            return None
        return meta if isinstance(meta, dict) else None

    @staticmethod
    def _unused_for(meta_path: Path) -> float:
        """Seconds since the artifact was written or last read (0 if it is gone)."""
        try:
            return time.time() - meta_path.stat().st_mtime
        except OSError:
            return 0.0

    def _ref(self, artifact_id: str) -> ArtifactRef:
        safe_id = "".join(c for c in artifact_id if c.isalnum())[:64]
        return ArtifactRef(
            artifact_id=safe_id,
            meta_path=self._dir / f"{safe_id}.meta.json",
            data_path=self._dir / f"{safe_id}.data",
        )

    @staticmethod
    def _is_expired(meta: Dict[str, Any]) -> bool:
        expires_at = meta.get("expires_at")
        if not expires_at:
            return False
        try:
            exp = datetime.fromisoformat(str(expires_at))
        except Exception:
            return False
        if exp.tzinfo is None:
            # Treat naive timestamps (hand-edited/legacy meta) as UTC instead of
            # raising on a naive vs aware comparison.
            exp = exp.replace(tzinfo=timezone.utc)
        return _utc_now() >= exp


