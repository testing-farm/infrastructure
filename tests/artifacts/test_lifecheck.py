"""Live on-demand lifecheck tests for Testing Farm artifact server."""

from __future__ import annotations

from contextlib import ExitStack
import logging
from pathlib import Path

import pytest

from tests.artifacts.helpers import (
    ArtifactsConfig,
    ProbePayload,
    check_cors_headers,
    check_http_redirect,
    check_https_tls,
    check_listing,
    check_mount_status,
    cleanup_probe_on_exit,
    create_probe,
    fetch_probe_https,
    get_boot_id,
    reboot_and_wait,
    resolve_dns,
    upload_probe_s3,
    wait_probe_https,
)

logger = logging.getLogger(__name__)


@pytest.fixture(autouse=True)
def require_live(artifacts_config: ArtifactsConfig) -> None:
    """Ensure live tests only run when --live-artifacts is explicitly passed.

    :param artifacts_config: ArtifactsConfig instance.
    """
    if not artifacts_config.is_live:
        pytest.skip("Live infrastructure execution disabled. Pass --live-artifacts to execute.")


@pytest.mark.artifacts
@pytest.mark.live
def test_dns_resolution(artifacts_config: ArtifactsConfig, artifact_dir: Path) -> None:
    """Verify that the artifact server hostname resolves to an expected private IP."""
    resolved_ips = resolve_dns(artifacts_config.host)
    assert resolved_ips, f"Failed to resolve DNS for host: {artifacts_config.host}"
    logger.info(f"Resolved {artifacts_config.host} -> {resolved_ips}")

    if artifacts_config.private_ip:
        assert artifacts_config.private_ip in resolved_ips, (
            f"Expected private IP {artifacts_config.private_ip} not found in resolved IPs: {resolved_ips}"
        )


@pytest.mark.artifacts
@pytest.mark.live
def test_http_redirect(artifacts_config: ArtifactsConfig, artifact_dir: Path) -> None:
    """Verify that plaintext HTTP port 80 requests are redirected to HTTPS port 443."""
    res = check_http_redirect(
        host=artifacts_config.host,
        port=artifacts_config.http_port,
        timeout=artifacts_config.request_timeout,
    )
    assert res["is_redirect_to_https"], (
        f"HTTP redirect failed: status={res.get('status_code')}, location={res.get('location')}"
    )


@pytest.mark.artifacts
@pytest.mark.live
def test_https_tls(artifacts_config: ArtifactsConfig, artifact_dir: Path) -> None:
    """Verify the certificate chain and hostname through the standard TLS handshake."""
    res = check_https_tls(
        host=artifacts_config.host,
        port=artifacts_config.https_port,
        ca_cert=artifacts_config.ca_cert_path,
        timeout=artifacts_config.request_timeout,
    )
    assert res["tls_valid"], f"TLS validation failed: {res.get('error')}"


@pytest.mark.artifacts
@pytest.mark.live
def test_directory_listed_only_on_request(artifacts_config: ArtifactsConfig, artifact_dir: Path) -> None:
    """Verify the root is listed with `?list=true` and refused without it."""
    res = check_listing(config=artifacts_config, path="/?list=true")
    assert res["listing"], f"Listing /?list=true returned status {res['status_code']}, expected a directory listing"

    res = check_listing(config=artifacts_config, path="/")
    assert res["status_code"] == 403 and not res["listing"], f"/ returned status {res['status_code']}, expected 403"


@pytest.mark.artifacts
@pytest.mark.live
def test_mount_status(artifacts_config: ArtifactsConfig, artifact_dir: Path) -> None:
    """Verify the read-only NFSv4 mount and the backend artifacts.service mounted it from."""
    assert artifacts_config.filesystem_id and artifacts_config.mount_target_ip, (
        "Set --artifacts-filesystem-id and --artifacts-mount-target-ip from deployment outputs"
    )
    res = check_mount_status(config=artifacts_config, mount_point=artifacts_config.mount_point, log_dir=artifact_dir)
    assert res["mount_present"], f"S3 Files NFS mount not found at {artifacts_config.mount_point}: {res.get('stderr')}"
    assert res["read_only"], f"Storage must be mounted read-only, got options: {res.get('options')}"
    assert res["expected_backend"], f"Unexpected or inactive storage backend: {res.get('stderr')}"


@pytest.mark.artifacts
@pytest.mark.live
def test_probe_upload_and_readback(
    artifacts_config: ArtifactsConfig,
    probe: ProbePayload,
    artifact_dir: Path,
) -> None:
    """Upload a unique probe to S3 like a worker and wait until nginx serves its exact bytes."""
    assert artifacts_config.s3_bucket, "Set --artifacts-s3-bucket before the upload lifecheck"

    with cleanup_probe_on_exit(artifacts_config, probe, artifact_dir):
        upload_probe_s3(artifacts_config, probe, artifact_dir)

        status, body, matches = wait_probe_https(artifacts_config, probe, artifact_dir)
        assert status == 200, f"HTTPS fetch returned status {status}: {body}"
        assert matches, f"Retrieved probe body did not match uploaded payload. Got:\n{body}"

        # Directories answer 403 without the header, so the viewer's cross-origin GET targets a file.
        res = check_cors_headers(config=artifacts_config, path=f"/{probe.key}")
        assert res["cors_ok"], f"CORS headers missing or incorrect: {res.get('allow_origin')}"


@pytest.mark.artifacts
@pytest.mark.live
@pytest.mark.reboot
def test_reboot_and_persistence(
    artifacts_config: ArtifactsConfig,
    probe: ProbePayload,
    artifact_dir: Path,
) -> None:
    """Opt-in reboot test verifying the mount recovers and keeps serving old and new uploads."""
    if not artifacts_config.allow_reboot:
        pytest.skip("Reboot validation is opt-in. Pass --artifacts-allow-reboot to execute.")

    assert artifacts_config.s3_bucket, "Set --artifacts-s3-bucket before reboot validation"
    assert artifacts_config.filesystem_id and artifacts_config.mount_target_ip, "Configure expected storage identity"

    with ExitStack() as cleanup:
        cleanup.enter_context(cleanup_probe_on_exit(artifacts_config, probe, artifact_dir))
        upload_probe_s3(artifacts_config, probe, artifact_dir)

        status, _, matches = wait_probe_https(artifacts_config, probe, artifact_dir)
        assert status == 200 and matches, "Pre-reboot HTTPS fetch failed"

        old_boot_id = get_boot_id(artifacts_config, artifact_dir)
        assert old_boot_id, "Failed to retrieve initial kernel boot ID"

        # Trigger reboot only after the first probe is verified.
        reboot_ok, new_boot_id = reboot_and_wait(artifacts_config, old_boot_id, artifact_dir)
        assert reboot_ok, f"Reboot failed or timed out. New boot ID: '{new_boot_id}'"
        assert new_boot_id != old_boot_id, f"Boot ID unchanged after reboot: {new_boot_id}"

        # The pre-reboot probe is served from the remounted storage.
        post_status, _, _, post_matches = fetch_probe_https(artifacts_config, probe, artifact_dir)
        assert post_status == 200 and post_matches, "Pre-reboot probe is inaccessible after reboot"

        # A probe uploaded after the reboot also reaches the remounted storage.
        probe2 = create_probe()
        cleanup.enter_context(cleanup_probe_on_exit(artifacts_config, probe2, artifact_dir))
        upload_probe_s3(artifacts_config, probe2, artifact_dir)

        status2, _, matches2 = wait_probe_https(artifacts_config, probe2, artifact_dir)
        assert status2 == 200 and matches2, "Post-reboot probe HTTPS fetch failed"
