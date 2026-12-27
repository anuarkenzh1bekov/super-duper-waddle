"""S3 wrapper (MinIO). Video uploads go straight from the browser via presigned multipart,
everything else (artifacts, clips) is read and written by the services."""

from __future__ import annotations

import logging
from pathlib import PurePosixPath
from typing import Any

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from botocore.credentials import Credentials
from botocore.exceptions import ClientError

from af_common.settings import Settings

log = logging.getLogger("af.s3")
JOIN_SECONDS = 600
# the site sends "nosniff", so the stored type is what the browser believes
CONTENT_TYPES = {".mp4": "video/mp4", ".json": "application/json", ".jpg": "image/jpeg", ".png": "image/png"}


def content_type_of(key: str) -> str:
    return CONTENT_TYPES.get(PurePosixPath(key).suffix.lower(), "application/octet-stream")


class StorageError(Exception):
    """The store answered, but did not do what was asked."""


class S3Client:
    def __init__(self, settings: Settings) -> None:
        self.bucket = settings.s3_bucket
        cfg = Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            # a storage that hangs must not hold the scheduler (and the watchdog in it) for minutes
            connect_timeout=5, read_timeout=30, retries={"total_max_attempts": 3, "mode": "standard"},
        )
        common: dict[str, Any] = dict(
            region_name=settings.s3_region,
            aws_access_key_id=settings.s3_access_key or None,
            aws_secret_access_key=settings.s3_secret_key or None,
            config=cfg,
        )
        self._c = boto3.client("s3", endpoint_url=settings.s3_endpoint_url, **common)
        # Joining the parts of a large video can take minutes before the first byte of the answer. One try only: a second
        # one would start while the first is still joining, and the caller holds the upload for a limited time.
        self._slow = boto3.client("s3", endpoint_url=settings.s3_endpoint_url, **{
            **common, "config": cfg.merge(Config(read_timeout=JOIN_SECONDS, retries={"total_max_attempts": 1}))})
        # presigned URLs must point at an address the client can reach
        self._presign = boto3.client(
            "s3",
            endpoint_url=settings.s3_presign_endpoint_url or settings.s3_endpoint_url,
            **common,
        )
        self.presign_ttl = settings.presign_ttl_seconds
        self._region = settings.s3_region
        self._endpoint = (settings.s3_endpoint_url or "").rstrip("/")
        self._creds = Credentials(settings.s3_access_key, settings.s3_secret_key)

    # --- bucket ---
    def ensure_bucket(self) -> None:
        """Check the bucket at start. A missing one is created, which works in development and tests only: in production
        the services have no right to it, there minio-init does it, and a missing bucket means that it did not run."""
        try:
            self._c.head_bucket(Bucket=self.bucket)
        except ClientError as e:
            if e.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise StorageError(f"no access to the bucket {self.bucket!r}: check AF_S3_ACCESS_KEY, AF_S3_SECRET_KEY"
                                   " and the policies made by minio-init") from e
            try:
                self._c.create_bucket(Bucket=self.bucket)
            except ClientError as refused:
                raise StorageError(f"there is no bucket {self.bucket!r} and no right to create it: did minio-init"
                                   " run?") from refused
            self._abort_stale_multiparts()

    def _abort_stale_multiparts(self, days: int = 3) -> None:
        """Safety net: incomplete multipart uploads (abandoned or orphaned) are removed by the store itself."""
        try:
            self._c.put_bucket_lifecycle_configuration(
                Bucket=self.bucket,
                LifecycleConfiguration={"Rules": [{
                    "ID": "abort-incomplete-multipart", "Status": "Enabled", "Filter": {"Prefix": ""},
                    "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": days}}]})
        except ClientError:  # a store without lifecycle support must not stop the service from starting
            log.warning("could not set the rule that removes abandoned uploads", exc_info=True)

    # --- multipart ---
    def create_multipart(self, key: str, content_type: str = "application/octet-stream") -> str:
        resp = self._c.create_multipart_upload(Bucket=self.bucket, Key=key, ContentType=content_type)
        return resp["UploadId"]

    def presign_part(self, key: str, upload_id: str, part_number: int) -> str:
        return self._presign.generate_presigned_url(
            "upload_part",
            Params={
                "Bucket": self.bucket,
                "Key": key,
                "UploadId": upload_id,
                "PartNumber": part_number,
            },
            ExpiresIn=self.presign_ttl,
        )

    def list_parts(self, key: str, upload_id: str) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        marker = 0
        while True:
            resp = self._c.list_parts(
                Bucket=self.bucket, Key=key, UploadId=upload_id, PartNumberMarker=marker
            )
            for p in resp.get("Parts", []):
                parts.append({"part_number": p["PartNumber"], "etag": p["ETag"], "size": p["Size"]})
            if not resp.get("IsTruncated"):
                return parts
            marker = resp["NextPartNumberMarker"]

    def complete_multipart(self, key: str, upload_id: str, parts: list[dict[str, Any]]) -> None:
        self._slow.complete_multipart_upload(
            Bucket=self.bucket,
            Key=key,
            UploadId=upload_id,
            MultipartUpload={
                "Parts": [
                    {"PartNumber": p["part_number"], "ETag": p["etag"]}
                    for p in sorted(parts, key=lambda p: p["part_number"])
                ]
            },
        )

    def abort_multipart(self, key: str, upload_id: str) -> None:
        try:
            self._c.abort_multipart_upload(Bucket=self.bucket, Key=key, UploadId=upload_id)
        except ClientError as e:
            if e.response["Error"]["Code"] != "NoSuchUpload":  # already gone is what was asked for
                raise

    # --- objects ---
    def head(self, key: str) -> dict[str, Any] | None:
        try:
            r = self._c.head_object(Bucket=self.bucket, Key=key)
        except ClientError as e:
            if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return None
            raise
        return {"size": r["ContentLength"], "etag": r["ETag"]}

    def put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        self._c.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type or content_type_of(key))

    def put_file(self, key: str, path: str, content_type: str | None = None) -> None:
        """Upload a file from disk in parts, without reading it into memory."""
        self._c.upload_file(path, self.bucket, key, ExtraArgs={"ContentType": content_type or content_type_of(key)})

    def get_file(self, key: str, path: str) -> None:
        self._c.download_file(self.bucket, key, path)

    def delete(self, key: str) -> None:
        self._c.delete_object(Bucket=self.bucket, Key=key)

    def get_bytes(self, key: str) -> bytes:
        return self._c.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def presign_get(self, key: str, ttl: int | None = None) -> str:
        return self._presign.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": key},
            ExpiresIn=ttl or self.presign_ttl,
        )

    def sign_media_headers(self, key: str, method: str = "GET") -> dict[str, str]:
        """Signed headers for ONE object, method and moment, for the INTERNAL endpoint (Host = the MinIO address).

        The proxy adds them to the request it forwards to MinIO, so the bucket stays private. They go in headers and not
        in the query because Caddy escapes a placeholder put into a query string, which breaks the signature."""
        if method not in ("GET", "HEAD"):
            raise ValueError("only GET and HEAD can be signed for media")
        payload = "UNSIGNED-PAYLOAD"
        req = AWSRequest(method=method, url=f"{self._endpoint}/{self.bucket}/{key}",
                         headers={"X-Amz-Content-SHA256": payload})
        SigV4Auth(self._creds, "s3", self._region).add_auth(req)
        return {k: req.headers[k] for k in ("Authorization", "X-Amz-Date", "X-Amz-Content-SHA256")}

    def list_keys(self, prefix: str) -> list[str]:
        keys: list[str] = []
        token = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            r = self._c.list_objects_v2(**kwargs)
            keys += [o["Key"] for o in r.get("Contents", [])]
            if not r.get("IsTruncated"):
                return keys
            token = r["NextContinuationToken"]

    def delete_prefix(self, prefix: str) -> int:
        """Delete all objects under a prefix. The prefix must be non-empty and end with '/'."""
        if not prefix or not prefix.endswith("/"):
            raise ValueError("prefix must be non-empty and end with '/'")
        keys = self.list_keys(prefix)
        for i in range(0, len(keys), 1000):
            batch = keys[i : i + 1000]
            r = self._c.delete_objects(
                Bucket=self.bucket, Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True}
            )
            errors = r.get("Errors") or []
            if errors:  # the call itself succeeds even when single objects were not deleted
                first = errors[0]
                raise StorageError(f"{len(errors)} of {len(batch)} objects under {prefix} were not deleted; "
                                   f"first: {first.get('Key')}: {first.get('Code')} {first.get('Message', '')}")
        return len(keys)
