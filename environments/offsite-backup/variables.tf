variable "aws_profile" {
  description = "AWS CLI profile for the Dream It Ship It account (847547470418). A profile, not env keys, because the S3 backend reads AWS_ACCESS_KEY_ID for MinIO."
  type        = string
}

variable "aws_region" {
  type    = string
  default = "us-east-2"
}

variable "retention_days" {
  description = "Days a backup stays before S3 expires it. Daily objects of a few MB each make this a cost of cents."
  type        = number
  default     = 35
}

variable "lock_days" {
  description = "Days S3 Object Lock holds each object version (GOVERNANCE). Keep it under retention_days."
  type        = number
  default     = 14
  validation {
    condition     = var.lock_days >= 1 && var.lock_days < var.retention_days
    error_message = "lock_days must be at least 1 and less than retention_days."
  }
}
