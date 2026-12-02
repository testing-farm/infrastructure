"""Keep the EC2 user data aligned with the settings the image's artifacts.service reads."""

from pathlib import Path
import re

import yaml


ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "terragrunt/modules/artifacts-server"
LEAF = ROOT / "terragrunt/environments/production/artifacts-redhat/ec2/terragrunt.hcl"


def test_user_data_writes_storage_settings() -> None:
    """cloud-init writes /etc/sysconfig/artifacts with both values `mount-artifacts` requires."""
    template = (MODULE / "user-data.yaml.tftpl").read_text()
    rendered = template.replace("${filesystem_id}", "fs-0963344dcd0f605ed").replace("${mount_target_ip}", "10.31.10.250")
    assert template.startswith("#cloud-config\n")
    config = yaml.safe_load(rendered)
    (entry,) = config["write_files"]
    assert entry["path"] == "/etc/sysconfig/artifacts"
    assert entry["content"].splitlines() == [
        "ARTIFACTS_FILESYSTEM_ID=fs-0963344dcd0f605ed",
        "ARTIFACTS_MOUNT_TARGET_IP=10.31.10.250",
    ]


def test_user_data_comes_from_storage_outputs() -> None:
    """The values are the storage unit's outputs, never literals in the leaf."""
    source = LEAF.read_text()
    assert re.search(r"^\s*filesystem_id\s*=\s*dependency\.storage\.outputs\.file_system_id\s*$", source, re.MULTILINE)
    assert re.search(
        r"^\s*mount_target_ip\s*=\s*dependency\.storage\.outputs\.mount_target_ipv4_address\s*$", source, re.MULTILINE,
    )
