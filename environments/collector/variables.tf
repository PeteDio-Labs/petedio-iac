variable "aws_profile" {
  description = "AWS CLI profile for account 847547470418. A profile, not env keys, because the S3 backend reads AWS_ACCESS_KEY_ID for MinIO."
  type        = string
}

variable "aws_region" {
  description = "Region for the host, its network and its bucket."
  type        = string
  default     = "us-east-2"
}

variable "name" {
  description = "Prefix for resource names. A CI apply policy that names this root must match it."
  type        = string
  default     = "petedio-collector"
}

variable "permissions_boundary_arn" {
  description = "Boundary the host role must carry. scripts/seed-aws-ci.sh creates it."
  type        = string
}

variable "instance_type" {
  description = "Instance size. Loki and Prometheus for one lab fit a t4g.small."
  type        = string
  default     = "t4g.small"
}

variable "root_volume_gb" {
  description = "Size of the volume that holds Loki chunks and Prometheus blocks. Measure the lab's daily volume on 240 before you change it."
  type        = number
  default     = 30
}

variable "retention_days" {
  description = "Days Loki and Prometheus keep data. The collector is a standby, so it keeps less than the lab."
  type        = number
  default     = 14
}

variable "vpc_cidr" {
  description = "Network for the host. It does not overlap environments/authentik (10.72.0.0/24)."
  type        = string
  default     = "10.73.0.0/24"
}

variable "credit_expires" {
  description = "Value of the expires tag, the end of the AWS credits."
  type        = string
  default     = "2027-04-20"
}
