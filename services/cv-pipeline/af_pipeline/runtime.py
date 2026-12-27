"""Builds pipeline dependencies (DB, storage, stage implementations) from settings."""

from __future__ import annotations

from dataclasses import dataclass

from af_common.db import Database
from af_common.s3 import S3Client
from af_common.settings import Settings, get_settings
from af_pipeline.stages import StageImpl, registry
from af_pipeline.stages.proxy import FfmpegProxy
from af_pipeline.store import ArtifactStore, LocalStore, S3Store
from af_sports import sync_registry


@dataclass
class Runtime:
    settings: Settings
    db: Database
    store: ArtifactStore
    s3: S3Client
    impls: dict

    def stores_for_cleanup(self) -> list[ArtifactStore]:
        stores = [self.store]
        if not isinstance(self.store, S3Store):
            stores.append(S3Store(self.s3))
        return stores


def real_stages(s: Settings, s3: S3Client) -> tuple[StageImpl, ...]:
    if s.proxy_stage == "mock":
        return ()
    if s.video_probe == "mock":
        raise RuntimeError("AF_PROXY_STAGE=ffmpeg needs AF_VIDEO_PROBE=ffprobe: the mock probe accepts files that are not videos")
    return (FfmpegProxy(s3.presign_get),)


def build_runtime(settings: Settings | None = None) -> Runtime:
    s = settings or get_settings()
    db = Database.of(s)
    db.open()
    s3 = S3Client(s)
    s3.ensure_bucket()
    if s.artifact_root == "s3":
        store: ArtifactStore = S3Store(s3)
    else:
        store = LocalStore(s.artifact_root)
    with db.tx() as conn:
        sync_registry(conn)
    return Runtime(s, db, store, s3, registry(s.mock_stages, real_stages(s, s3)))
