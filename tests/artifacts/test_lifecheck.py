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
    check_page,
    cleanup_probe_on_exit,
    create_probe,
    fetch_probe_https,
    find_queued_request,
    get_boot_id,
    reboot_and_wait,
    resolve_dns,
    upload_probe_s3,
    wait_probe_https,
)

logger = logging.getLogger(__name__)

# Title of both a request's results viewer (`index.html`) and the pending page.
RESULT_TITLE = "<title>Testing Farm Result</title>"
UNKNOWN_REQUEST = "00000000-0000-0000-0000-000000000000"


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
@pytest.mark.parametrize("path", ["/", "/?list=true"])
def test_top_not_listed(artifacts_config: ArtifactsConfig, artifact_dir: Path, path: str) -> None:
    """Verify the top is never listed, with or without `?list=true`: it would import all of `archive/`."""
    res = check_listing(config=artifacts_config, path=path)
    assert res["status_code"] == 403 and not res["listing"], f"{path} returned status {res['status_code']}, expected 403"


@pytest.mark.artifacts
@pytest.mark.live
def test_s3_subdirectory_listed(artifacts_config: ArtifactsConfig, artifact_dir: Path) -> None:
    """Verify a directory inside a request on S3 Files lists, like on the old server."""
    path = f"/{artifacts_config.s3_subdir}/"
    res = check_listing(config=artifacts_config, path=path)
    assert res["listing"], f"{path} returned status {res['status_code']}, expected a listing"


@pytest.mark.artifacts
@pytest.mark.live
def test_legacy_request_served(artifacts_config: ArtifactsConfig, artifact_dir: Path) -> None:
    """Verify a request missing from S3 Files is served from the legacy NetApp, listings included."""
    root = f"/{artifacts_config.legacy_request}/"
    res = check_page(config=artifacts_config, path=root, marker=RESULT_TITLE)
    assert res["status_code"] == 200 and res["has_marker"], f"{root} returned status {res['status_code']}"

    for path in (f"{root}?list=true", f"{root}{artifacts_config.legacy_subdir}/"):
        res = check_listing(config=artifacts_config, path=path)
        assert res["listing"], f"{path} returned status {res['status_code']}, expected a listing"


@pytest.mark.artifacts
@pytest.mark.live
def test_pending_page(artifacts_config: ArtifactsConfig, artifact_dir: Path) -> None:
    """Verify a request the API knows but no storage holds yet gets the pending page with 404."""
    request_id = find_queued_request(artifacts_config)
    if request_id is None:
        pytest.skip(f"{artifacts_config.api_url} reports no queued request")

    path = f"/{request_id}/"
    res = check_page(config=artifacts_config, path=path, marker=RESULT_TITLE)
    assert res["status_code"] == 404 and res["has_marker"], (
        f"{path} returned status {res['status_code']}, expected 404 with the pending page"
    )


@pytest.mark.artifacts
@pytest.mark.live
def test_unknown_request_not_found(artifacts_config: ArtifactsConfig, artifact_dir: Path) -> None:
    """Verify a request the API does not know gets a plain 404, not the pending page."""
    path = f"/{UNKNOWN_REQUEST}/"
    res = check_page(config=artifacts_config, path=path, marker=RESULT_TITLE)
    assert res["status_code"] == 404 and not res["has_marker"], f"{path} returned status {res['status_code']}"


@pytest.mark.artifacts
@pytest.mark.live
@pytest.mark.parametrize("store", ["legacy", "s3"])
def test_old_paths_served(artifacts_config: ArtifactsConfig, artifact_dir: Path, store: str) -> None:
    """Verify old `/testing-farm/<request-id>/` links from artifacts.osci.redhat.com still work, for both stores."""
    if store == "legacy":
        request_id, subdir = artifacts_config.legacy_request, artifacts_config.legacy_subdir
    else:
        request_id, subdir = artifacts_config.s3_subdir.split("/", 1)
    root = f"/testing-farm/{request_id}/"
    res = check_page(config=artifacts_config, path=root, marker=RESULT_TITLE)
    assert res["status_code"] == 200 and res["has_marker"], f"{root} returned status {res['status_code']}"

    path = f"{root}{subdir}/"
    res = check_listing(config=artifacts_config, path=path)
    assert res["listing"], f"{path} returned status {res['status_code']}, expected a listing"


@pytest.mark.artifacts
@pytest.mark.live
@pytest.mark.parametrize(
    "path",
    [
        "/testing-farm/",
        "/archive/{legacy_request}/",
        "/_artifacts_request_pending.html",
    ],
)
def test_internal_paths_hidden(artifacts_config: ArtifactsConfig, artifact_dir: Path, path: str) -> None:
    """Verify the internal NetApp location, the bucket prefix and the pending page are not reachable directly."""
    path = path.format(legacy_request=artifacts_config.legacy_request)
    res = check_page(config=artifacts_config, path=path, marker=RESULT_TITLE)
    assert res["status_code"] == 404, f"{path} returned status {res['status_code']}, expected 404"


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
