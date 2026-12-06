from contextlib import closing

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from eureka.material_buckets import HIDDEN, MATERIALS, QUARANTINE, provision


@pytest.fixture(autouse=True)
def stub_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "stub")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "stub")


def test_provision_configures_bucket_created_after_listing() -> None:
    with (
        closing(boto3.client("s3", region_name="us-east-1")) as client,
        Stubber(client) as s3,
    ):
        s3.add_response("list_buckets", {"Buckets": [{"Name": MATERIALS}]})
        for bucket in (QUARANTINE, MATERIALS, HIDDEN):
            if bucket == QUARANTINE:
                s3.add_client_error(
                    "create_bucket",
                    service_error_code="BucketAlreadyOwnedByYou",
                    http_status_code=409,
                    expected_params={"Bucket": bucket},
                )
            elif bucket == HIDDEN:
                s3.add_response("create_bucket", {}, {"Bucket": bucket})
            s3.add_response(
                "put_bucket_versioning",
                {},
                {"Bucket": bucket, "VersioningConfiguration": {"Status": "Enabled"}},
            )
        s3.add_response(
            "put_bucket_lifecycle_configuration",
            {},
            {
                "Bucket": QUARANTINE,
                "LifecycleConfiguration": {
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
            },
        )

        provision(client)

        s3.assert_no_pending_responses()


@pytest.mark.parametrize("code,status", [("BucketAlreadyExists", 409), ("AccessDenied", 403)])
def test_provision_propagates_other_create_errors(code: str, status: int) -> None:
    with (
        closing(boto3.client("s3", region_name="us-east-1")) as client,
        Stubber(client) as s3,
    ):
        s3.add_response("list_buckets", {})
        s3.add_client_error(
            "create_bucket",
            service_error_code=code,
            http_status_code=status,
            expected_params={"Bucket": QUARANTINE},
        )

        with pytest.raises(ClientError) as error:
            provision(client)

        assert error.value.response["Error"]["Code"] == code
        s3.assert_no_pending_responses()
