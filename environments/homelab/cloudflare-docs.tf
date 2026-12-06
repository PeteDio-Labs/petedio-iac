# DNS and the login for docs.pdlab.dev, the docs site on CloudFront (environments/docs).
#
# The zone lives in Cloudflare, the site in AWS. Cloudflare proxies docs.pdlab.dev to CloudFront and Access
# asks for an Authentik login first, so only Pedro reads it. The rollout order is in environments/docs/README.md.
#
# The Access application exists before the proxied record, so the hostname never answers ungated.

locals {
  # Outputs of environments/docs (identifiers, not secrets). Empty until step 1 of the rollout has run.
  docs_cloudfront_domain = ""
  docs_acm_validation = {
    name  = ""
    value = ""
  }
}

variable "docs_site_live" {
  description = "Point docs.pdlab.dev at CloudFront. Keep false until environments/docs has attach_domain = true, because CloudFront answers 403 for a host it has no alias for."
  type        = bool
  default     = false
}

# ACM proves ownership of docs.pdlab.dev by this CNAME. It stays unproxied, and it stays after issuance:
# ACM re-reads it to renew the certificate.
resource "cloudflare_dns_record" "docs_acm_validation" {
  count = local.docs_acm_validation.name != "" ? 1 : 0

  zone_id = local.cloudflare_zone_id
  name    = local.docs_acm_validation.name
  type    = "CNAME"
  content = local.docs_acm_validation.value
  ttl     = 300
  proxied = false
  comment = "ACM DNS validation for the docs site certificate."
}

# access_emails is the whole authorization boundary: keep it to Pedro alone, because the site publishes vault notes.
resource "cloudflare_zero_trust_access_policy" "docs" {
  account_id       = local.cloudflare_account_id
  name             = "docs.pdlab.dev - allow"
  decision         = "allow"
  session_duration = "24h"
  include          = [{ email = { email = "pedelgadillo@gmail.com" } }]
}

resource "cloudflare_zero_trust_access_application" "docs" {
  zone_id                   = local.cloudflare_zone_id
  name                      = "docs.pdlab.dev"
  domain                    = "docs.pdlab.dev"
  type                      = "self_hosted"
  session_duration          = "24h"
  allowed_idps              = [cloudflare_zero_trust_access_identity_provider.authentik.id]
  auto_redirect_to_identity = true
  policies                  = [{ id = cloudflare_zero_trust_access_policy.docs.id }]
}

# Proxied, so Access sits in front. Cloudflare presents docs.pdlab.dev as the host, which the CloudFront alias and
# its certificate accept. Set the zone's SSL mode to Full (strict) before this record goes live.
resource "cloudflare_dns_record" "docs_site" {
  count = var.docs_site_live && local.docs_cloudfront_domain != "" ? 1 : 0

  zone_id = local.cloudflare_zone_id
  name    = "docs.pdlab.dev"
  type    = "CNAME"
  content = local.docs_cloudfront_domain
  ttl     = 1 # required to be 1 (automatic) when proxied
  proxied = true
  comment = "Docs site on CloudFront, behind Cloudflare Access."

  depends_on = [cloudflare_zero_trust_access_application.docs]
}

# The origin boundary. CloudFront refuses a request without this secret in x-docs-origin, and Cloudflare adds it to
# every request for docs.pdlab.dev, after Access has checked the login. The cloudfront.net address therefore answers 403.
# The value sits in this state, like the rest of the zone's config, and in the CloudFront function. Rotate it with
# `terraform apply -replace=random_password.docs_origin`, then apply environments/docs with the new value.
resource "random_password" "docs_origin" {
  length  = 40
  special = false
}

resource "cloudflare_ruleset" "docs_origin_header" {
  zone_id     = local.cloudflare_zone_id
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
          value     = random_password.docs_origin.result
        }
      }
    }
  }]
}

output "docs_origin_secret" {
  description = "The origin secret for environments/docs. Read it with terraform output -raw docs_origin_secret."
  value       = random_password.docs_origin.result
  sensitive   = true
}
