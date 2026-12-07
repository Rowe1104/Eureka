"""Private material proxy. Only the trusted composition root holds its S3 client."""

from __future__ import annotations

import hashlib
import json
from contextlib import closing
from typing import TYPE_CHECKING
from uuid import UUID

from botocore.exceptions import ClientError

from eureka.dare.domain.authority import Rejected
from eureka.dare.domain.materials import MAX_OBJECT_BYTES, MEDIA_TYPE, MaterialObject

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


def verify(data: bytes, sha256: str, length: int) -> None:
    if len(data) != length or hashlib.sha256(data).hexdigest() != sha256:
        raise Rejected("hash_mismatch")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate fields")
    return result


def validate_fields(data: bytes, fields: dict[str, object]) -> None:
    """Frozen closed objects: exact field names, integers, booleans or enumerated strings."""
    try:
        record = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise Rejected("schema_mismatch") from None
    if not isinstance(record, dict) or record.keys() != fields.keys():
        raise Rejected("schema_mismatch")
    for key, rule in fields.items():
        value = record[key]
        if rule == "integer" and type(value) is int:
            continue
        if rule == "boolean" and type(value) is bool:
            continue
        if isinstance(rule, list) and isinstance(value, str) and value in rule:
            continue
        raise Rejected("schema_mismatch")


class MaterialStore:
    def __init__(self, client: S3Client, quarantine: str, materials: str) -> None:
        if quarantine == materials:
            raise ValueError("Separate material and quarantine buckets are required")
        self._s3 = client
        self._quarantine = quarantine
        self._materials = materials

    @staticmethod
    def _version(version: str | None) -> str:
        if not version or version == "null":
            raise Rejected("versioned_storage_required")
        return version

    def _put(self, bucket: str, key: str, data: bytes, media_type: str) -> str:
        response = self._s3.put_object(
            Bucket=bucket, Key=key, Body=data, ContentType=media_type, IfNoneMatch="*"
        )
        return self._version(response.get("VersionId"))

    def stage(self, project: UUID, ticket: UUID, data: bytes) -> None:
        try:
            self._put(self._quarantine, f"{project}/{ticket}", data, MEDIA_TYPE)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] == 412:
                raise Rejected("already_uploaded") from None
            raise

    def _read(
        self, bucket: str, key: str, sha256: str, length: int, media_type: str, version: str | None
    ) -> tuple[bytes, str]:
        if not 0 < length <= MAX_OBJECT_BYTES:
            raise Rejected("material_size")
        try:
            if version is None:
                response = self._s3.get_object(Bucket=bucket, Key=key)
            else:
                response = self._s3.get_object(Bucket=bucket, Key=key, VersionId=version)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                raise Rejected("object_not_ready") from None
            raise
        with closing(response["Body"]) as body:
            actual = self._version(response.get("VersionId"))
            if version is not None and actual != version:
                raise Rejected("version_mismatch")
            if response.get("ContentLength") != length or response.get("ContentType") != media_type:
                raise Rejected("object_metadata_mismatch")
            data = body.read(length + 1)
            verify(data, sha256, length)
            return data, actual

    def promote(
        self, project: UUID, ticket: UUID, sha256: str, length: int, fields: dict[str, object]
    ) -> str:
        key = f"{project}/{ticket}"
        data, _ = self._read(self._quarantine, key, sha256, length, MEDIA_TYPE, None)
        validate_fields(data, fields)
        try:
            return self._put(self._materials, key, data, MEDIA_TYPE)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise
        # A previous transaction may have failed after storing these exact bytes.
        _, version = self._read(self._materials, key, sha256, length, MEDIA_TYPE, None)
        return version

    def verify_version(self, project: UUID, obj: MaterialObject) -> None:
        """Verify exact stored bytes and metadata, including binary research snapshots."""
        self._read(
            self._materials,
            f"{project}/{obj.id}",
            obj.sha256,
            obj.length,
            obj.media_type,
            obj.version,
        )

    def read(self, project: UUID, obj: MaterialObject) -> str:
        data, _ = self._read(
            self._materials,
            f"{project}/{obj.id}",
            obj.sha256,
            obj.length,
            obj.media_type,
            obj.version,
        )
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise Rejected("invalid_context_text") from None

    def discard_orphan(self, project: UUID, ref: UUID) -> None:
        key = f"{project}/{ref}"
        try:
            metadata = self._s3.head_object(Bucket=self._materials, Key=key)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                return
            raise
        self._s3.delete_object(
            Bucket=self._materials, Key=key, VersionId=self._version(metadata.get("VersionId"))
        )
