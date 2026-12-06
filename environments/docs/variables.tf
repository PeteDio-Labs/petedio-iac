variable "aws_profile" {
  description = "AWS CLI profile for the Dream It Ship It account (847547470418). A profile, not env keys, because the S3 backend reads AWS_ACCESS_KEY_ID for MinIO."
  type        = string
}

variable "attach_domain" {
  description = "Attach docs.pdlab.dev to the distribution. Leave false for the first apply, then set true once the ACM validation record exists in Cloudflare (environments/homelab, cloudflare-docs.tf). The apply then waits for the certificate."
  type        = bool
  default     = false
}

variable "origin_secret" {
  description = "The value CloudFront requires in the x-docs-origin header. It comes from environments/homelab: export TF_VAR_origin_secret=\"$(terraform -chdir=../homelab output -raw docs_origin_secret)\" before you plan or apply. Empty would publish the site to anyone with the cloudfront.net address, so this root refuses an empty value."
  type        = string
  sensitive   = true

  validation {
    condition     = length(var.origin_secret) >= 32
    error_message = "origin_secret is empty or short. Export TF_VAR_origin_secret from the homelab root's docs_origin_secret output (see README.md)."
  }
}
