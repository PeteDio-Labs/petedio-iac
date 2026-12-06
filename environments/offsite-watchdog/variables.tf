variable "aws_region" {
  description = "Region for the watchdog. us-east-2 is the region of the Dream It Ship It account."
  type        = string
  default     = "us-east-2"
}

variable "permissions_boundary_arn" {
  description = "ARN of the petedio-watchdog-boundary IAM policy Pedro creates (README). Required: the apply user may create the function role only with this boundary."
  type        = string
}

variable "heartbeat_max_age_seconds" {
  description = "A heartbeat older than this reads as the lab being down. The lab sends every 2 minutes. With a 5-minute check and FAIL_THRESHOLD 2, 360 s alerts about 11 to 16 minutes after the last beat."
  type        = number
  default     = 360
}

variable "check_interval_minutes" {
  description = "How often the checker runs."
  type        = number
  default     = 5
}

variable "public_checks" {
  description = <<-EOT
    Public endpoints the checker probes from outside. Each: name, url, ok (accepted HTTP
    codes), optional min_cert_days (alert when the certificate has fewer days left).
    Empty until PET-710 supplies the names: Access-fronted names need a service token, so
    they are out of phase 1.
  EOT
  type = list(object({
    name          = string
    url           = string
    ok            = optional(list(number), [200])
    min_cert_days = optional(number, 0)
  }))
  default = []
}

variable "budget_alert_emails" {
  description = "Email addresses that receive budget and anomaly alerts. The repository ignores *.tfvars, so pass this on the command line."
  type        = list(string)

  validation {
    condition     = length(var.budget_alert_emails) > 0
    error_message = "Set at least one address: a budget with no subscriber alerts nobody."
  }
}

variable "monthly_budget_usd" {
  description = "Monthly gross-spend limit for petedio-credit-burn."
  type        = number
  default     = 40
}

variable "cumulative_budget_usd" {
  description = "Limit for petedio-credit-cumulative across the credit period."
  type        = number
  default     = 140
}

variable "anomaly_threshold_usd" {
  description = "Minimum total impact of an anomaly, in USD, before the daily digest includes it."
  type        = number
  default     = 5
}

variable "credit_period_start" {
  description = "Start of the cumulative budget, as YYYY-MM-DD_HH:MM in UTC."
  type        = string
  default     = "2026-11-01_00:00"
}

variable "credit_expires" {
  description = "Date the AWS credit ends (YYYY-MM-DD). Ends the cumulative budget and fills the expires tag. PET-723 reminds to act before 2027-04-06."
  type        = string
  default     = "2027-04-20"
}

variable "billing_alarm_usd" {
  description = "The credit-burn budget emails when gross charges this month pass this amount. Lower than the monthly budget so it warns first."
  type        = number
  default     = 15
}

variable "extra_alarm_action_arns" {
  description = "More ARNs the lab-dark alarm notifies, such as a failover action. Empty by default: the alarm emails the SNS topic only."
  type        = list(string)
  default     = []
}

variable "failover_enabled" {
  description = "Create the auth.pdlab.dev failover switch (PET-936). Off by default, so a plan with no Cloudflare token in Vault still works."
  type        = bool
  default     = false
}

variable "failover_lab_cname" {
  description = "The Lab tunnel's CNAME target, <tunnel id>.cfargotunnel.com. Not a secret. Read it from the auth.pdlab.dev record before the first switch."
  type        = string
  default     = ""

  validation {
    condition     = var.failover_lab_cname == "" || can(regex("^[a-z0-9-]+\\.cfargotunnel\\.com$", var.failover_lab_cname))
    error_message = "failover_lab_cname must look like <id>.cfargotunnel.com."
  }
}

variable "failover_aws_cname" {
  description = "The authentik-aws tunnel's CNAME target, <tunnel id>.cfargotunnel.com. Not a secret."
  type        = string
  default     = ""

  validation {
    condition     = var.failover_aws_cname == "" || can(regex("^[a-z0-9-]+\\.cfargotunnel\\.com$", var.failover_aws_cname))
    error_message = "failover_aws_cname must look like <id>.cfargotunnel.com."
  }
}

variable "failover_status_bucket" {
  description = "The bucket of environments/authentik, petedio-authentik-<account id>. The switch reads backups/status.json there to prove the AWS host is healthy. Not a secret."
  type        = string
  default     = ""
}

variable "failover_max_copy_age_hours" {
  description = "The switch refuses an AWS Authentik whose restored copy is older than this. A switch serves accounts and passwords as they were at copy time."
  type        = number
  default     = 48
}
