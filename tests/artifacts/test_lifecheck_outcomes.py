"""Offline checks of live lifecheck outcomes at the transport boundary."""

import itertools
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import boto3
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from gluetool import GlueError
import pytest

from tests.artifacts.helpers import ArtifactsConfig, create_probe
from tests.artifacts.test_lifecheck import (
    test_probe_upload_and_readback as run_upload_lifecheck,
    test_reboot_and_persistence as run_reboot_lifecheck,
)


def offline_client() -> object:
    """S3 client that never leaves the stubber."""
    return boto3.client("s3", region_name="us-east-1", aws_access_key_id="offline", aws_secret_access_key="offline")


@pytest.mark.parametrize("reboot", [False, True])
def test_failed_upload_is_cleaned_up(tmp_path: Path, reboot: bool) -> None:
    """A rejected upload still removes the owned probe key."""
    config = ArtifactsConfig(
        allow_reboot=reboot,
        s3_bucket="artifact-test-bucket",
        filesystem_id="fs-0963344dcd0f605ed",
        mount_target_ip="10.31.10.250",
    )
    probe = create_probe()
    client = offline_client()

    lifecheck = run_reboot_lifecheck if reboot else run_upload_lifecheck
    with Stubber(client) as stubber, patch("boto3.Session") as session:
        session.return_value.client.return_value = client
        stubber.add_client_error("put_object", service_error_code="AccessDenied", http_status_code=403)
        stubber.add_response("delete_object", {}, {"Bucket": "artifact-test-bucket", "Key": probe.key})
        with pytest.raises(ClientError, match="AccessDenied"):
            lifecheck(config, probe, tmp_path)
        stubber.assert_no_pending_responses()


def test_post_reboot_upload_failure_cleans_both_probes(tmp_path: Path, storage_service_descriptor: str) -> None:
    """Both probe keys are removed when the second, post-reboot upload fails."""
    config = ArtifactsConfig(
        allow_reboot=True,
        reboot_timeout=30,
        reboot_poll_interval=1,
        s3_bucket="artifact-test-bucket",
        filesystem_id="fs-0963344dcd0f605ed",
        mount_target_ip="10.31.10.250",
    )
    probe = create_probe()
    boot_reads = 0

    def transport(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal boot_reads
        remote = command[-1]
        stdout = ""
        if "boot_id" in remote:
            boot_reads += 1
            stdout = "old-boot\n" if boot_reads == 1 else "new-boot\n"
        elif "systemctl reboot" in remote:
            pass
        elif "readlink" in remote:
            stdout = "/var/mnt/artifacts\n"
        elif "findmnt --json" in remote:
            stdout = '{"filesystems": [{"target": "/var/mnt/artifacts", "fstype": "nfs4", "options": "ro,vers=4.1"}]}'
        elif "systemctl show" in remote:
            stdout = storage_service_descriptor
        else:
            raise AssertionError(f"Unexpected transport operation: {remote}")
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    client = offline_client()
    uploaded: list[str] = []
    deleted: list[str] = []
    client.meta.events.register("provide-client-params.s3.PutObject", lambda params, **_: uploaded.append(params["Key"]))
    client.meta.events.register("provide-client-params.s3.DeleteObject", lambda params, **_: deleted.append(params["Key"]))
    with Stubber(client) as stubber, patch("subprocess.run", side_effect=transport), patch("boto3.Session") as session:
        session.return_value.client.return_value = client
        stubber.add_response("put_object", {})
        stubber.add_client_error("put_object", service_error_code="AccessDenied", http_status_code=403)
        stubber.add_response("delete_object", {})
        stubber.add_response("delete_object", {})
        with patch("requests.get", return_value=SimpleNamespace(status_code=200, text=probe.content)), patch(
            "time.sleep",
        ), patch("time.time", side_effect=itertools.count()), patch("time.monotonic", side_effect=itertools.count()):
            with pytest.raises(ClientError, match="AccessDenied"):
                run_reboot_lifecheck(config, probe, tmp_path)
        stubber.assert_no_pending_responses()

    assert len(uploaded) == 2
    # Cleanup runs in reverse order: the post-reboot probe first.
    assert deleted == list(reversed(uploaded))


def test_cleanup_failure_cannot_pass_silently(tmp_path: Path) -> None:
    """A failed delete is an explicit failure, even after a successful read-back."""
    config = ArtifactsConfig(s3_bucket="artifact-test-bucket")
    probe = create_probe()
    client = offline_client()
    with Stubber(client) as stubber, patch("boto3.Session") as session:
        session.return_value.client.return_value = client
        stubber.add_response("put_object", {})
        stubber.add_client_error("delete_object", service_error_code="AccessDenied", http_status_code=403)
        with patch("requests.get", return_value=SimpleNamespace(status_code=200, text=probe.content)):
            with pytest.raises(GlueError, match="Cannot clean owned probe"):
                run_upload_lifecheck(config, probe, tmp_path)
