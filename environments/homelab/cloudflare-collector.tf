# The standby log collector's tunnel and push gate (PET-1029, docs/runbooks/failover-logging.md).
#
# environments/collector dials out to the collector-aws tunnel declared here, so the host needs no
# inbound port. Only two push paths are routed: Loki's push API and Prometheus remote write. Every
# other path answers 404, so a token holder cannot query or delete through the tunnel.
#
# Both names sit behind Cloudflare Access, which admits one service token and no person. The token
# is made outside Terraform, because its secret would sit in state. scripts/seed-collector.ts
# creates it, stores it in Vault and prints its id, and Pedro runs it (PET-511).
#
# Two merges. Until var.collector_service_token_id holds that id, only the tunnel exists: no name
# resolves and no Access app is made. A name never resolves before its gate.

variable "collector_service_token_id" {
  description = "Id (not the secret) of the collector push service token that scripts/seed-collector.ts prints. Empty keeps the push names unpublished."
  type        = string
  default     = ""
}

locals {
  collector_hosts = var.collector_service_token_id == "" ? {} : {
    "loki-aws.pdlab.dev" = { service = "http://loki:3100", path = "^/loki/api/v1/push$" }
    "prom-aws.pdlab.dev" = { service = "http://prometheus:9090", path = "^/api/v1/write$" }
  }
}

resource "cloudflare_zero_trust_tunnel_cloudflared" "collector_aws" {
  account_id = local.cloudflare_account_id
  name       = "collector-aws"
  config_src = "cloudflare"
}

# The connector runs in the compose project beside Loki and Prometheus, so it reaches them by
# service name.
resource "cloudflare_zero_trust_tunnel_cloudflared_config" "collector_aws" {
  account_id = local.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.collector_aws.id

  config = {
    ingress = concat(
      [for host, r in local.collector_hosts : { hostname = host, path = r.path, service = r.service }],
      [{ service = "http_status:404" }],
    )
  }
}

resource "cloudflare_zero_trust_access_policy" "collector_push" {
  count = var.collector_service_token_id == "" ? 0 : 1

  account_id = local.cloudflare_account_id
  name       = "collector push - service token only"
  decision   = "non_identity"
  include    = [{ service_token = { token_id = var.collector_service_token_id } }]

  # The live value. From provider 5.24.0 an unset value plans "24h" -> null (PET-839).
  session_duration = "24h"
}

resource "cloudflare_zero_trust_access_application" "collector_push" {
  for_each = local.collector_hosts

  zone_id          = local.cloudflare_zone_id
  name             = each.key
  domain           = each.key
  type             = "self_hosted"
  session_duration = "24h"
  # A push without the token gets 401, not a login page.
  service_auth_401_redirect = true
  policies                  = [{ id = cloudflare_zero_trust_access_policy.collector_push[0].id }]
}

resource "cloudflare_dns_record" "collector_push" {
  for_each = local.collector_hosts

  zone_id = local.cloudflare_zone_id
  name    = each.key
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.collector_aws.id}.cfargotunnel.com"
  proxied = true
  ttl     = 1
  comment = "Standby collector push, gated by an Access service token (PET-1029)."

  # Fail closed: the name never resolves before its Access gate exists.
  depends_on = [
    cloudflare_zero_trust_tunnel_cloudflared_config.collector_aws,
    cloudflare_zero_trust_access_application.collector_push,
  ]
}
