"""Development storage bootstrap, run with a provisioning identity on the storage network."""

from __future__ import annotations

import os
from contextlib import closing
from typing import TYPE_CHECKING

import boto3

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

QUARANTINE = "eureka-quarantine"
MATERIALS = "eureka-materials"
HIDDEN = "eureka-hidden"


def provision(client: S3Client) -> None:
    existing = {row.get("Name") for row in client.list_buckets().get("Buckets", [])}
    for bucket in (QUARANTINE, MATERIALS, HIDDEN):
        if bucket not in existing:
            try:
                client.create_bucket(Bucket=bucket)
            except client.exceptions.BucketAlreadyOwnedByYou:
                # Another provisioner created this bucket after ListBuckets.
                pass
        client.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
    # All authoritative references point outside quarantine. Its five-minute
    # upload leases have elapsed well before lifecycle expiration.
    client.put_bucket_lifecycle_configuration(
        Bucket=QUARANTINE,
        LifecycleConfiguration={
            "Rules": [
                {
                    "ID": "expire-staging",
                    "Status": "Enabled",
                    "Filter": {"Prefix": ""},
                    "Expiration": {"Days": 2},
                    "NoncurrentVersionExpiration": {"NoncurrentDays": 1},
                }
            ]
        },
    )


def main() -> None:
    with closing(
        boto3.client("s3", endpoint_url=os.environ["S3_ENDPOINT"], region_name="us-east-1")
    ) as client:
        provision(client)


if __name__ == "__main__":
    main()
