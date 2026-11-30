"""Pytest configuration and fixtures for Testing Farm artifact server lifecheck."""

from __future__ import annotations

import os
from pathlib import Path
import time

import pytest

from tests.artifacts.helpers import (
    ArtifactsConfig,
    ProbePayload,
    create_probe,
)


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register custom command-line options for artifact server lifecheck."""
    group = parser.getgroup("artifacts", "Testing Farm Artifact Server Lifecheck")
    group.addoption(
        "--live-artifacts",
        action="store_true",
        default=False,
        help="Execute live lifecheck tests against deployed infrastructure. "
             "When omitted, live infrastructure tests are skipped.",
    )
    group.addoption(
        "--artifacts-host",
        action="store",
        default=os.environ.get("ARTIFACTS_HOST", "artifacts.redhat.testing.farm"),
        help="Artifact server hostname or IP address (default: artifacts.redhat.testing.farm)",
    )
    group.addoption(
        "--artifacts-private-ip",
        action="store",
        default=os.environ.get("ARTIFACTS_PRIVATE_IP"),
        help="Expected private IP of the artifact server instance",
    )
    group.addoption(
        "--artifacts-http-port",
        action="store",
        type=int,
        default=int(os.environ.get("ARTIFACTS_HTTP_PORT", "80")),
        help="HTTP port (default: 80)",
    )
    group.addoption(
        "--artifacts-https-port",
        action="store",
        type=int,
        default=int(os.environ.get("ARTIFACTS_HTTPS_PORT", "443")),
        help="HTTPS port (default: 443)",
    )
    group.addoption(
        "--artifacts-ssh-port",
        action="store",
        type=int,
        default=int(os.environ.get("ARTIFACTS_SSH_PORT", "22")),
        help="SSH port (default: 22)",
    )
    group.addoption(
        "--artifacts-admin-user",
        action="store",
        default=os.environ.get("ARTIFACTS_ADMIN_USER", "cloud-user"),
        help="Administrative SSH user (default: cloud-user)",
    )
    group.addoption(
        "--artifacts-admin-key",
        action="store",
        default=os.environ.get("ARTIFACTS_ADMIN_KEY"),
        help="Path to private SSH key for admin user",
    )
    group.addoption(
        "--artifacts-known-hosts",
        action="store",
        default=os.environ.get("ARTIFACTS_KNOWN_HOSTS"),
        help="Independently verified SSH known-hosts file (otherwise use SSH configuration)",
    )
    group.addoption(
        "--artifacts-ca-cert",
        action="store",
        default=os.environ.get("ARTIFACTS_CA_CERT"),
        help="Path to custom CA certificate for TLS verification",
    )
    group.addoption(
        "--artifacts-mount-point",
        action="store",
        default=os.environ.get("ARTIFACTS_MOUNT_POINT", "/var/mnt/artifacts"),
        help="Read-only S3 Files mount on the artifact server (default: /var/mnt/artifacts)",
    )
    for option, environment, description in (
        ("filesystem-id", "ARTIFACTS_FILESYSTEM_ID", "Expected S3 Files filesystem ID from deployment outputs"),
        ("mount-target-ip", "ARTIFACTS_MOUNT_TARGET_IP", "Expected mount-target IP from deployment outputs"),
        ("s3-bucket", "ARTIFACTS_S3_BUCKET", "Backing S3 bucket the probes are uploaded to"),
        ("aws-profile", "ARTIFACTS_AWS_PROFILE", "AWS profile allowed to put and delete probe objects"),
    ):
        group.addoption(f"--artifacts-{option}", action="store", default=os.environ.get(environment), help=description)
    for option, environment, default, description in (
        ("s3-subdir", "ARTIFACTS_S3_SUBDIR", ArtifactsConfig.s3_subdir, "Directory inside a request on S3 Files"),
        ("legacy-request", "ARTIFACTS_LEGACY_REQUEST", ArtifactsConfig.legacy_request, "Request only on the NetApp"),
        ("legacy-subdir", "ARTIFACTS_LEGACY_SUBDIR", ArtifactsConfig.legacy_subdir, "Directory inside that request"),
        ("api-url", "ARTIFACTS_API_URL", ArtifactsConfig.api_url, "Testing Farm API asked for missing requests"),
    ):
        group.addoption(
            f"--artifacts-{option}",
            action="store",
            default=os.environ.get(environment, default),
            help=f"{description} (default: {default})",
        )
    group.addoption(
        "--artifacts-s3-sync-timeout",
        action="store",
        type=int,
        default=int(os.environ.get("ARTIFACTS_S3_SYNC_TIMEOUT", "300")),
        help="Maximum wait for an uploaded probe to appear on the mount (seconds, default 300)",
    )
    group.addoption(
        "--artifacts-allow-reboot",
        action="store_true",
        default=os.environ.get("ARTIFACTS_ALLOW_REBOOT", "false").lower() in ("true", "1", "yes"),
        help="Explicitly opt in to reboot test. When false, reboot tests are skipped.",
    )
    group.addoption(
        "--artifacts-artifact-dir",
        action="store",
        default=os.environ.get("ARTIFACTS_ARTIFACT_DIR", f".pytest/artifacts-{int(time.time())}"),
        help="Directory to store diagnostic logs and test reports",
    )


@pytest.fixture(scope="session")
def artifacts_config(request: pytest.FixtureRequest) -> ArtifactsConfig:
    """Fixture providing initialized ArtifactsConfig from CLI arguments.

    :param request: Pytest request fixture.
    :returns: ArtifactsConfig object.
    """
    return ArtifactsConfig(
        host=request.config.getoption("--artifacts-host"),
        private_ip=request.config.getoption("--artifacts-private-ip"),
        http_port=request.config.getoption("--artifacts-http-port"),
        https_port=request.config.getoption("--artifacts-https-port"),
        ssh_port=request.config.getoption("--artifacts-ssh-port"),
        admin_user=request.config.getoption("--artifacts-admin-user"),
        admin_key_path=request.config.getoption("--artifacts-admin-key"),
        known_hosts_path=request.config.getoption("--artifacts-known-hosts"),
        ca_cert_path=request.config.getoption("--artifacts-ca-cert"),
        mount_point=request.config.getoption("--artifacts-mount-point"),
        filesystem_id=request.config.getoption("--artifacts-filesystem-id"),
        mount_target_ip=request.config.getoption("--artifacts-mount-target-ip"),
        s3_subdir=request.config.getoption("--artifacts-s3-subdir"),
        legacy_request=request.config.getoption("--artifacts-legacy-request"),
        legacy_subdir=request.config.getoption("--artifacts-legacy-subdir"),
        api_url=request.config.getoption("--artifacts-api-url"),
        s3_bucket=request.config.getoption("--artifacts-s3-bucket"),
        aws_profile=request.config.getoption("--artifacts-aws-profile"),
        s3_sync_timeout=request.config.getoption("--artifacts-s3-sync-timeout"),
        allow_reboot=request.config.getoption("--artifacts-allow-reboot"),
        is_live=request.config.getoption("--live-artifacts"),
        artifact_dir=request.config.getoption("--artifacts-artifact-dir"),
    )


@pytest.fixture(scope="session")
def artifact_dir(artifacts_config: ArtifactsConfig) -> Path:
    """Fixture providing a unique per-run directory for logs and artifacts.

    :param artifacts_config: ArtifactsConfig instance.
    :returns: Path to artifact directory.
    """
    path = Path(artifacts_config.artifact_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture
def probe() -> ProbePayload:
    """Fixture that generates a unique test probe.

    :returns: ProbePayload instance.
    """
    return create_probe()


@pytest.fixture
def storage_service_descriptor() -> str:
    """Read-only systemctl state of artifacts.service followed by the cloud-init storage settings."""
    return (
        "LoadState=loaded\n"
        "ActiveState=active\n"
        "UnitFileState=enabled\n"
        "\n--- storage settings ---\n"
        "ARTIFACTS_FILESYSTEM_ID=fs-0963344dcd0f605ed\n"
        "ARTIFACTS_MOUNT_TARGET_IP=10.31.10.250\n"
    )
