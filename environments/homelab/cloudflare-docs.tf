# DNS and the login for docs.pdlab.dev, the docs site on CloudFront (environments/docs).
#
# The zone lives in Cloudflare, the site in AWS. Cloudflare proxies docs.pdlab.dev to CloudFront and Access
# asks for an Authentik login first, so only Pedro reads it. The rollout order is in environments/docs/README.md.
#
# The Access application exists before the proxied record, so the hostname never answers ungated.

locals {
  # Outputs of environments/docs (identifiers, not secrets). Filled from the environments/docs outputs of step 1 (PET-988).
  docs_cloudfront_domain = "d20y873k9v2mz4.cloudfront.net"
  docs_acm_validation = {
    name  = "_b4b19e38322da0491052c02dc818c7df.docs.pdlab.dev"
    value = "_3409298b80ce09f729b88245dba9cafb.wzccmgtwzk.acm-validations.aws"
  }
}

variable "docs_site_live" {
  description = "Point docs.pdlab.dev at CloudFront. Needs environments/docs applied with attach_domain = true, because CloudFront answers 403 for a host it has no alias for. The zone's SSL mode must be Full (strict)."
  type        = bool
  default     = true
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

# The origin boundary lives in environments/docs: it makes the origin secret, puts it in the CloudFront function and
# adds it to requests through a Cloudflare rule, in one apply. See environments/docs/README.md.
