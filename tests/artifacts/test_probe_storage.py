"""Offline probe upload, read-back and cleanup checks using the SDK's external API stubber."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import boto3
from botocore.exceptions import ClientError
from botocore.stub import Stubber
import pytest
import requests

from tests.artifacts.helpers import (
    ArtifactsConfig,
    cleanup_probe,
    create_probe,
    upload_probe_s3,
    wait_probe_https,
)


def offline_client() -> object:
    """S3 client that never leaves the stubber."""
    return boto3.client("s3", region_name="us-east-1", aws_access_key_id="offline", aws_secret_access_key="offline")


def test_upload_puts_exact_bytes_under_the_probe_key(tmp_path: Path) -> None:
    """Probes are uploaded to the bucket under the same path nginx serves them from."""
    config = ArtifactsConfig(s3_bucket="artifact-test-bucket")
    probe = create_probe()
    client = offline_client()
    expected = {
        "Bucket": "artifact-test-bucket",
        "Key": f"{probe.relative_dir}/{probe.filename}",
        "Body": probe.content.encode(),
        "ContentType": "text/plain",
    }
    with Stubber(client) as stubber:
        stubber.add_response("put_object", {}, expected)
        upload_probe_s3(config, probe, tmp_path, client=client)
        stubber.assert_no_pending_responses()


def test_upload_requires_bucket() -> None:
    """The upload never guesses a bucket."""
    with pytest.raises(ValueError, match="--artifacts-s3-bucket"):
        upload_probe_s3(ArtifactsConfig(), create_probe(), client=offline_client())


def test_upload_permission_failure_propagates() -> None:
    """An authorization failure is reported, not swallowed."""
    config = ArtifactsConfig(s3_bucket="artifact-test-bucket")
    client = offline_client()
    with Stubber(client) as stubber:
        stubber.add_client_error("put_object", service_error_code="AccessDenied", http_status_code=403)
        with pytest.raises(ClientError, match="AccessDenied"):
            upload_probe_s3(config, create_probe(), client=client)


def test_readback_waits_for_synchronization(tmp_path: Path) -> None:
    """A 404 means S3 Files has not imported the object yet, so the read-back is retried."""
    config = ArtifactsConfig(host="10.0.1.50")
    probe = create_probe()
    responses = [
        SimpleNamespace(status_code=404, text="Not Found"),
        SimpleNamespace(status_code=404, text="Not Found"),
        SimpleNamespace(status_code=200, text=probe.content),
    ]
    with patch("requests.get", side_effect=responses) as get, patch("time.sleep"):
        assert wait_probe_https(config, probe, tmp_path) == (200, probe.content, True)
    assert get.call_count == 3
    assert get.call_args.args[0] == f"https://10.0.1.50:443/{probe.relative_dir}/{probe.filename}"


def test_readback_fails_at_deadline(tmp_path: Path) -> None:
    """A probe that never appears does not pass or extend polling indefinitely."""
    config = ArtifactsConfig(s3_sync_timeout=1)
    clock = [0.0]

    def advance(seconds: float) -> None:
        clock[0] += seconds

    with patch("requests.get", return_value=SimpleNamespace(status_code=404, text="Not Found")), patch(
        "time.time", side_effect=lambda: clock[0],
    ), patch("time.sleep", side_effect=advance):
        status, _, matches = wait_probe_https(config, create_probe(), tmp_path)
    assert status == 404
    assert matches is False


@pytest.mark.parametrize(
    ("response", "expected_status"),
    [
        (SimpleNamespace(status_code=200, text="stale"), 200),
        (SimpleNamespace(status_code=403, text="Forbidden"), 403),
        (requests.ConnectionError("Connection refused"), -1),
    ],
)
def test_readback_does_not_retry_other_answers(tmp_path: Path, response: object, expected_status: int) -> None:
    """Wrong content, permission errors and transport failures end the wait immediately."""
    side_effect = response if isinstance(response, Exception) else [response]
    with patch("requests.get", side_effect=side_effect) as get, patch("time.sleep"):
        status, _, matches = wait_probe_https(ArtifactsConfig(), create_probe(), tmp_path)
    assert status == expected_status
    assert matches is False
    assert get.call_count == 1


def test_cleanup_deletes_only_the_probe_object(tmp_path: Path) -> None:
    """Cleanup removes the run's own object from the bucket."""
    config = ArtifactsConfig(s3_bucket="artifact-test-bucket")
    probe = create_probe()
    client = offline_client()
    expected = {"Bucket": "artifact-test-bucket", "Key": f"{probe.relative_dir}/{probe.filename}"}
    with Stubber(client) as stubber:
        stubber.add_response("delete_object", {}, expected)
        assert cleanup_probe(config, probe, tmp_path, client=client) is True
        stubber.assert_no_pending_responses()


def test_cleanup_failure_is_reported(tmp_path: Path) -> None:
    """A rejected delete is a failed cleanup."""
    config = ArtifactsConfig(s3_bucket="artifact-test-bucket")
    client = offline_client()
    with Stubber(client) as stubber:
        stubber.add_client_error("delete_object", service_error_code="AccessDenied", http_status_code=403)
        assert cleanup_probe(config, create_probe(), tmp_path, client=client) is False
