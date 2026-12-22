"""Ablage der unveränderten API-Antworten in einem S3-kompatiblen Objektspeicher.

Standard ist RustFS aus ``docker-compose.yml``; jeder andere S3-Speicher (MinIO,
Garage, AWS S3 …) funktioniert ohne Codeänderung, weil nur die S3-API genutzt wird.

Schlüsselaufbau im Bucket ``raw`` (Hive-artig, damit ein späterer Iceberg-/DuckDB-Job
die Partitionen direkt erkennt)::

    <datenbank>/<statistik>/<tabelle>/abruf=<JJJJ-MM-TT>/<tabelle>.<format>[.zip]
    <datenbank>/<statistik>/<tabelle>/abruf=<JJJJ-MM-TT>/_meta.json
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe(part: str) -> str:
    return _SAFE.sub("_", part).strip("_") or "_"


@dataclass
class StoredObject:
    bucket: str
    key: str
    meta_key: str
    size: int
    sha256: str


@dataclass
class S3Settings:
    endpoint_url: str | None = None
    access_key: str | None = None
    secret_key: str | None = None
    region: str = "us-east-1"
    bucket: str = "raw"
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "S3Settings":
        """``S3_ENDPOINT_URL``, ``S3_ACCESS_KEY``, ``S3_SECRET_KEY``, ``S3_REGION``, ``S3_BUCKET_RAW``."""
        return cls(
            endpoint_url=os.environ.get("S3_ENDPOINT_URL") or None,
            access_key=os.environ.get("S3_ACCESS_KEY") or None,
            secret_key=os.environ.get("S3_SECRET_KEY") or None,
            region=os.environ.get("S3_REGION", "us-east-1"),
            bucket=os.environ.get("S3_BUCKET_RAW", "raw"),
        )


def raw_key(database: str, statistic: str | None, table: str, retrieved: date, filename: str) -> str:
    stat = _safe(statistic or table.split("-")[0])
    return f"{_safe(database)}/{stat}/{_safe(table)}/abruf={retrieved.isoformat()}/{_safe(filename)}"


class RawStore:
    """Schreibt Rohdateien samt Metadaten-JSON in einen S3-Bucket."""

    def __init__(self, settings: S3Settings | None = None, client: Any = None) -> None:
        self.settings = settings or S3Settings.from_env()
        if client is None:
            try:
                import boto3
                from botocore.config import Config
            except ImportError as exc:  # pragma: no cover
                raise ImportError("boto3 fehlt: `uv sync --extra storage`") from exc
            client = boto3.client(
                "s3",
                endpoint_url=self.settings.endpoint_url,
                aws_access_key_id=self.settings.access_key,
                aws_secret_access_key=self.settings.secret_key,
                region_name=self.settings.region,
                config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 5}),
            )
        self.s3 = client
        self.bucket = self.settings.bucket

    def ensure_bucket(self) -> None:
        try:
            self.s3.head_bucket(Bucket=self.bucket)
        except Exception:
            self.s3.create_bucket(Bucket=self.bucket)

    def put_raw(
        self,
        database: str,
        statistic: str | None,
        table: str,
        content: bytes,
        *,
        extension: str,
        content_type: str = "application/octet-stream",
        metadata: dict[str, Any] | None = None,
        retrieved_at: datetime | None = None,
        variant: str | None = None,
    ) -> StoredObject:
        """``variant`` unterscheidet gefilterte Abrufe (z.B. nur ein Bundesland) vom Vollabruf."""
        retrieved_at = retrieved_at or datetime.now(timezone.utc)
        stem = f"{table}.{variant}" if variant else table
        key = raw_key(database, statistic, table, retrieved_at.date(), f"{stem}.{extension}")
        meta_key = key.rsplit("/", 1)[0] + (f"/_meta.{variant}.json" if variant else "/_meta.json")
        digest = hashlib.sha256(content).hexdigest()
        self.s3.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=content,
            ContentType=content_type,
            Metadata={"sha256": digest, "database": database, "table": table},
        )
        meta = {
            "database": database,
            "statistic": statistic,
            "table": table,
            "retrieved_at": retrieved_at.isoformat(),
            "object_key": key,
            "bytes": len(content),
            "sha256": digest,
            "content_type": content_type,
            **(metadata or {}),
        }
        self.s3.put_object(
            Bucket=self.bucket,
            Key=meta_key,
            Body=json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"),
            ContentType="application/json",
        )
        return StoredObject(self.bucket, key, meta_key, len(content), digest)

    def put_file(self, key: str, content: bytes, content_type: str) -> None:
        """Hilfsdatei unter festem Schlüssel ablegen (überschreibt)."""
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=content, ContentType=content_type)

    def bucket_bytes(self, bucket: str) -> int:
        """Belegter Platz eines Buckets; 0, wenn es ihn noch nicht gibt."""
        from botocore.exceptions import ClientError

        total = 0
        try:
            for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
                total += sum(o["Size"] for o in page.get("Contents", []))
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") not in {"NoSuchBucket", "404"}:
                raise
        return total

    def get(self, key: str) -> tuple[bytes, str]:
        obj = self.s3.get_object(Bucket=self.bucket, Key=key)
        return obj["Body"].read(), obj.get("ContentType", "application/octet-stream")
