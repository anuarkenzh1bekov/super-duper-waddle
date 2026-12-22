"""S3 wrapper (MinIO). Video uploads go straight from the browser via presigned multipart,
everything else (artifacts, clips) is read and written by the services."""

from __future__ import annotations

import logging
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from af_common.settings import Settings


class S3Client:
    def __init__(self, settings: Settings) -> None:
        self.bucket = settings.s3_bucket
        cfg = Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            retries={"max_attempts": 5, "mode": "standard"},
        )
        common: dict[str, Any] = dict(
            region_name=settings.s3_region,
            aws_access_key_id=settings.s3_access_key or None,
            aws_secret_access_key=settings.s3_secret_key or None,
            config=cfg,
        )
        self._c = boto3.client("s3", endpoint_url=settings.s3_endpoint_url, **common)
        # presigned URLs must point at an address the client can reach
        self._presign = boto3.client(
            "s3",
            endpoint_url=settings.s3_presign_endpoint_url or settings.s3_endpoint_url,
            **common,
        )
        self.presign_ttl = settings.presign_ttl_seconds

    # --- bucket ---
    def ensure_bucket(self) -> None:
        try:
            self._c.head_bucket(Bucket=self.bucket)
        except ClientError:
            self._c.create_bucket(Bucket=self.bucket)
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
            logging.getLogger("af.s3").warning("could not set the multipart lifecycle rule", exc_info=True)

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
        self._c.complete_multipart_upload(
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
        except ClientError:
            pass

    # --- objects ---
    def head(self, key: str) -> dict[str, Any] | None:
        try:
            r = self._c.head_object(Bucket=self.bucket, Key=key)
        except ClientError as e:
            if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return None
            raise
        return {"size": r["ContentLength"], "etag": r["ETag"]}

    def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self._c.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type)

    def get_bytes(self, key: str) -> bytes:
        return self._c.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def get_range(self, key: str, start: int, end: int) -> bytes:
        r = self._c.get_object(Bucket=self.bucket, Key=key, Range=f"bytes={start}-{end}")
        return r["Body"].read()

    def presign_get(self, key: str, ttl: int | None = None) -> str:
        return self._presign.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": key},
            ExpiresIn=ttl or self.presign_ttl,
        )

    def presign_get_query(self, key: str, ttl: int = 60) -> str:
        """Query string of a short-lived signed GET for the INTERNAL endpoint (Host = the MinIO address).

        The proxy appends it to the request it forwards to MinIO, so the bucket can stay private."""
        url = self._c.generate_presigned_url(
            "get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=ttl)
        return url.split("?", 1)[1]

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
            self._c.delete_objects(
                Bucket=self.bucket, Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True}
            )
        return len(keys)
