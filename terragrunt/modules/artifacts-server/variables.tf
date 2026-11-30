variable "name" {
  description = "Name of the artifact server instance"
  type        = string
}

variable "ami_name" {
  description = "AMI name pattern selecting the newest available artifact-server release"
  type        = string
}

variable "ami_name_regex" {
  description = "Anchored release-only AMI name expression, excluding MR and diagnostic uploads"
  type        = string
}

variable "instance_type" {
  description = "EC2 instance type"
  type        = string
}

variable "key_name" {
  description = "EC2 key-pair name for administrator SSH access"
  type        = string
}

variable "subnet_id" {
  description = "Subnet containing the S3 Files mount target"
  type        = string
}

variable "enable_volume_tags" {
  description = "Whether the EC2 module tags the instance's volumes"
  type        = bool
}

variable "iam_instance_profile" {
  description = "Instance profile supplied by the storage deployment"
  type        = string
}

variable "vpc_security_group_ids" {
  description = "Frontend and NFS client security groups, attached to the primary interface"
  type        = list(string)
}

variable "filesystem_id" {
  description = "S3 Files filesystem ID mounted by the image's artifacts.service"
  type        = string
}

variable "mount_target_ip" {
  description = "Private IPv4 address of the S3 Files mount target"
  type        = string
}

variable "root_block_device" {
  description = "Root volume configuration"
  type = list(object({
    encrypted   = bool
    volume_type = string
    volume_size = number
  }))
}

variable "metadata_options" {
  description = "Instance metadata service configuration"
  type = object({
    http_endpoint = string
    http_tokens   = string
  })
}
