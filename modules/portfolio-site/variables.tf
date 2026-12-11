variable "name" {
  description = "Prefix for resource names."
  type        = string
  default     = "petedio-portfolio"
}

variable "domain_name" {
  description = "Apex domain the site answers on. DNS lives in Cloudflare, so the module only outputs the records to create."
  type        = string
  default     = "pdlab.dev"
}

variable "attach_domain" {
  description = <<-EOT
    Attach domain_name to the distribution. Leave false for the first apply so you can verify
    on the cloudfront.net URL. Set true only after the ACM validation record exists in
    Cloudflare: the apply then waits for the certificate to validate.
  EOT
  type        = bool
  default     = false
}

variable "github_repo" {
  description = "GitHub repository (owner/name) allowed to assume the deploy role."
  type        = string
  default     = "PeteDio-Labs/pdlabs-portfolio"
}

variable "github_branch" {
  description = "Branch whose workflow runs may assume the deploy role."
  type        = string
  default     = "main"
}

variable "deploy_auth" {
  description = <<-EOT
    How the deploy workflow authenticates. "oidc" creates a GitHub OIDC deploy role (no key).
    "user" creates a deploy-only IAM user, for accounts whose service control policy denies
    the OIDC provider; the access key is made by scripts/portfolio-deploy-key.sh, not Terraform.
  EOT
  type        = string
  default     = "oidc"

  validation {
    condition     = contains(["oidc", "user"], var.deploy_auth)
    error_message = "deploy_auth must be \"oidc\" or \"user\"."
  }
}

variable "create_github_oidc_provider" {
  description = "Create the account's GitHub OIDC provider (deploy_auth oidc only). Set false if the account already has one: an account holds one per URL."
  type        = bool
  default     = true
}

variable "price_class" {
  description = "CloudFront price class. PriceClass_100 serves North America and Europe, the cheapest."
  type        = string
  default     = "PriceClass_100"
}

variable "tags" {
  description = "Tags added to every taggable resource."
  type        = map(string)
  default     = {}
}

variable "directory_urls" {
  description = <<-EOT
    Serve a site built as folders (Astro, Hugo): /guide/ is /guide/index.html and /guide, with no
    trailing slash, redirects to /guide/. Leave false for a site that writes <name>.html pages,
    which is the portfolio's layout.
  EOT
  type        = bool
  default     = false
}

variable "allow_inline_script" {
  description = <<-EOT
    Add 'unsafe-inline' to script-src in the content security policy. Leave false unless the framework
    writes inline scripts it cannot move to files (Starlight's theme switch does). Use it only for a
    site that serves reviewed, private content behind a login.
  EOT
  type        = bool
  default     = false
}

variable "origin_secret" {
  description = <<-EOT
    A shared secret that CloudFront requires in the x-docs-origin request header. Leave empty for a public site.
    Set it for a private site behind a proxy that adds the header, so the cloudfront.net address answers 403.
    The value lands in the function's code, so it sits in state: use a random value and rotate it with the proxy rule.
  EOT
  type        = string
  default     = ""
  sensitive   = true

  validation {
    condition     = var.origin_secret == "" || (length(var.origin_secret) >= 32 && can(regex("^[A-Za-z0-9]+$", var.origin_secret)))
    error_message = "origin_secret is empty, or 32 or more letters and digits."
  }
}
