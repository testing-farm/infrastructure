# Include terragrunt.hcl from the parent folder
include "root" {
  path = find_in_parent_folders()
}

terraform {
  source = "tfr:///terraform-aws-modules/security-group/aws//?version=5.1.2"
}

locals {
  aws_tags = {
    # Authorization tag required by the network and compute deployment policies
    StorageBackend = "testing-farm-artifacts-redhat"
    # Legacy reporting tags
    AppCode          = "TFT-001"
    ServiceOwner     = "TFT"
    ServiceName      = "TestingFarm"
    ServiceComponent = "SecurityGroup"
    ServicePhase     = "Prod"
    # Red Hat IT unified tagging policy
    app-code          = "TFT-001"
    service-owner     = "TFT"
    service-name      = "TestingFarm"
    service-component = "SecurityGroup"
    service-phase     = "prod"
    map-migrated      = "migZZ8SDMVO5T"
  }
}

# Override provider generator to target the Red Hat AWS account in us-east-1
generate "provider" {
  path      = "provider.tf"
  if_exists = "overwrite_terragrunt"
  contents  = <<EOF
provider "aws" {
  profile             = "redhat_us_east_1_artifacts_deploy"
  region              = "us-east-1"
  allowed_account_ids = ["727920394381"]

  default_tags {
    tags = jsondecode(<<TAGS_EOF
${jsonencode(local.aws_tags)}
TAGS_EOF
)
  }
}
EOF
}

dependency "storage" {
  config_path = "../storage"

  mock_outputs = {
    vpc_id = "mock-vpc-id"
  }

  mock_outputs_merge_strategy_with_state  = "shallow"
  mock_outputs_allowed_terraform_commands = ["validate", "plan", "init"]
}

inputs = {
  name        = "testing_farm_production_artifacts_redhat"
  description = "Security group for Testing Farm Red Hat artifacts server"
  vpc_id      = dependency.storage.outputs.vpc_id

  # Use the existing RH private-network access model for clients and administrators.
  # The instance has no public IP; allow only the frontend ports, not all worker SG traffic.
  ingress_cidr_blocks = ["0.0.0.0/0"]
  ingress_rules       = ["ssh-tcp", "http-80-tcp", "https-443-tcp"]

  # Explicitly allow required outbound services for AWS API, package/image updates, DNS, and NTP.
  # NFS egress to the S3 Files mount target lives in the storage client SG, NFS egress to the
  # legacy NetApp below.
  egress_rules       = ["https-443-tcp", "http-80-tcp", "dns-udp", "dns-tcp", "ntp-udp"]
  egress_cidr_blocks = ["0.0.0.0/0"]

  # Legacy NetApp export ntap-rdu2-c01-eng01-nfs01b.storage.rdu2.redhat.com:/engineering_ci_pipeline_rhel8_nfs
  # (export rule UR0325969 for 10.31.11.198). NFSv3 with nolock and mountproto=tcp needs only these ports.
  egress_with_cidr_blocks = [
    for port, name in { 111 = "rpcbind", 635 = "mountd", 2049 = "nfs" } : {
      from_port             = port
      to_port               = port
      protocol              = "tcp"
      cidr_blocks           = "10.11.141.112/32"
      description           = "Legacy NetApp ${name}"
    }
  ]
}
