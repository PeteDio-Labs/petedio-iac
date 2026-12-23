# Vault-minted AWS credentials for the portfolio deploy (PET-823, CHG-0021).
#
# The AWS account's SCP denies the GitHub OIDC provider (PET-816), so Vault is the identity broker:
# the portfolio's deploy.yml logs in to Vault with its GitHub OIDC token, reads aws-portfolio/creds/portfolio-deploy,
# and gets a federation token that lasts 15 minutes and reaches one bucket, one distribution and one table.
# GitHub then holds no AWS secret. Design: plans/portfolio-vault-aws-deploy.md.
#
# WHAT THIS FILE DOES NOT HOLD. The root credential. The mount's config/root (an IAM user's key) is written
# by scripts/seed-portfolio-aws-vault.ts, so the key never enters Terraform state.
#
# HOW IT APPLIES. A secrets mount is a Mac step (scripts/vault-config-guard.py ALLOWED_TYPES), so Pedro runs
# scripts/apply-vault-config.sh. The bucket and distribution defaults below match the pdlabs-portfolio repository
# variables BUCKET and DISTRIBUTION_ID.

variable "portfolio_repo" {
  description = "owner/repo whose deploy.yml mints the deploy-portfolio JWT role (PET-823)."
  type        = string
  default     = "PeteDio-Labs/pdlabs-portfolio"
}

variable "portfolio_bucket" {
  description = "The portfolio's S3 bucket name (the BUCKET repository variable in pdlabs-portfolio)."
  type        = string
  default     = "petedio-portfolio-site-847547470418" # modules/portfolio-site/s3.tf: "<name>-site-<account id>"

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{2,62}$", var.portfolio_bucket))
    error_message = "portfolio_bucket must be an S3 bucket name."
  }
}

variable "portfolio_distribution_id" {
  description = "The portfolio's CloudFront distribution id (the DISTRIBUTION_ID repository variable in pdlabs-portfolio)."
  type        = string
  default     = "E25ENGYDXKWRS6" # AWS assigns it; read from the portfolio account

  validation {
    condition     = can(regex("^E[A-Z0-9]{8,20}$", var.portfolio_distribution_id))
    error_message = "portfolio_distribution_id must be a CloudFront distribution id such as E1ABCDEF234567."
  }
}

variable "aws_account_id" {
  description = "The AWS account that holds the portfolio."
  type        = string
  default     = "847547470418"
}

resource "vault_mount" "aws_portfolio" {
  path                      = "aws-portfolio"
  type                      = "aws"
  description               = "Short-lived AWS credentials for the portfolio deploy (PET-823). Root key: seed-portfolio-aws-vault.ts."
  default_lease_ttl_seconds = 900
  max_lease_ttl_seconds     = 900
}

# A federation token carries the intersection of this policy and the root user's own policies, so the
# user's policies stay the outer limit. The actions are the ones deploy.yml runs: s3 sync, an invalidation
# and its wait, and the case-study table seed (studies-table.ts, PET-1051).
resource "vault_aws_secret_backend_role" "portfolio_deploy" {
  backend         = vault_mount.aws_portfolio.path
  name            = "portfolio-deploy"
  credential_type = "federation_token"
  default_sts_ttl = 900
  max_sts_ttl     = 900

  policy_document = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket", "s3:GetBucketLocation"]
        Resource = "arn:aws:s3:::${var.portfolio_bucket}"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
        Resource = "arn:aws:s3:::${var.portfolio_bucket}/*"
      },
      {
        Effect   = "Allow"
        Action   = ["cloudfront:CreateInvalidation", "cloudfront:GetInvalidation"]
        Resource = "arn:aws:cloudfront::${var.aws_account_id}:distribution/${var.portfolio_distribution_id}"
      },
      {
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:Scan", "dynamodb:PutItem", "dynamodb:DeleteItem"]
        Resource = "arn:aws:dynamodb:us-east-2:${var.aws_account_id}:table/petedio-portfolio-studies"
      },
    ]
  })
}

resource "vault_policy" "deploy_portfolio" {
  name            = "deploy-portfolio"
  allow_overwrite = false

  policy = <<-EOT
    path "${vault_mount.aws_portfolio.path}/creds/${vault_aws_secret_backend_role.portfolio_deploy.name}" {
      capabilities = ["read"]
    }
  EOT
}

# Bound to one repository, main, a push or a dispatch, and deploy.yml. A pull request, a schedule or another
# workflow on main mints nothing.
resource "vault_jwt_auth_backend_role" "deploy_portfolio" {
  backend           = vault_jwt_auth_backend.github.path
  role_name         = "deploy-portfolio"
  role_type         = "jwt"
  user_claim        = "actor"
  bound_audiences   = [var.github_oidc_audience]
  bound_claims_type = "string"
  bound_claims = {
    repository   = var.portfolio_repo
    ref          = "refs/heads/main"
    event_name   = "push,workflow_dispatch"
    workflow_ref = "${var.portfolio_repo}/.github/workflows/deploy.yml@refs/heads/main"
  }
  claim_mappings = local.github_run_claims
  token_policies = [vault_policy.deploy_portfolio.name]
  token_ttl      = 900
  token_max_ttl  = 900
}
