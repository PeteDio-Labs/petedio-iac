# One health-checked PRIMARY alias record for a service on the AWS side (PET-939).
#
# This is the shape environments/dashboard/dns.tf declares by hand. A new failover service calls
# the module in place of copying those resources. The module adds no SECONDARY record: the lab has
# no inbound port, so the lab side is reached through the CloudFront origin group, not through DNS
# (environments/dashboard/README.md, "Lab fallback: where TLS ends").
resource "aws_route53_health_check" "this" {
  fqdn              = var.target_fqdn
  port              = 443
  type              = "HTTPS"
  resource_path     = var.health_path
  request_interval  = var.request_interval
  failure_threshold = var.failure_threshold
  measure_latency   = false

  tags = { Name = "${var.name}-cloud" }
}

resource "aws_route53_record" "primary" {
  zone_id         = var.zone_id
  name            = var.hostname
  type            = "A"
  set_identifier  = "cloud"
  health_check_id = aws_route53_health_check.this.id

  failover_routing_policy {
    type = "PRIMARY"
  }

  alias {
    name                   = var.alias_name
    zone_id                = var.alias_zone_id
    evaluate_target_health = false # the explicit health check decides
  }
}
