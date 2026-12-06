# Docs site hosting: S3 + CloudFront + a deploy-only IAM user, from modules/portfolio-site.
# The site is Astro Starlight (PeteDio-Labs/docs). It is private: Cloudflare Access gates docs.pdlab.dev
# (environments/homelab, cloudflare-docs.tf). Apply by hand from the Mac or 247; nothing here runs from CI.
# Rollout order is in README.md.
provider "aws" {
  region  = "us-east-2"
  profile = var.aws_profile
}

provider "aws" {
  alias   = "us_east_1" # CloudFront reads ACM certificates only from here
  region  = "us-east-1"
  profile = var.aws_profile
}

module "docs" {
  source = "../../modules/portfolio-site"
  providers = {
    aws           = aws
    aws.us_east_1 = aws.us_east_1
  }

  name        = "petedio-docs"
  domain_name = "docs.pdlab.dev"
  github_repo = "PeteDio-Labs/docs"
  deploy_auth = "user"

  # Starlight writes folders (/guide/index.html) and one inline script for its theme switch.
  directory_urls      = true
  allow_inline_script = true

  # CloudFront answers 403 unless the request carries the secret Cloudflare adds, so the cloudfront.net address is no
  # way around the login.
  origin_secret = var.origin_secret

  attach_domain = var.attach_domain
  tags          = { project = "petedio-docs" }
}

output "bucket" { value = module.docs.bucket }
output "distribution_id" { value = module.docs.distribution_id }
output "cloudfront_domain" { value = module.docs.cloudfront_domain }
output "deploy_user_name" { value = module.docs.deploy_user_name }
output "acm_validation_records" { value = module.docs.acm_validation_records }
