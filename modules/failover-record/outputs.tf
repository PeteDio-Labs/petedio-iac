output "health_check_id" {
  description = "Route 53 health check ID. Alarm on it, or read its status in the failover drill."
  value       = aws_route53_health_check.this.id
}

output "fqdn" {
  description = "Name the PRIMARY record answers."
  value       = aws_route53_record.primary.fqdn
}

output "worst_case_switch_seconds" {
  description = "Request interval times failure threshold. The record's own TTL adds to it for a resolver that cached the answer."
  value       = var.request_interval * var.failure_threshold
}
