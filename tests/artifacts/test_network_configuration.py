"""Keep artifact frontend access aligned with the existing RH private-network model."""

from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[2]
DEPLOYMENT = ROOT / "terragrunt/environments/production/artifacts-redhat"
MODULE = ROOT / "terragrunt/modules/artifacts-server"


def test_frontend_allows_direct_private_network_access() -> None:
    """Admit routed administrators/readers as well as workers, on only the frontend ports."""
    source = (DEPLOYMENT / "security-group/terragrunt.hcl").read_text()
    rules = re.search(r"^\s*ingress_rules\s*=\s*\[([^]]*)\]", source, re.MULTILINE)
    assert rules is not None, "Use direct frontend ingress rather than worker-only source-group membership"
    assert set(re.findall(r'"([^"]+)"', rules.group(1))) == {"ssh-tcp", "http-80-tcp", "https-443-tcp"}
    cidrs = re.search(r"^\s*ingress_cidr_blocks\s*=\s*\[([^]]*)\]", source, re.MULTILINE)
    assert cidrs is not None
    assert re.findall(r'"([^"]+)"', cidrs.group(1)) == ["0.0.0.0/0"]
    assert "ingress_with_source_security_group_id" not in source
    assert "ingress_ipv6_cidr_blocks" not in source


def test_frontend_instance_remains_private() -> None:
    """The broad IPv4 source rule relies on private routing, not an Internet-facing instance."""
    module = (MODULE / "main.tf").read_text()
    # A pre-created primary interface never gets a public IP; nothing may request one.
    assert "associate_public_ip_address" not in module
    assert "associate_public_ip_address" not in (DEPLOYMENT / "ec2/terragrunt.hcl").read_text()
    assert not re.search(r'resource\s+"aws_eip"', module)


def test_private_ip_survives_instance_replacement() -> None:
    """The A record points at a persistent interface, not at an address owned by the instance."""
    module = (MODULE / "main.tf").read_text()
    interface = re.search(r'resource\s+"aws_network_interface"\s+"artifacts"\s*\{(.*?)\n\}', module, re.DOTALL)
    assert interface is not None
    assert re.search(r"prevent_destroy\s*=\s*true", interface.group(1))
    assert re.search(r"security_groups\s*=\s*var\.vpc_security_group_ids", interface.group(1))
    assert re.search(r"network_interface_id\s*=\s*aws_network_interface\.artifacts\.id", module)
    assert re.search(r"delete_on_termination\s*=\s*false", module)
    assert re.search(
        r'output\s+"private_ip"\s*\{\s*value\s*=\s*aws_network_interface\.artifacts\.private_ip',
        (MODULE / "outputs.tf").read_text(),
    )


def test_new_ami_does_not_replace_the_server() -> None:
    """Image updates run in place with bootc; a new AMI applies only to a recreated instance."""
    assert re.search(r"^\s*ignore_ami_changes\s*=\s*true\s*$", (MODULE / "main.tf").read_text(), re.MULTILINE)


def test_legacy_netapp_egress_is_minimal() -> None:
    """Only rpcbind, mountd and NFS reach the legacy NetApp, and no other host gets its own egress."""
    source = (DEPLOYMENT / "security-group/terragrunt.hcl").read_text()
    rules = re.search(r"^\s*egress_with_cidr_blocks\s*=\s*\[(.*?)\n\s*\]", source, re.MULTILINE | re.DOTALL)
    assert rules is not None, "Allow NFS egress to the legacy NetApp"
    ports = re.search(r"for\s+port\s*,\s*name\s+in\s*\{([^}]*)\}", rules.group(1))
    assert ports is not None
    assert {int(port) for port in re.findall(r"(\d+)\s*=", ports.group(1))} == {111, 635, 2049}
    assert re.search(r'protocol\s*=\s*"tcp"', rules.group(1))
    assert re.findall(r'"(\d+\.\d+\.\d+\.\d+/32)"', source) == ["10.11.141.112/32"]


def test_runbook_does_not_require_a_worker_jump() -> None:
    """The runbook describes the intended direct access, not an administrative workaround."""
    source = (DEPLOYMENT / "README.adoc").read_text()
    assert "ProxyJump" not in source
    assert "jump worker" not in source
    assert "current frontend SG permits worker-SG sources only" not in source
    assert "0.0.0.0/0" in source
