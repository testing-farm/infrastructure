# Apply the release-only selector before choosing the newest image; MR uploads are not eligible.
data "aws_ami" "artifacts" {
  most_recent = true
  owners      = ["self"]
  name_regex  = var.ami_name_regex

  filter {
    name   = "name"
    values = [var.ami_name]
  }

  filter {
    name   = "state"
    values = ["available"]
  }
}

# The primary interface outlives the instance, so the private IP behind the A record
# survives instance replacement. AWS assigns the address once, when the interface is created.
resource "aws_network_interface" "artifacts" {
  description     = "Primary interface of ${var.name}"
  subnet_id       = var.subnet_id
  security_groups = var.vpc_security_group_ids

  tags = {
    Name = var.name
  }

  lifecycle {
    prevent_destroy = true
  }
}

# tfsec cannot see Terragrunt inputs: the leaf sets `http_tokens = "required"` and an encrypted root volume.
#tfsec:ignore:aws-ec2-enforce-http-token-imds
#tfsec:ignore:aws-ec2-enable-at-rest-encryption
module "instance" {
  source  = "terraform-aws-modules/ec2-instance/aws"
  version = "5.6.1"

  name          = var.name
  ami           = data.aws_ami.artifacts.id
  instance_type = var.instance_type
  key_name      = var.key_name

  # A newer AMI must not replace the server; updates run in place with `bootc switch`.
  # The newest AMI is used only when the instance is recreated.
  ignore_ami_changes = true

  # The subnet and security groups come from the interface. A pre-created interface
  # never gets a public IP.
  network_interface = [{
    device_index          = 0
    network_interface_id  = aws_network_interface.artifacts.id
    delete_on_termination = false
  }]

  # cloud-init writes the storage settings read by the image's `artifacts.service`.
  user_data = templatefile("${path.module}/user-data.yaml.tftpl", {
    filesystem_id   = var.filesystem_id
    mount_target_ip = var.mount_target_ip
  })

  enable_volume_tags   = var.enable_volume_tags
  iam_instance_profile = var.iam_instance_profile
  root_block_device    = var.root_block_device
  metadata_options     = var.metadata_options
}

# Preserve an existing instance's state address when introducing the AMI lookup wrapper.
moved {
  from = aws_instance.this
  to   = module.instance.aws_instance.this
}

# `ignore_ami_changes` switches the module to its `ignore_ami` instance resource.
moved {
  from = module.instance.aws_instance.this
  to   = module.instance.aws_instance.ignore_ami
}
