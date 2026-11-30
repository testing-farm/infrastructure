"""Helpers and utilities for Testing Farm artifact server lifecheck."""

from __future__ import annotations

from contextlib import contextmanager
import dataclasses
import hashlib
import json
import logging
from pathlib import Path
import shlex
import socket
import ssl
import subprocess
import time
from typing import Any, Generator, Optional
import urllib.parse
import uuid

import boto3
from botocore.config import Config as AWSClientConfig
from botocore.exceptions import BotoCoreError, ClientError
from gluetool import GlueError
from gluetool.result import Result
from gluetool.utils import wait
import requests

logger = logging.getLogger(__name__)


@dataclasses.dataclass
class ArtifactsConfig:
    """Configuration for artifact server lifecheck tests.

    :param host: Artifact server hostname or IP address.
    :param private_ip: Expected private IP address of the server.
    :param http_port: Port for HTTP service.
    :param https_port: Port for HTTPS service.
    :param ssh_port: Port for SSH service.
    :param admin_user: Username for administrative SSH access (mount inspect, reboot).
    :param admin_key_path: Path to private SSH key for admin user.
    :param known_hosts_path: Independently verified SSH host keys (otherwise use SSH configuration).
    :param ca_cert_path: Path to custom CA certificate for TLS validation.
    :param mount_point: Read-only S3 Files mount served by nginx.
    :param s3_bucket: Backing bucket from deployment outputs, where probes are uploaded like worker artifacts.
    :param aws_profile: Optional AWS profile allowed to put and delete objects under the probe namespace.
    :param s3_sync_timeout: Maximum wait for an uploaded object to reach the mounted filesystem.
    :param filesystem_id: Expected S3 Files filesystem from deployment outputs.
    :param mount_target_ip: Expected mount-target IP from deployment outputs.
    :param s3_subdir: Directory inside a request served from S3 Files, `<request-id>/<dir>`.
    :param legacy_request: Request served only from the legacy NetApp.
    :param legacy_subdir: Directory inside ``legacy_request``.
    :param api_url: Testing Farm API the server asks whether a missing request exists.
    :param probe_namespace: Directory prefix under artifacts root for probe testing.
    :param request_timeout: Timeout in seconds for HTTP/HTTPS requests.
    :param ssh_timeout: Timeout in seconds for SSH commands.
    :param reboot_timeout: Max seconds to wait for reboot completion.
    :param reboot_poll_interval: Interval in seconds between reboot polling checks.
    :param allow_reboot: Whether reboot testing is explicitly authorized.
    :param is_live: Whether live infrastructure execution is enabled.
    :param artifact_dir: Directory where test logs and artifacts are preserved.
    """

    host: str = "artifacts.redhat.testing.farm"
    private_ip: Optional[str] = None
    http_port: int = 80
    https_port: int = 443
    ssh_port: int = 22
    admin_user: str = "cloud-user"
    admin_key_path: Optional[str] = None
    known_hosts_path: Optional[str] = None
    ca_cert_path: Optional[str] = None
    probe_namespace: str = "probe-lifecheck"
    request_timeout: float = 10.0
    ssh_timeout: float = 15.0
    reboot_timeout: int = 300
    reboot_poll_interval: int = 5
    mount_point: str = "/var/mnt/artifacts"
    filesystem_id: Optional[str] = None
    mount_target_ip: Optional[str] = None
    s3_subdir: str = "3a6f09cb-da44-4756-b746-191722aee97d/work-rhel-10e76frc0c"
    legacy_request: str = "a4d5f0d5-6162-4936-a5d0-8a1b26d335a8"
    legacy_subdir: str = "work-sanity01_fprn_"
    api_url: str = "https://api.testing-farm.io"
    s3_bucket: Optional[str] = None
    aws_profile: Optional[str] = None
    s3_sync_timeout: int = 300
    allow_reboot: bool = False
    is_live: bool = False
    artifact_dir: str = ".pytest/artifacts-lifecheck"


@dataclasses.dataclass
class ProbePayload:
    """Unique test probe file payload.

    :param probe_id: Unique UUID identifying this probe run.
    :param created_at: Timestamp when the probe was created.
    :param relative_dir: Relative folder under artifact store (e.g. probe-lifecheck/probe-<uuid>).
    :param filename: Probe file name.
    :param content: Text content of the probe file.
    :param content_sha256: Hex digest of SHA256 hash of probe content.
    """

    probe_id: str
    created_at: str
    relative_dir: str
    filename: str
    content: str
    content_sha256: str

    @property
    def key(self) -> str:
        """S3 object key, which is also the path under the served root."""
        return f"{self.relative_dir}/{self.filename}"


@dataclasses.dataclass
class CommandResult:
    """Result of an executed subprocess command.

    :param command: Executed command arguments (sanitized).
    :param exit_code: Subprocess exit code.
    :param stdout: Standard output string.
    :param stderr: Standard error string.
    :param duration_seconds: Elapsed execution time in seconds.
    :param timed_out: Whether execution timed out.
    """

    command: list[str]
    exit_code: int
    stdout: str
    stderr: str
    duration_seconds: float
    timed_out: bool = False


def sanitize_command(cmd: list[str]) -> list[str]:
    """Sanitize sensitive arguments from command list for safe logging.

    :param cmd: Command list.
    :returns: Sanitized command list.
    """
    sanitized: list[str] = []
    redact_next = False
    for arg in cmd:
        if redact_next:
            sanitized.append("[REDACTED]")
            redact_next = False
            continue
        if arg in ("-i", "--identity", "--password", "-p"):
            sanitized.append(arg)
            if arg in ("-i", "--identity", "--password"):
                redact_next = True
            continue
        sanitized.append(arg)
    return sanitized


def run_command(
    cmd: list[str],
    timeout: float = 30.0,
    cwd: Optional[Path | str] = None,
    log_dir: Optional[Path] = None,
    log_prefix: str = "cmd",
) -> CommandResult:
    """Execute a subprocess command with timeout and write sanitized output to log directory.

    :param cmd: Command arguments list.
    :param timeout: Timeout in seconds.
    :param cwd: Optional working directory for command execution.
    :param log_dir: Optional directory to store command stdout/stderr logs.
    :param log_prefix: Prefix for artifact log files.
    :returns: CommandResult instance.
    """
    start_time = time.monotonic()
    timed_out = False
    sanitized_cmd = sanitize_command(cmd)

    try:
        process = subprocess.run(
            cmd,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
        exit_code = process.returncode
        stdout = process.stdout
        stderr = process.stderr
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = -1
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout.decode("utf-8", errors="replace") if exc.stdout else "")
        stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr.decode("utf-8", errors="replace") if exc.stderr else "Command timed out")

    duration = time.monotonic() - start_time

    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        timestamp = int(time.time() * 1000)
        cmd_file = log_dir / f"{log_prefix}-{timestamp}.log"
        with open(cmd_file, "w", encoding="utf-8") as fh:
            fh.write(f"Command: {' '.join(sanitized_cmd)}\n")
            fh.write(f"Duration: {duration:.3f}s, Exit Code: {exit_code}, TimedOut: {timed_out}\n")
            fh.write("--- STDOUT ---\n")
            fh.write(stdout)
            fh.write("\n--- STDERR ---\n")
            fh.write(stderr)
            fh.write("\n")

    return CommandResult(
        command=sanitized_cmd,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        duration_seconds=duration,
        timed_out=timed_out,
    )


def create_probe(namespace: str = "probe-lifecheck") -> ProbePayload:
    """Generate a unique probe payload.

    :param namespace: Prefix directory under artifacts root.
    :returns: ProbePayload instance.
    """
    probe_id = str(uuid.uuid4())
    created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    relative_dir = f"{namespace}/probe-{probe_id}"
    filename = "probe.txt"

    raw_token = f"tft-lifecheck-probe-{probe_id}-{time.time_ns()}"
    content_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    content = (
        f"Testing Farm Artifact Server Lifecheck Probe\n"
        f"Probe ID: {probe_id}\n"
        f"Created At: {created_at}\n"
        f"Token: {raw_token}\n"
        f"SHA256: {content_hash}\n"
    )
    final_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()

    return ProbePayload(
        probe_id=probe_id,
        created_at=created_at,
        relative_dir=relative_dir,
        filename=filename,
        content=content,
        content_sha256=final_sha256,
    )


def resolve_dns(hostname: str) -> list[str]:
    """Resolve IPv4 addresses for a given hostname.

    :param hostname: Target hostname.
    :returns: List of resolved IPv4 address strings.
    """
    try:
        addrinfo = socket.getaddrinfo(hostname, None, socket.AF_INET, socket.SOCK_STREAM)
        return list({item[4][0] for item in addrinfo})
    except socket.gaierror as exc:
        logger.error(f"DNS resolution failed for {hostname}: {exc}")
        return []


def check_http_redirect(
    host: str,
    port: int = 80,
    timeout: float = 10.0,
    path: str = "/",
) -> dict[str, Any]:
    """Verify HTTP to HTTPS redirect behavior.

    :param host: Hostname or IP.
    :param port: HTTP port (default 80).
    :param timeout: Request timeout in seconds.
    :param path: Request path.
    :returns: Dictionary with status_code, location, and is_redirect_to_https.
    """
    url = f"http://{host}:{port}{path}"
    try:
        response = requests.get(url, timeout=timeout, allow_redirects=False)
        location = response.headers.get("Location", "")
        parsed = urllib.parse.urlparse(location)
        is_redirect_to_https = (
            response.status_code in (301, 302, 307, 308)
            and parsed.scheme == "https"
        )
        return {
            "status_code": response.status_code,
            "location": location,
            "is_redirect_to_https": is_redirect_to_https,
            "headers": dict(response.headers),
        }
    except requests.RequestException as exc:
        logger.error(f"HTTP redirect check failed for {url}: {exc}")
        return {
            "status_code": -1,
            "location": "",
            "is_redirect_to_https": False,
            "error": str(exc),
        }


def check_https_tls(
    host: str,
    port: int = 443,
    ca_cert: Optional[str] = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Verify the certificate chain and hostname with Python's standard TLS context.

    :param host: Target hostname.
    :param port: HTTPS port (default 443).
    :param ca_cert: Optional CA bundle path.
    :param timeout: Timeout in seconds.
    :returns: Dictionary with tls_valid, subject, san, and cert details.
    """
    context = ssl.create_default_context(cafile=ca_cert)
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with context.wrap_socket(sock, server_hostname=host) as ssock:
                cert = ssock.getpeercert()
                san_list = [entry[1] for entry in cert.get("subjectAltName", []) if entry[0] == "DNS"]
                return {
                    "tls_valid": True,
                    "version": ssock.version(),
                    "cipher": ssock.cipher(),
                    "subject": cert.get("subject"),
                    "subjectAltName": san_list,
                    "notAfter": cert.get("notAfter"),
                }
    except Exception as exc:
        logger.error(f"TLS check failed for {host}:{port}: {exc}")
        return {
            "tls_valid": False,
            "error": str(exc),
        }


def _build_ssh_cmd(
    port: int,
    key_path: Optional[str] = None,
    timeout: float = 15.0,
    known_hosts_path: Optional[str] = None,
) -> list[str]:
    """Build standardized SSH client command arguments.

    :param port: SSH port number.
    :param key_path: Optional private key path.
    :param timeout: Connection timeout in seconds.
    :param known_hosts_path: Optional independently verified known-hosts file.
    :returns: List of base SSH command tokens.
    """
    cmd = [
        "ssh",
        "-p", str(port),
        "-o", "StrictHostKeyChecking=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "ForwardAgent=no",
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={int(timeout)}",
    ]
    if key_path:
        cmd.extend(["-i", key_path])
    if known_hosts_path:
        # A reused multiplexed session would bypass the supplied host-key verification.
        cmd.extend(["-o", f"UserKnownHostsFile={known_hosts_path}",
                    "-o", "ControlMaster=no", "-o", "ControlPath=none"])
    return cmd


def s3_client(config: ArtifactsConfig) -> Any:
    """Create an S3 client for the configured profile, without SDK retries.

    :param config: Configuration containing the AWS profile and request timeout.
    :returns: boto3 S3 client.
    """
    return boto3.Session(profile_name=config.aws_profile).client(
        "s3",
        config=AWSClientConfig(
            connect_timeout=config.request_timeout,
            read_timeout=config.request_timeout,
            retries={"total_max_attempts": 1},
        ),
    )


def upload_probe_s3(
    config: ArtifactsConfig,
    probe: ProbePayload,
    log_dir: Optional[Path] = None,
    client: Any = None,
) -> None:
    """Upload a probe to the backing bucket, the same way workers upload artifacts.

    :param config: Configuration containing the bucket and AWS profile.
    :param probe: Probe to upload.
    :param log_dir: Directory for upload diagnostics.
    :param client: Optional SDK client at the external API boundary.
    :raises ValueError: If the bucket is not configured.
    :raises ClientError: If S3 rejects the upload.
    """
    if not config.s3_bucket:
        raise ValueError("Set --artifacts-s3-bucket to the deployment's backing bucket")
    client = client or s3_client(config)
    client.put_object(
        Bucket=config.s3_bucket,
        Key=probe.key,
        Body=probe.content.encode("utf-8"),
        ContentType="text/plain",
    )
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / f"s3-upload-{probe.probe_id}.log").open("a", encoding="utf-8") as log:
            log.write(f"{time.time():.3f} uploaded s3://{config.s3_bucket}/{probe.key}\n")


def fetch_probe_https(
    config: ArtifactsConfig,
    probe: ProbePayload,
    log_dir: Optional[Path] = None,
) -> tuple[int, str, float, bool]:
    """Perform a single HTTPS retrieval of an uploaded probe.

    :param config: ArtifactsConfig instance.
    :param probe: ProbePayload instance to retrieve.
    :param log_dir: Optional log directory for diagnostic artifacts.
    :returns: Tuple of (status_code, response_body, latency_ms, content_matches).
    """
    url = f"https://{config.host}:{config.https_port}/{probe.key}"
    verify: Any = config.ca_cert_path if config.ca_cert_path else True

    start_time = time.monotonic()
    status_code = -1
    response_body = ""
    content_matches = False

    try:
        response = requests.get(
            url,
            timeout=config.request_timeout,
            verify=verify,
            allow_redirects=True,
        )
        status_code = response.status_code
        response_body = response.text
        content_matches = (status_code == 200 and response_body == probe.content)
    except requests.RequestException as exc:
        logger.error(f"HTTPS fetch failed for {url}: {exc}")
        response_body = f"Fetch error: {exc}"

    latency_ms = (time.monotonic() - start_time) * 1000.0

    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        timestamp = int(time.time() * 1000)
        fetch_log = log_dir / f"https-fetch-{timestamp}.log"
        with open(fetch_log, "w", encoding="utf-8") as fh:
            fh.write(f"URL: {url}\n")
            fh.write(f"Status Code: {status_code}\n")
            fh.write(f"Latency: {latency_ms:.2f} ms\n")
            fh.write(f"Content Matches: {content_matches}\n")
            fh.write(f"Response Body:\n{response_body}\n")

    return status_code, response_body, latency_ms, content_matches


def wait_probe_https(
    config: ArtifactsConfig,
    probe: ProbePayload,
    log_dir: Optional[Path] = None,
) -> tuple[int, str, bool]:
    """Wait until an object uploaded to S3 is served over HTTPS from the mounted filesystem.

    S3 Files imports new objects asynchronously, so only ``404 Not Found`` is retried,
    up to ``s3_sync_timeout``. Any other answer, including a wrong body, ends the wait.

    :param config: ArtifactsConfig instance.
    :param probe: Probe uploaded with :py:func:`upload_probe_s3`.
    :param log_dir: Directory for per-attempt HTTPS diagnostics.
    :returns: Tuple of (status_code, response_body, content_matches) of the last attempt.
    """
    last: tuple[int, str, bool] = (-1, "", False)

    def check_probe() -> Result[bool, str]:
        nonlocal last
        status, body, _, matches = fetch_probe_https(config, probe, log_dir)
        last = (status, body, matches)
        if status == 404:
            return Result.Error(f"Probe {probe.key} is not yet visible on the mounted filesystem")
        return Result.Ok(True)

    try:
        wait("artifact probe S3 Files synchronization", check_probe, timeout=config.s3_sync_timeout, tick=5)
    except GlueError as exc:
        logger.error(f"Probe {probe.key} did not appear over HTTPS: {exc}")
    return last


def check_listing(
    config: ArtifactsConfig,
    path: str = "/",
) -> dict[str, Any]:
    """Request a directory and report whether nginx answered with a listing.

    A directory without an index.html is listed only on `?list=true` and answers 403
    otherwise: listing a directory on the S3 Files mount imports the metadata of every
    entry in it.

    :param config: ArtifactsConfig instance.
    :param path: Path of a directory, with the query string if any.
    :returns: Dictionary with status_code, listing, and headers.
    """
    url = f"https://{config.host}:{config.https_port}{path}"
    verify: Any = config.ca_cert_path if config.ca_cert_path else True

    try:
        response = requests.get(url, timeout=config.request_timeout, verify=verify)
        return {
            "status_code": response.status_code,
            "listing": response.status_code == 200 and "<title>Index of" in response.text,
            "headers": dict(response.headers),
        }
    except requests.RequestException as exc:
        return {
            "status_code": -1,
            "listing": False,
            "error": str(exc),
        }


def check_page(
    config: ArtifactsConfig,
    path: str,
    marker: str,
) -> dict[str, Any]:
    """Request a path and report its status and whether the body contains a marker.

    :param config: ArtifactsConfig instance.
    :param path: Path to request, with the query string if any.
    :param marker: Text to look for in the body.
    :returns: Dictionary with status_code, has_marker, and headers.
    """
    url = f"https://{config.host}:{config.https_port}{path}"
    verify: Any = config.ca_cert_path if config.ca_cert_path else True

    try:
        response = requests.get(url, timeout=config.request_timeout, verify=verify, allow_redirects=False)
        return {
            "status_code": response.status_code,
            "has_marker": marker in response.text,
            "headers": dict(response.headers),
        }
    except requests.RequestException as exc:
        return {
            "status_code": -1,
            "has_marker": False,
            "error": str(exc),
        }


def find_queued_request(config: ArtifactsConfig) -> Optional[str]:
    """Return the ID of a request the Testing Farm API reports as queued.

    :param config: ArtifactsConfig instance.
    :returns: Request ID, or None when nothing is queued.
    """
    response = requests.get(
        f"{config.api_url}/v0.1/requests", params={"state": "queued"}, timeout=config.request_timeout
    )
    response.raise_for_status()
    requests_queued = response.json()
    return requests_queued[0]["id"] if requests_queued else None


def check_cors_headers(
    config: ArtifactsConfig,
    path: str = "/",
) -> dict[str, Any]:
    """Verify the viewer's cross-origin HTTPS GET succeeds with the expected CORS header.

    :param config: ArtifactsConfig instance.
    :param path: Path to inspect.
    :returns: Dictionary with status_code, cors_ok, allow_origin, and headers.
    """
    url = f"https://{config.host}:{config.https_port}{path}"
    verify: Any = config.ca_cert_path if config.ca_cert_path else True
    headers = {"Origin": "https://dashboard.testing-farm.io"}

    try:
        response = requests.get(url, headers=headers, timeout=config.request_timeout, verify=verify)
        allow_origin = response.headers.get("Access-Control-Allow-Origin", "")
        return {
            "status_code": response.status_code,
            "allow_origin": allow_origin,
            "cors_ok": 200 <= response.status_code < 300 and allow_origin in ("*", headers["Origin"]),
            "headers": dict(response.headers),
        }
    except requests.RequestException as exc:
        return {
            "status_code": -1,
            "cors_ok": False,
            "error": str(exc),
        }


def run_admin_ssh_command(
    config: ArtifactsConfig,
    remote_cmd: str,
    log_dir: Optional[Path] = None,
    log_prefix: str = "admin-ssh",
) -> CommandResult:
    """Execute a command over administrative SSH.

    :param config: ArtifactsConfig instance.
    :param remote_cmd: Shell command to execute on the server.
    :param log_dir: Optional log directory.
    :param log_prefix: Prefix for log file.
    :returns: CommandResult.
    """
    ssh_cmd = _build_ssh_cmd(config.ssh_port, config.admin_key_path, config.ssh_timeout, config.known_hosts_path)
    cmd = [*ssh_cmd, f"{config.admin_user}@{config.host}", remote_cmd]
    return run_command(cmd, timeout=config.ssh_timeout, log_dir=log_dir, log_prefix=log_prefix)


def check_mount_status(
    config: ArtifactsConfig,
    mount_point: Optional[str] = None,
    log_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Inspect the read-only NFSv4 mount served by nginx.

    When expected backend IDs are supplied, also validate that the image's
    ``artifacts.service`` is loaded, active and enabled, and that the settings
    cloud-init wrote to ``/etc/sysconfig/artifacts`` name the expected backend.

    :param config: ArtifactsConfig instance.
    :param mount_point: Target mount point path (defaults to config.mount_point).
    :param log_dir: Optional log directory.
    :returns: Mount presence, read-only flag, backend match, canonical path, filesystem type, source and options.
    """
    target_mount = mount_point or config.mount_point
    resolved = run_admin_ssh_command(
        config,
        f"readlink -f -- {shlex.quote(target_mount)}",
        log_dir=log_dir,
        log_prefix="mount-resolve",
    )
    canonical_mount = resolved.stdout.strip()
    filesystems: list[dict[str, Any]] = []
    res = resolved
    error = resolved.stderr
    if resolved.exit_code == 0 and not resolved.timed_out and canonical_mount.startswith("/"):
        res = run_admin_ssh_command(
            config,
            f"stat -- {shlex.quote(canonical_mount + '/.')} >/dev/null && "
            f"findmnt --json --list --mountpoint {shlex.quote(canonical_mount)} "
            "--types nfs4 --output TARGET,FSTYPE,SOURCE,OPTIONS",
            log_dir=log_dir,
            log_prefix="mount-findmnt",
        )
        error = res.stderr
        if res.exit_code == 0 and not res.timed_out:
            try:
                mount_info = json.loads(res.stdout)
            except json.JSONDecodeError as exc:
                error = f"Invalid findmnt JSON for {target_mount}: {exc}"
            else:
                if isinstance(mount_info, dict) and isinstance(mount_info.get("filesystems"), list):
                    filesystems = mount_info["filesystems"]
                else:
                    error = f"Missing filesystem list in findmnt output for {target_mount}"
    else:
        error = error or f"Cannot resolve remote mount path {target_mount}"
        canonical_mount = ""

    filesystem = next((
        entry for entry in filesystems
        if isinstance(entry, dict)
        and entry.get("target") == canonical_mount
        and entry.get("fstype") == "nfs4"
    ), {})
    read_only = "ro" in str(filesystem.get("options", "")).split(",")
    expected_backend = False
    if filesystem and config.filesystem_id and config.mount_target_ip:
        descriptor = run_admin_ssh_command(
            config,
            "test -x /sbin/mount.s3files && rpm -q amazon-efs-utils >/dev/null && "
            "systemctl show --no-pager --property=LoadState,ActiveState,UnitFileState artifacts.service && "
            "printf '\\n--- storage settings ---\\n' && cat /etc/sysconfig/artifacts",
            log_dir=log_dir,
            log_prefix="mount-backend",
        )
        state_text, separator, settings_text = descriptor.stdout.partition("\n--- storage settings ---\n")
        if descriptor.exit_code == 0 and not descriptor.timed_out and separator:
            state = dict(line.split("=", 1) for line in state_text.splitlines() if "=" in line)
            # Like systemd's EnvironmentFile, the last assignment wins.
            settings = dict(
                line.strip().split("=", 1) for line in settings_text.splitlines()
                if "=" in line and not line.lstrip().startswith("#")
            )
            expected_backend = (
                state.get("LoadState") == "loaded"
                and state.get("ActiveState") == "active"
                and state.get("UnitFileState") == "enabled"
                and settings.get("ARTIFACTS_FILESYSTEM_ID") == config.filesystem_id
                and settings.get("ARTIFACTS_MOUNT_TARGET_IP") == config.mount_target_ip
            )
        if not expected_backend:
            error = descriptor.stderr or (
                "artifacts.service is not loaded, active and enabled, "
                "or /etc/sysconfig/artifacts does not name the expected S3 Files backend"
            )
    elif filesystem and not read_only:
        error = f"Storage at {canonical_mount} is mounted read-write: {filesystem.get('options', '')}"

    return {
        "mount_present": bool(filesystem),
        "read_only": read_only,
        "expected_backend": expected_backend,
        "fstype": filesystem.get("fstype", "unknown"),
        "source": filesystem.get("source", ""),
        "options": filesystem.get("options", ""),
        "mount_point": target_mount,
        "canonical_mount_point": canonical_mount,
        "stdout": res.stdout,
        "stderr": error,
    }


def get_boot_id(
    config: ArtifactsConfig,
    log_dir: Optional[Path] = None,
) -> str:
    """Retrieve kernel boot ID via admin SSH.

    :param config: ArtifactsConfig instance.
    :param log_dir: Optional log directory.
    :returns: Boot ID string or empty string on failure.
    """
    res = run_admin_ssh_command(
        config,
        "cat /proc/sys/kernel/random/boot_id",
        log_dir=log_dir,
        log_prefix="get-boot-id",
    )
    if res.exit_code == 0:
        return res.stdout.strip()
    logger.warning(f"Cannot read boot ID from {config.host} (exit {res.exit_code}): {res.stderr}")
    return ""


def reboot_and_wait(
    config: ArtifactsConfig,
    old_boot_id: str,
    log_dir: Optional[Path] = None,
) -> tuple[bool, str]:
    """Reboot over admin SSH and wait for a new boot ID and NFS mount.

    :param config: ArtifactsConfig instance.
    :param old_boot_id: Previous boot ID before reboot.
    :param log_dir: Optional log directory.
    :returns: Tuple of (reboot_success, new_boot_id).
    """
    if not config.allow_reboot:
        raise RuntimeError("Reboot testing is not enabled. Pass --artifacts-allow-reboot explicitly.")

    logger.info(f"Triggering reboot on {config.host} with initial boot ID: {old_boot_id}")
    run_admin_ssh_command(
        config,
        "sudo -n systemctl reboot || sudo -n reboot",
        log_dir=log_dir,
        log_prefix="trigger-reboot",
    )

    new_boot_id = ""

    def check_recovery() -> Result[str, str]:
        nonlocal new_boot_id
        boot_id = get_boot_id(config, log_dir=log_dir)
        if not boot_id:
            return Result.Error(f"Cannot read boot ID from {config.host}; see get-boot-id diagnostics")
        if boot_id == old_boot_id:
            return Result.Error(f"Host {config.host} boot ID is unchanged")

        new_boot_id = boot_id
        mount = check_mount_status(config, log_dir=log_dir)
        if not mount["mount_present"] or not mount["read_only"] or (
            config.filesystem_id and config.mount_target_ip and not mount["expected_backend"]
        ):
            return Result.Error(
                f"NFS mount {config.mount_point} has not recovered on {config.host} "
                f"(type {mount['fstype']}): {mount['stderr']}"
            )
        return Result.Ok(boot_id)

    try:
        wait(
            f"{config.host} reboot and NFS recovery",
            check_recovery,
            timeout=config.reboot_timeout,
            tick=config.reboot_poll_interval,
        )
    except GlueError as exc:
        logger.error(f"Reboot verification failed for {config.host}: {exc}")
        return False, new_boot_id

    logger.info(f"Host {config.host} rebooted with NFS and new boot ID: {new_boot_id}")
    return True, new_boot_id


def cleanup_probe(
    config: ArtifactsConfig,
    probe: ProbePayload,
    log_dir: Optional[Path] = None,
    client: Any = None,
) -> bool:
    """Targeted cleanup of the run's unique probe object only.

    Confined strictly to `probe.relative_dir` under `probe_namespace`. The server
    mounts the storage read-only, so the probe is removed from the bucket.

    :param config: ArtifactsConfig instance.
    :param probe: ProbePayload instance to delete.
    :param log_dir: Optional log directory.
    :param client: Optional SDK client at the external API boundary.
    :returns: True if cleanup succeeded, False otherwise.
    """
    # Strict path check: relative_dir must live under the configured probe_namespace and not contain traversal
    if not probe.relative_dir.startswith(f"{config.probe_namespace}/") or ".." in probe.relative_dir:
        logger.error(f"Refusing to cleanup invalid probe path: {probe.relative_dir}")
        return False
    if not config.s3_bucket:
        logger.error(f"Cannot clean probe {probe.key}: no S3 bucket configured")
        return False

    try:
        (client or s3_client(config)).delete_object(Bucket=config.s3_bucket, Key=probe.key)
    except (BotoCoreError, ClientError) as exc:
        logger.warning(f"Probe cleanup failed for {probe.key}: {exc}")
        diagnostic = f"cleanup failed: {exc}"
        result = False
    else:
        diagnostic = "deleted"
        result = True
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / f"cleanup-probe-{probe.probe_id}.log").open("a", encoding="utf-8") as log:
            log.write(f"{time.time():.3f} s3://{config.s3_bucket}/{probe.key}: {diagnostic}\n")
    return result


@contextmanager
def cleanup_probe_on_exit(
    config: ArtifactsConfig,
    probe: ProbePayload,
    log_dir: Optional[Path] = None,
) -> Generator[None, None, None]:
    """Confine cleanup to an owned probe even when upload or later checks fail.

    :param config: ArtifactsConfig instance.
    :param probe: Probe to clean, including one whose upload failed.
    :param log_dir: Directory for complete cleanup diagnostics.
    :raises GlueError: If cleanup fails; a lifecheck must not silently leave data.
    """
    try:
        yield
    finally:
        if not cleanup_probe(config, probe, log_dir):
            raise GlueError(f"Cannot clean owned probe {probe.relative_dir}; see cleanup-probe diagnostics")
