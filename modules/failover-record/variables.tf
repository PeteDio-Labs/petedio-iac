variable "name" {
  description = "Prefix for the health check's Name tag, such as petedio-auth."
  type        = string
}

variable "zone_id" {
  description = "Route 53 zone that holds hostname. It is the zone delegated from Cloudflare."
  type        = string
}

variable "hostname" {
  description = "Name viewers use, inside the zone, such as auth.failover.pdlab.dev."
  type        = string
}

variable "target_fqdn" {
  description = "Name the health check requests. Use the serving side's own name, so the check tests the path a viewer takes."
  type        = string
}

variable "health_path" {
  description = "Path the health check requests. It must answer 200 only when the service's dependencies work."
  type        = string
  default     = "/health"
}

variable "alias_name" {
  description = "DNS name of the AWS target the PRIMARY record points to, such as a CloudFront domain."
  type        = string
}

variable "alias_zone_id" {
  description = "Hosted zone ID of alias_name. CloudFront distributions expose it as hosted_zone_id."
  type        = string
}

variable "request_interval" {
  description = "Seconds between checks: 10 or 30. Switch time is about request_interval times failure_threshold, plus the record TTL."
  type        = number
  default     = 30

  validation {
    condition     = contains([10, 30], var.request_interval)
    error_message = "request_interval must be 10 or 30."
  }
}

variable "failure_threshold" {
  description = "Consecutive failed checks before Route 53 marks the target unhealthy."
  type        = number
  default     = 3

  validation {
    condition     = var.failure_threshold >= 1 && var.failure_threshold <= 10
    error_message = "failure_threshold must be 1 to 10."
  }
}
