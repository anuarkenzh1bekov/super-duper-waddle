"""Artifact storage for stages.

Rules (see the architecture docs):
  * each stage attempt writes under **its own** prefix ``runs/{run_id}/{stage}/a{attempt}/``;
    S3 has no atomic rename, so the commit point is the CAS in the DB, not a marker;
  * ``manifest.json`` holds the file hashes, ``_SUCCESS`` is written last (an informational marker);
  * ``output_hash`` depends only on file contents, not on the attempt or the time:
    the same result gives the same hash, so downstream stage caches hit.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Protocol

from af_common.hashing import canonical_json, sha256_bytes, stable_hash
from af_common.s3 import S3Client

MANIFEST = "manifest.json"
SUCCESS = "_SUCCESS"


class ArtifactStore(Protocol):
    def put(self, key: str, data: bytes) -> None: ...
    def get(self, key: str) -> bytes: ...
    def exists(self, key: str) -> bool: ...
    def list(self, prefix: str) -> list[str]: ...
    def delete_prefix(self, prefix: str) -> int: ...


class LocalStore:
    """File storage for development and tests; writes are atomic (tmp + replace)."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        p = (self.root / key).resolve()
        if self.root.resolve() not in p.parents and p != self.root.resolve():
            raise ValueError(f"key escapes store root: {key}")
        return p

    def put(self, key: str, data: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def list(self, prefix: str) -> list[str]:
        base = self._path(prefix.rstrip("/"))
        if not base.exists():
            return []
        return sorted(
            str(p.relative_to(self.root)).replace(os.sep, "/")
            for p in base.rglob("*")
            if p.is_file() and not p.name.startswith(".tmp-")
        )

    def delete_prefix(self, prefix: str) -> int:
        keys = self.list(prefix)
        for k in keys:
            self._path(k).unlink()
        return len(keys)


class S3Store:
    def __init__(self, client: S3Client) -> None:
        self.c = client

    def put(self, key: str, data: bytes) -> None:
        self.c.put_bytes(key, data)

    def get(self, key: str) -> bytes:
        return self.c.get_bytes(key)

    def exists(self, key: str) -> bool:
        return self.c.head(key) is not None

    def list(self, prefix: str) -> list[str]:
        return self.c.list_keys(prefix)

    def delete_prefix(self, prefix: str) -> int:
        return self.c.delete_prefix(prefix if prefix.endswith("/") else prefix + "/")


def attempt_prefix(run_id: str, stage: str, attempt: int) -> str:
    return f"runs/{run_id}/{stage}/a{attempt}/"


def commit_files(
    store: ArtifactStore,
    prefix: str,
    files: dict[str, bytes],
    *,
    meta: dict | None = None,
) -> str:
    """Write the attempt's files and return ``output_hash`` (depends only on the content)."""
    hashes = {name: sha256_bytes(data) for name, data in sorted(files.items())}
    for name, data in files.items():
        store.put(prefix + name, data)
    manifest = {"files": hashes, "meta": meta or {}}
    store.put(prefix + MANIFEST, canonical_json(manifest))
    store.put(prefix + SUCCESS, b"")
    return stable_hash({"files": hashes})


def read_manifest(store: ArtifactStore, prefix: str) -> dict:
    import json

    return json.loads(store.get(prefix + MANIFEST))
