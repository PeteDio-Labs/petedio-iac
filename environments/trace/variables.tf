variable "aws_profile" {
  type    = string
  default = null
}

variable "permissions_boundary_arn" {
  type        = string
  description = "petedio-trace-boundary, which scripts/seed-aws-ci.sh creates."
}

# The one switch that makes anything readable without a key. Leave it false until Pedro says yes.
variable "public" {
  type    = bool
  default = false
}

variable "delay_hours" {
  type        = number
  default     = 24
  description = "How old a trace must be before the public list shows it."

  validation {
    condition     = var.delay_hours >= 1
    error_message = "delay_hours must be at least 1, so the page never shows live activity."
  }
}
