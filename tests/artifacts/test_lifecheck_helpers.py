"""Unit and offline tests for artifact server lifecheck helpers."""

from __future__ import annotations

import itertools
import json
from pathlib import Path
import ssl
import subprocess
import time
from unittest.mock import MagicMock, patch

import pytest
import requests

from tests.artifacts.helpers import (
    ArtifactsConfig,
    CommandResult,
    ProbePayload,
    check_cors_headers,
    check_listing_refused,
    check_http_redirect,
    check_https_tls,
    check_mount_status,
    cleanup_probe,
    create_probe,
    fetch_probe_https,
    get_boot_id,
    reboot_and_wait,
    resolve_dns,
    run_admin_ssh_command,
    run_command,
    sanitize_command,
)


def test_sanitize_command() -> None:
    """Test that sensitive arguments like SSH keys and passwords are redacted."""
    cmd = ["ssh", "-i", "/secret/id_rsa", "-p", "22", "user@host", "echo", "hi"]
    sanitized = sanitize_command(cmd)
    assert sanitized == ["ssh", "-i", "[REDACTED]", "-p", "22", "user@host", "echo", "hi"]


def test_probe_creation() -> None:
    """Test unique probe payload generation."""
    probe = create_probe(namespace="probe-test")
    assert probe.probe_id
    assert probe.relative_dir.startswith("probe-test/probe-")
    assert probe.filename == "probe.txt"
    assert probe.key == f"{probe.relative_dir}/probe.txt"
    assert "Testing Farm Artifact Server Lifecheck Probe" in probe.content
    assert create_probe().probe_id != probe.probe_id


def test_run_command_success(tmp_path: Path) -> None:
    """Test running a command successfully with cwd and log artifact capture."""
    log_dir = tmp_path / "logs"
    sub_dir = tmp_path / "sub"
    sub_dir.mkdir()
    res = run_command(["pwd"], timeout=5.0, cwd=sub_dir, log_dir=log_dir, log_prefix="test-pwd")
    assert res.exit_code == 0
    assert str(sub_dir) in res.stdout
    assert not res.timed_out
    assert res.duration_seconds >= 0.0

    # Verify log artifact written
    log_files = list(log_dir.glob("test-pwd-*.log"))
    assert len(log_files) == 1
    content = log_files[0].read_text(encoding="utf-8")
    assert str(sub_dir) in content


def test_run_command_timeout(tmp_path: Path) -> None:
    """Test command timeout handling."""
    log_dir = tmp_path / "logs"
    with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["sleep", "10"], timeout=0.1, stderr=b"timeout")):
        res = run_command(["sleep", "10"], timeout=0.1, log_dir=log_dir, log_prefix="test-timeout")
        assert res.timed_out
        assert res.exit_code == -1
        assert "timeout" in res.stderr


def test_resolve_dns_mocked() -> None:
    """Test DNS resolution helper with mocked socket."""
    fake_addrinfo = [(2, 1, 6, "", ("10.0.1.50", 0))]
    with patch("socket.getaddrinfo", return_value=fake_addrinfo):
        ips = resolve_dns("artifacts.redhat.testing.farm")
        assert ips == ["10.0.1.50"]


def test_check_http_redirect_success() -> None:
    """Test HTTP to HTTPS redirect helper when redirect is valid."""
    mock_resp = MagicMock()
    mock_resp.status_code = 301
    mock_resp.headers = {"Location": "https://artifacts.redhat.testing.farm/"}

    with patch("requests.get", return_value=mock_resp):
        res = check_http_redirect("artifacts.redhat.testing.farm", port=80)
        assert res["status_code"] == 301
        assert res["is_redirect_to_https"] is True


def test_check_http_redirect_invalid() -> None:
    """Test HTTP to HTTPS redirect helper when response is not redirecting to HTTPS."""
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.headers = {}

    with patch("requests.get", return_value=mock_resp):
        res = check_http_redirect("artifacts.redhat.testing.farm", port=80)
        assert res["status_code"] == 200
        assert res["is_redirect_to_https"] is False


def test_check_https_tls_mocked() -> None:
    """Test TLS certificate check with mocked socket and SSL context."""
    mock_cert = {
        "subject": ((("commonName", "artifacts.redhat.testing.farm"),),),
        "subjectAltName": (("DNS", "artifacts.redhat.testing.farm"),),
        "notAfter": "Sep 14 12:00:00 2027 GMT",
    }
    mock_ssock = MagicMock()
    mock_ssock.getpeercert.return_value = mock_cert
    mock_ssock.version.return_value = "TLSv1.3"
    mock_ssock.cipher.return_value = ("TLS_AES_256_GCM_SHA384", "TLSv1.3", 256)

    with patch("socket.create_connection"), patch("ssl.create_default_context") as mock_ssl_ctx:
        mock_ctx_inst = MagicMock()
        mock_ctx_inst.wrap_socket.return_value.__enter__.return_value = mock_ssock
        mock_ssl_ctx.return_value = mock_ctx_inst

        res = check_https_tls("artifacts.redhat.testing.farm", port=443)
        assert res["tls_valid"] is True
        assert "artifacts.redhat.testing.farm" in res["subjectAltName"]


def test_admin_ssh_requires_verified_host_and_selected_identity() -> None:
    """Administrative commands use RHEL's cloud-user and fail closed on unknown hosts."""
    config = ArtifactsConfig(admin_key_path="/keys/admin", known_hosts_path="/keys/known_hosts")
    with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as run:
        run_admin_ssh_command(config, "id")

    command = run.call_args.args[0]
    assert "cloud-user@artifacts.redhat.testing.farm" in command
    assert "StrictHostKeyChecking=yes" in command
    assert "UserKnownHostsFile=/keys/known_hosts" in command
    assert "IdentitiesOnly=yes" in command
    assert "ForwardAgent=no" in command


def test_fetch_probe_https_immediate_success(tmp_path: Path) -> None:
    """Test HTTPS fetch returns matching content and calculates latency."""
    config = ArtifactsConfig(host="10.0.1.50", https_port=443)
    probe = create_probe()

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.text = probe.content

    with patch("requests.get", return_value=mock_resp):
        status, body, latency_ms, matches = fetch_probe_https(config, probe, log_dir=tmp_path)
        assert status == 200
        assert matches is True
        assert body == probe.content
        assert latency_ms >= 0.0


def test_fetch_probe_https_failure_no_retries(tmp_path: Path) -> None:
    """Test a single HTTPS fetch failure does not attempt silent retries."""
    config = ArtifactsConfig(host="10.0.1.50", https_port=443)
    probe = create_probe()

    with patch("requests.get", side_effect=requests.ConnectionError("Connection refused")) as mock_get:
        status, body, _, matches = fetch_probe_https(config, probe, log_dir=tmp_path)
        assert status == -1
        assert matches is False
        assert "Connection refused" in body
        assert mock_get.call_count == 1


@pytest.mark.parametrize(
    ("status", "body", "refused"),
    [
        (403, "<html><head><title>403 Forbidden</title></head></html>", True),
        (200, "<html><title>Index of /</title><pre><a href='../'>../</a></pre></html>", False),
        (403, "<html><title>Index of /</title></html>", False),
        (200, "<html><title>Home</title></html>", False),
        (404, "<html><title>404 Not Found</title></html>", False),
    ],
)
def test_check_listing_refused(status: int, body: str, refused: bool) -> None:
    """Only a 403 without an autoindex page passes; a listing or a missing directory does not."""
    config = ArtifactsConfig(host="10.0.1.50")
    mock_resp = MagicMock(status_code=status, text=body, headers={"Content-Type": "text/html"})

    with patch("requests.get", return_value=mock_resp):
        res = check_listing_refused(config, path="/")
        assert res["status_code"] == status
        assert res["listing_refused"] is refused


def test_check_listing_refused_transport_error() -> None:
    """A server that cannot be reached does not count as refusing listings."""
    with patch("requests.get", side_effect=requests.ConnectionError("Connection refused")):
        res = check_listing_refused(ArtifactsConfig(host="10.0.1.50"), path="/")
    assert res == {"status_code": -1, "listing_refused": False, "error": "Connection refused"}


@pytest.mark.parametrize(
    ("status", "origin", "allowed"),
    [
        (200, "*", True),
        (204, "https://dashboard.testing-farm.io", True),
        (200, "", False),
        (200, "https://other.example.com", False),
        (301, "*", False),
        (403, "*", False),
        (405, "*", False),
        (500, "*", False),
    ],
)
def test_check_cors_headers(status: int, origin: str, allowed: bool) -> None:
    """The viewer's cross-origin GET must succeed; headers on an error response do not pass."""
    config = ArtifactsConfig(host="10.0.1.50")
    mock_resp = MagicMock(status_code=status, headers={"Access-Control-Allow-Origin": origin})

    with patch("requests.get", return_value=mock_resp) as get, patch(
        "requests.options", side_effect=AssertionError("CORS lifecheck must use the viewer's GET path")
    ):
        res = check_cors_headers(config, path="/")
        assert res["status_code"] == status
        assert res["cors_ok"] is allowed
        assert res["allow_origin"] == origin
        get.assert_called_once_with(
            "https://10.0.1.50:443/",
            headers={"Origin": "https://dashboard.testing-farm.io"},
            timeout=config.request_timeout,
            verify=True,
        )


@pytest.mark.parametrize("reason", ["hostname mismatch", "certificate has expired", "unknown issuer"])
def test_tls_verification_failure(reason: str) -> None:
    """The standard TLS context verifies the target hostname and rejects invalid certificates."""
    context = ssl.create_default_context()
    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED
    with patch("socket.create_connection") as connection, patch(
        "ssl.create_default_context", return_value=context
    ), patch.object(context, "wrap_socket", side_effect=ssl.SSLCertVerificationError(reason)) as wrap:
        res = check_https_tls("artifacts.redhat.testing.farm")
        assert res["tls_valid"] is False
        assert reason in res["error"]
        wrap.assert_called_once_with(
            connection.return_value.__enter__.return_value,
            server_hostname="artifacts.redhat.testing.farm",
        )


MOUNT = "/var/mnt/artifacts"


def _findmnt(target: str = MOUNT, fstype: str = "nfs4", options: str = "ro,vers=4.1,_netdev") -> str:
    """findmnt JSON for a single filesystem."""
    return json.dumps({"filesystems": [{
        "target": target, "fstype": fstype, "source": "127.0.0.1:/", "options": options,
    }]})


def _mount_command_result(command: list[str], descriptor: str, options: str = "ro,vers=4.1,_netdev") -> subprocess.CompletedProcess[str]:
    """Model the image: S3 Files mounted read-only by artifacts.service from cloud-init settings."""
    remote = command[-1]
    if "readlink" in remote:
        stdout = f"{MOUNT}\n"
    elif "findmnt --json" in remote:
        stdout = _findmnt(options=options)
    elif "systemctl show" in remote and "/etc/sysconfig/artifacts" in remote:
        stdout = descriptor
    else:
        raise AssertionError(f"Unexpected mount inspection: {remote}")
    return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ("", "", True),
        ("ARTIFACTS_FILESYSTEM_ID=fs-0963344dcd0f605ed", "ARTIFACTS_FILESYSTEM_ID=fs-00000000000000000", False),
        ("ARTIFACTS_MOUNT_TARGET_IP=10.31.10.250", "ARTIFACTS_MOUNT_TARGET_IP=10.31.10.251", False),
        ("ARTIFACTS_MOUNT_TARGET_IP=10.31.10.250\n", "", False),
        ("ARTIFACTS_MOUNT_TARGET_IP=10.31.10.250", "ARTIFACTS_MOUNT_TARGET_IP=10.31.10.250\nARTIFACTS_MOUNT_TARGET_IP=10.31.10.251", False),
        ("ARTIFACTS_MOUNT_TARGET_IP=10.31.10.250", "ARTIFACTS_MOUNT_TARGET_IP=10.31.10.251\nARTIFACTS_MOUNT_TARGET_IP=10.31.10.250", True),
        ("ARTIFACTS_MOUNT_TARGET_IP=10.31.10.250", "# ARTIFACTS_MOUNT_TARGET_IP=10.31.10.250", False),
        ("LoadState=loaded", "LoadState=masked", False),
        ("ActiveState=active", "ActiveState=failed", False),
        ("UnitFileState=enabled", "UnitFileState=disabled", False),
        ("UnitFileState=enabled", "UnitFileState=enabled-runtime", False),
        ("--- storage settings ---", "missing storage settings", False),
    ],
)
def test_mount_verifies_storage_backend(
    storage_service_descriptor: str, before: str, after: str, expected: bool,
) -> None:
    """A healthy mount comes from an active, enabled artifacts.service with the expected settings."""
    config = ArtifactsConfig(filesystem_id="fs-0963344dcd0f605ed", mount_target_ip="10.31.10.250")
    descriptor = storage_service_descriptor.replace(before, after) if before else storage_service_descriptor
    with patch("subprocess.run", side_effect=lambda command, **kwargs: _mount_command_result(command, descriptor)) as run:
        result = check_mount_status(config)

    assert result["mount_present"] is True
    assert result["read_only"] is True
    assert result["expected_backend"] is expected
    backend = run.call_args_list[-1].args[0][-1]
    assert "artifacts.service" in backend
    assert "cat /etc/sysconfig/artifacts" in backend


@pytest.mark.parametrize(
    ("options", "read_only"),
    [
        ("ro,vers=4.1,_netdev", True),
        ("ro", True),
        ("rw,vers=4.1,_netdev", False),
        ("vers=4.1,errors=remount-ro", False),
        ("", False),
    ],
)
def test_mount_reports_read_only_option(options: str, read_only: bool) -> None:
    """Only an explicit `ro` mount option counts; a substring such as `remount-ro` does not."""
    with patch("subprocess.run", side_effect=[
        subprocess.CompletedProcess([], 0, stdout=f"{MOUNT}\n", stderr=""),
        subprocess.CompletedProcess([], 0, stdout=_findmnt(options=options), stderr=""),
    ]):
        result = check_mount_status(ArtifactsConfig())

    assert result["mount_present"] is True
    assert result["read_only"] is read_only
    if not read_only:
        assert "read-write" in result["stderr"]


@pytest.mark.parametrize("timed_out", [False, True])
def test_backend_inspection_failure_cannot_pass(storage_service_descriptor: str, timed_out: bool) -> None:
    """Partial valid output cannot hide an SSH error or timeout."""
    config = ArtifactsConfig(filesystem_id="fs-0963344dcd0f605ed", mount_target_ip="10.31.10.250")
    failure = (
        subprocess.TimeoutExpired("ssh", 1, output=storage_service_descriptor)
        if timed_out else subprocess.CompletedProcess([], 1, stdout=storage_service_descriptor, stderr="Inspection failed")
    )
    with patch("subprocess.run", side_effect=[
        _mount_command_result(["readlink"], storage_service_descriptor),
        _mount_command_result(["findmnt --json"], storage_service_descriptor),
        failure,
    ]):
        result = check_mount_status(config)

    assert result["mount_present"] is True
    assert result["expected_backend"] is False


def test_mount_accepts_remote_canonical_path() -> None:
    """A valid mount is not rejected because the configured path is an alias of /var/mnt."""
    with patch("subprocess.run", side_effect=[
        subprocess.CompletedProcess([], 0, stdout=f"{MOUNT}\n", stderr=""),
        subprocess.CompletedProcess([], 0, stdout=_findmnt(), stderr=""),
    ]):
        result = check_mount_status(ArtifactsConfig(mount_point="/mnt/artifacts"))

    assert result["mount_present"] is True
    assert result["mount_point"] == "/mnt/artifacts"
    assert result["canonical_mount_point"] == MOUNT


@pytest.mark.parametrize(
    ("fstype", "target", "expected"),
    [
        ("nfs", MOUNT, False),
        ("nfs4", MOUNT, True),
        ("xfs", MOUNT, False),
        ("ext4", MOUNT, False),
        ("autofs", MOUNT, False),
        ("nfs4", "/var/mnt/another-store", False),
    ],
)
def test_mount_requires_nfs_at_configured_target(fstype: str, target: str, expected: bool) -> None:
    """Only an NFSv4 filesystem at the resolved mount point is accepted."""
    with patch("subprocess.run", side_effect=[
        subprocess.CompletedProcess([], 0, stdout=f"{MOUNT}\n", stderr=""),
        subprocess.CompletedProcess([], 0, stdout=_findmnt(target=target, fstype=fstype), stderr=""),
    ]):
        res = check_mount_status(ArtifactsConfig())

    assert res["mount_present"] is expected


@pytest.mark.parametrize("stdout", ["not JSON", "[]", "{}", '{"filesystems": []}'])
def test_mount_rejects_invalid_or_missing_filesystem_data(stdout: str) -> None:
    """Malformed or empty findmnt output cannot be accepted as a mount."""
    with patch("subprocess.run", side_effect=[
        subprocess.CompletedProcess([], 0, stdout=f"{MOUNT}\n", stderr=""),
        subprocess.CompletedProcess([], 0, stdout=stdout, stderr=""),
    ]):
        res = check_mount_status(ArtifactsConfig())

    assert res["mount_present"] is False


def test_mount_inspection_quotes_the_mount_point() -> None:
    """Inspect the mounted directory before findmnt, with the path quoted for the remote shell."""
    config = ArtifactsConfig(mount_point="/var/mnt/artifacts store")
    with patch("subprocess.run", side_effect=[
        subprocess.CompletedProcess([], 0, stdout=f"{config.mount_point}\n", stderr=""),
        subprocess.CompletedProcess([], 0, stdout=_findmnt(target=config.mount_point), stderr=""),
    ]) as run:
        res = check_mount_status(config)

    assert res["mount_present"] is True
    inspection = run.call_args_list[1].args[0][-1]
    assert "stat -- '/var/mnt/artifacts store/.'" in inspection
    assert inspection.index("stat ") < inspection.index("findmnt ")
    assert "--mountpoint '/var/mnt/artifacts store'" in inspection


@pytest.mark.parametrize("timed_out", [False, True])
def test_mount_rejects_failed_inspection(timed_out: bool) -> None:
    """A failed or timed-out SSH command cannot prove an NFS mount, even with partial JSON."""
    with patch("subprocess.run") as run:
        failure = (
            subprocess.TimeoutExpired("ssh", 1, output=_findmnt())
            if timed_out else subprocess.CompletedProcess([], 255, stdout=_findmnt(), stderr="Connection closed")
        )
        run.side_effect = [subprocess.CompletedProcess([], 0, stdout=f"{MOUNT}\n", stderr=""), failure]
        res = check_mount_status(ArtifactsConfig())

    assert res["mount_present"] is False


def test_get_boot_id_and_reboot_and_wait_mocked(tmp_path: Path) -> None:
    """Wait through an unchanged boot ID and SSH downtime, then verify NFS recovery."""
    config = ArtifactsConfig(allow_reboot=True, reboot_timeout=30, reboot_poll_interval=1)
    old_boot_id = "11111111-1111-1111-1111-111111111111"
    new_boot_id = "22222222-2222-2222-2222-222222222222"

    with patch("subprocess.run", side_effect=[
        subprocess.CompletedProcess([], 0, stdout="", stderr=""),
        subprocess.CompletedProcess([], 0, stdout=old_boot_id, stderr=""),
        subprocess.CompletedProcess([], 255, stdout="", stderr="Connection refused"),
        subprocess.CompletedProcess([], 0, stdout=new_boot_id, stderr=""),
        subprocess.CompletedProcess([], 0, stdout=f"{MOUNT}\n", stderr=""),
        subprocess.CompletedProcess([], 0, stdout=_findmnt(), stderr=""),
    ]), patch("time.sleep"):
        ok, boot_id = reboot_and_wait(config, old_boot_id, log_dir=tmp_path)

    assert ok is True
    assert boot_id == new_boot_id


def test_reboot_waits_for_storage_service(storage_service_descriptor: str) -> None:
    """A changed boot ID is not enough until artifacts.service has mounted the expected backend."""
    config = ArtifactsConfig(
        allow_reboot=True, reboot_timeout=60, reboot_poll_interval=1,
        filesystem_id="fs-0963344dcd0f605ed", mount_target_ip="10.31.10.250",
    )
    unit_checks = 0

    def transport(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal unit_checks
        remote = command[-1]
        if "systemctl reboot" in remote:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if "boot_id" in remote:
            return subprocess.CompletedProcess(command, 0, stdout="new-boot\n", stderr="")
        descriptor = storage_service_descriptor
        if "systemctl show" in remote:
            unit_checks += 1
            if unit_checks == 1:
                descriptor = descriptor.replace("ActiveState=active", "ActiveState=inactive")
        return _mount_command_result(command, descriptor)

    with patch("subprocess.run", side_effect=transport), patch("time.sleep"), patch(
        "time.time", side_effect=itertools.count(),
    ), patch("time.monotonic", side_effect=itertools.count()):
        assert reboot_and_wait(config, "old-boot") == (True, "new-boot")

    assert unit_checks == 2


def test_run_command_propagates_local_errors() -> None:
    """A missing or unusable local executable is not a remote command failure."""
    with patch("subprocess.run", side_effect=FileNotFoundError("ssh executable missing")):
        with pytest.raises(FileNotFoundError, match="ssh executable missing"):
            run_command(["ssh", "example"])


def test_reboot_propagates_permanent_local_errors() -> None:
    """Local failures while polling must not be misreported as a server reboot timeout."""
    config = ArtifactsConfig(allow_reboot=True, reboot_timeout=10, reboot_poll_interval=1)
    with patch("subprocess.run", side_effect=[
        subprocess.CompletedProcess([], 0, stdout="", stderr=""),
        PermissionError("cannot execute ssh"),
    ]), patch("time.sleep"), patch("time.time", side_effect=itertools.count()), patch(
        "time.monotonic", side_effect=itertools.count(),
    ):
        with pytest.raises(PermissionError, match="cannot execute ssh"):
            reboot_and_wait(config, "old-boot-id")


@pytest.mark.parametrize(("fstype", "options"), [("xfs", "ro"), ("autofs", "ro"), ("nfs4", "rw")])
def test_reboot_requires_read_only_nfs_recovery(fstype: str, options: str) -> None:
    """A changed boot ID alone is insufficient without the read-only NFS mount."""
    config = ArtifactsConfig(allow_reboot=True, reboot_timeout=20, reboot_poll_interval=1)

    def remote_response(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "boot_id" in command[-1]:
            stdout = "new-boot-id\n"
        elif "readlink" in command[-1]:
            stdout = f"{config.mount_point}\n"
        elif "findmnt" in command[-1]:
            stdout = _findmnt(target=config.mount_point, fstype=fstype, options=options)
        else:
            stdout = ""
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    with patch("subprocess.run", side_effect=remote_response), patch("time.sleep"), patch(
        "time.time", side_effect=itertools.count(),
    ), patch("time.monotonic", side_effect=itertools.count()):
        ok, boot_id = reboot_and_wait(config, "old-boot-id")

    assert ok is False
    assert boot_id == "new-boot-id"


def test_reboot_timeout_preserves_last_failure(caplog: pytest.LogCaptureFixture) -> None:
    """Timeout diagnostics distinguish an unchanged boot ID from an unreachable host."""
    config = ArtifactsConfig(allow_reboot=True, reboot_timeout=10, reboot_poll_interval=1)
    with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout="old-boot-id\n", stderr="")), patch(
        "time.sleep",
    ), patch("time.time", side_effect=itertools.count()), patch("time.monotonic", side_effect=itertools.count()):
        assert reboot_and_wait(config, "old-boot-id") == (False, "")

    assert "boot ID is unchanged" in caplog.text


def test_reboot_refused_without_allow_reboot() -> None:
    """Test that reboot_and_wait throws when allow_reboot is False."""
    config = ArtifactsConfig(allow_reboot=False)
    with pytest.raises(RuntimeError, match="Reboot testing is not enabled"):
        reboot_and_wait(config, "old-id")


def test_cleanup_probe_confined_path_safety(tmp_path: Path) -> None:
    """Test that cleanup refuses unsafe or traversal paths outside the probe namespace."""
    config = ArtifactsConfig(probe_namespace="probe-lifecheck", s3_bucket="artifact-test-bucket")
    client = MagicMock()

    # Unsafe traversal path
    unsafe_probe = ProbePayload(
        probe_id="bad",
        created_at="now",
        relative_dir="probe-lifecheck/../etc",
        filename="passwd",
        content="",
        content_sha256="",
    )
    assert cleanup_probe(config, unsafe_probe, log_dir=tmp_path, client=client) is False
    client.delete_object.assert_not_called()

    # Valid probe path
    valid_probe = create_probe(namespace="probe-lifecheck")
    assert cleanup_probe(config, valid_probe, log_dir=tmp_path, client=client) is True
    client.delete_object.assert_called_once_with(Bucket="artifact-test-bucket", Key=valid_probe.key)
