variable "aws_profile" {
  description = "AWS CLI profile for the Dream It Ship It account (847547470418). A profile, not env keys, because the S3 backend reads AWS_ACCESS_KEY_ID for MinIO."
  type        = string
}

variable "attach_domain" {
  description = "Attach docs.pdlab.dev to the distribution. Leave false for the first apply, then set true once the ACM validation record exists in Cloudflare (environments/homelab, cloudflare-docs.tf). The apply then waits for the certificate."
  type        = bool
  default     = false
}
