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
    Access-fronted names need a service token, so they stay out of phase 1. Authentik joins
    after its move to EC2 (PET-932), so the check does not alarm on the lab host it leaves.
  EOT
  type = list(object({
    name          = string
    url           = string
    ok            = optional(list(number), [200])
    min_cert_days = optional(number, 0)
  }))
  default = [
    # The portfolio on S3 and CloudFront. It does not depend on the lab, so a failure here is the
    # off-site checker or AWS, and a heartbeat gap alongside it means the lab is dark (PET-966).
    { name = "portfolio", url = "https://pdlab.dev/", ok = [200], min_cert_days = 14 },
  ]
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

variable "collector_instance_id" {
  description = "EC2 instance id of the standby log collector (environments/collector output instance_id). Empty makes no alarm, so set it after that root is applied."
  type        = string
  default     = ""

  validation {
    condition     = var.collector_instance_id == "" || can(regex("^i-[0-9a-f]{8,17}$", var.collector_instance_id))
    error_message = "collector_instance_id is empty or an instance id such as i-0123456789abcdef0."
  }
}
