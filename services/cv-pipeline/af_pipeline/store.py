"""Artifact storage for stages.

Rules (see the architecture docs):
  * each stage attempt writes under **its own** prefix ``runs/{run_id}/{stage}/a{attempt}/``;
    S3 has no atomic rename, so the commit point is the CAS in the DB, not a marker;
  * ``manifest.json`` holds the file hashes, ``_SUCCESS`` is written last (an informational marker);
  * ``output_hash`` depends only on file contents, not on the attempt or the time:
    the same result gives the same hash, so downstream stage caches hit.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Protocol

from botocore.exceptions import ClientError

from af_common.hashing import canonical_json, sha256_bytes, sha256_file, stable_hash
from af_common.s3 import S3Client

MANIFEST = "manifest.json"
SUCCESS = "_SUCCESS"


class ArtifactStore(Protocol):
    def put(self, key: str, data: bytes) -> None: ...
    def put_file(self, key: str, path: Path) -> None: ...
    def get(self, key: str) -> bytes: ...
    def get_file(self, key: str, path: Path) -> None: ...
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
        self._write(key, lambda f: f.write(data))

    def put_file(self, key: str, path: Path) -> None:
        with path.open("rb") as src:
            self._write(key, lambda f: shutil.copyfileobj(src, f, 1 << 20))

    def get_file(self, key: str, path: Path) -> None:
        shutil.copyfile(self._path(key), path)

    def _write(self, key: str, fill: Callable) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                fill(f)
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

    def put_file(self, key: str, path: Path) -> None:
        self.c.put_file(key, str(path))

    def get_file(self, key: str, path: Path) -> None:
        self.c.get_file(key, str(path))

    def get(self, key: str) -> bytes:
        return self.c.get_bytes(key)

    def exists(self, key: str) -> bool:
        return self.c.head(key) is not None

    def list(self, prefix: str) -> list[str]:
        return self.c.list_keys(prefix)

    def delete_prefix(self, prefix: str) -> int:
        return self.c.delete_prefix(prefix if prefix.endswith("/") else prefix + "/")


def is_missing(e: BaseException) -> bool:
    """The object is not in the storage. This is not an outage: the file is gone, so the stage is computed again or the
    run fails with a reason. Retrying the read would only get the same answer."""
    if isinstance(e, FileNotFoundError):
        return True
    return isinstance(e, ClientError) and e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404", "NotFound")


def attempt_prefix(run_id: str, stage: str, attempt: int) -> str:
    return f"runs/{run_id}/{stage}/a{attempt}/"


def commit_files(
    store: ArtifactStore,
    prefix: str,
    files: Mapping[str, bytes | Path],
    *,
    meta: dict | None = None,
) -> str:
    """Write the attempt's files and return ``output_hash`` (depends only on the content)."""
    hashes = {name: sha256_file(data) if isinstance(data, Path) else sha256_bytes(data)
              for name, data in sorted(files.items())}
    for name, data in files.items():
        if isinstance(data, Path):
            store.put_file(prefix + name, data)
        else:
            store.put(prefix + name, data)
    manifest = {"files": hashes, "meta": meta or {}}
    store.put(prefix + MANIFEST, canonical_json(manifest))
    store.put(prefix + SUCCESS, b"")
    return stable_hash({"files": hashes})


def read_manifest(store: ArtifactStore, prefix: str) -> dict:
    return json.loads(store.get(prefix + MANIFEST))


class LazyFiles(Mapping[str, bytes]):
    """Files of a stage as ``name -> content``, read one at a time when asked for."""

    def __init__(self, names: list[str], read: Callable[[str], bytes]) -> None:
        self._names, self._read = sorted(names), read

    def __getitem__(self, name: str) -> bytes:
        if name not in self._names:
            raise KeyError(name)
        return self._read(name)

    def __iter__(self) -> Iterator[str]:
        return iter(self._names)

    def __len__(self) -> int:
        return len(self._names)


def result_files(files: Mapping[str, bytes | Path]) -> LazyFiles:
    def read(name: str) -> bytes:
        data = files[name]
        return data.read_bytes() if isinstance(data, Path) else data

    return LazyFiles(list(files), read)


def stored_files(store: ArtifactStore, prefix: str) -> LazyFiles:
    """Files of a committed attempt, by its manifest: used to replay DB rows on a cache hit."""
    return LazyFiles(list(read_manifest(store, prefix)["files"]), lambda name: store.get(prefix + name))
