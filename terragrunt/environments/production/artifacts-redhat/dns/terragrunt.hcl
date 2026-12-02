# Include terragrunt.hcl from the parent folder
include "root" {
  path = find_in_parent_folders()
}

terraform {
  source = "../../../../modules//artifacts-dns"
}

locals {
  aws_tags = {
    FedoraGroup      = "ci"
    ServiceOwner     = "TFT"
    ServiceName      = "Artifacts"
    ServiceComponent = "DNS"
    ServicePhase     = "Prod"
  }
}

# Override provider generator to target the Fedora AWS account in us-east-1 for Route53
generate "provider" {
  path      = "provider.tf"
  if_exists = "overwrite_terragrunt"
  contents  = <<EOF
provider "aws" {
  profile             = "fedora_us_east_1"
  region              = "us-east-1"
  allowed_account_ids = ["125523088429"]

  default_tags {
    tags = jsondecode(<<TAGS_EOF
${jsonencode(local.aws_tags)}
TAGS_EOF
)
  }
}
EOF
}

dependency "ec2" {
  config_path = "../ec2"

  mock_outputs = {
    private_ip = "10.0.0.1"
  }

  mock_outputs_merge_strategy_with_state  = "shallow"
  mock_outputs_allowed_terraform_commands = ["validate", "plan", "init"]
}

inputs = {
  # The existing `testing.farm` zone, which this repository does not manage.
  zone_id   = "Z03483601YAB0GHBRWO9"
  zone_name = "testing.farm"

  records_jsonencoded = jsonencode([
    {
      name = "artifacts.redhat"
      # NOTE (TFT-4797): Deliberately using an A record to EC2 private_ip instead of CNAME.
      # The artifact server is private-only (accessible via Red Hat / VPN network paths),
      # and VPN/internal clients cannot be assumed to resolve AWS-private hostnames.
      # A direct A record to the private IP avoids private DNS resolution issues.
      type = "A"
      ttl  = 60
      records = [
        dependency.ec2.outputs.private_ip,
      ]
    }
  ])
}
