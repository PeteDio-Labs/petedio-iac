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

# Cloudflare reads CLOUDFLARE_API_TOKEN from the environment. The Mac exports it from Vault for the apply.
provider "cloudflare" {}

# The origin boundary. CloudFront refuses a request without this secret in x-docs-origin, and a Cloudflare rule adds it
# to every request for docs.pdlab.dev after Access has checked the login, so the cloudfront.net address answers 403.
# The value sits in this state and in the CloudFront function. Rotate it with
# `terraform apply -replace=random_password.origin`: one apply updates both sides.
resource "random_password" "origin" {
  length  = 40
  special = false
}

resource "cloudflare_ruleset" "origin_header" {
  zone_id     = var.cloudflare_zone_id
  name        = "docs origin header"
  description = "Adds the origin secret to requests for the docs site."
  kind        = "zone"
  phase       = "http_request_late_transform"

  rules = [{
    action      = "rewrite"
    description = "Send x-docs-origin to CloudFront for docs.pdlab.dev."
    enabled     = true
    expression  = "(http.host eq \"docs.pdlab.dev\")"
    action_parameters = {
      headers = {
        "x-docs-origin" = {
          operation = "set"
          value     = random_password.origin.result
        }
      }
    }
  }]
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

  # CloudFront answers 403 unless the request carries the secret the rule above adds, so the cloudfront.net address is
  # no way around the login.
  origin_secret = random_password.origin.result

  attach_domain = var.attach_domain
  tags          = { project = "petedio-docs" }
}

output "bucket" { value = module.docs.bucket }
output "distribution_id" { value = module.docs.distribution_id }
output "cloudfront_domain" { value = module.docs.cloudfront_domain }
output "deploy_user_name" { value = module.docs.deploy_user_name }
output "acm_validation_records" { value = module.docs.acm_validation_records }
