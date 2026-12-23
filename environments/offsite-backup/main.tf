# Offsite copy of what the lab cannot rebuild: Plane's database, Plane's attachments and the
# Terraform state (PET offsite backup, 2026-12-08). Before this root, no copy of either left the
# building: vzdump goes to pve01, and MinIO .221 holds the only state.
#
# Apply by hand from the Mac or 247 with the admin profile (README.md). Nothing here runs from CI:
# the aws-apply keys name each root's resources, and this root creates an IAM user.
#
# WRITE-ONLY. The lab hosts hold a key that can put objects under the named prefixes and nothing
# else: no read, no list, no delete. A burnt lab host cannot read or erase the offsite copy.
# Restores read with the admin profile, from the Mac (scripts/offsite-restore-test.sh).
#
# ENCRYPTION. SSE-S3 (AES-256) at rest and TLS in transit. A KMS key would add about $1 a month
# for no gain a private single-owner bucket needs. Terraform state can hold secrets, so the
# bucket stays private, blocks public access and allows only TLS.
provider "aws" {
  region  = var.aws_region
  profile = var.aws_profile
}

data "aws_caller_identity" "current" {}

locals {
  bucket   = "petedio-offsite-backup-${data.aws_caller_identity.current.account_id}"
  prefixes = ["plane-db", "plane-files", "tfstate", "vault-snapshot", "vzdump-112", "vzdump-119", "vzdump-221", "vzdump-231", "status"]
}

resource "aws_s3_bucket" "this" {
  bucket = local.bucket
  tags   = { project = "petedio-offsite-backup" }
}

resource "aws_s3_bucket_public_access_block" "this" {
  bucket                  = aws_s3_bucket.this.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "this" {
  bucket = aws_s3_bucket.this.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "this" {
  bucket = aws_s3_bucket.this.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "this" {
  bucket = aws_s3_bucket.this.id
  versioning_configuration {
    status = "Enabled"
  }
}

# OBJECT LOCK (PET-1259). Every new object version is held for var.lock_days in GOVERNANCE mode: no
# one can delete or overwrite it before then without s3:BypassGovernanceRetention, which the writer
# lacks. That closes the gap where a key that can put can also replace a good copy with a bad one.
# GOVERNANCE, not COMPLIANCE, so the admin profile can still lift a lock by hand if it must.
# AWS lets you turn lock on for a bucket that is already versioned; it never turns off again.
resource "aws_s3_bucket_object_lock_configuration" "this" {
  bucket     = aws_s3_bucket.this.id
  depends_on = [aws_s3_bucket_versioning.this]

  rule {
    default_retention {
      mode = "GOVERNANCE"
      days = var.lock_days
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "this" {
  bucket     = aws_s3_bucket.this.id
  depends_on = [aws_s3_bucket_versioning.this]

  rule {
    id     = "backups"
    status = "Enabled"
    filter {
      prefix = ""
    }
    expiration {
      days = var.retention_days
    }
    # An overwritten or expired object stays recoverable for a week, then goes.
    noncurrent_version_expiration {
      noncurrent_days = 7
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 2
    }
  }
}

resource "aws_s3_bucket_policy" "this" {
  bucket = aws_s3_bucket.this.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "TlsOnly"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.this.arn, "${aws_s3_bucket.this.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
  depends_on = [aws_s3_bucket_public_access_block.this]
}

# The writer. One inline policy, PutObject on the named prefixes. scripts/seed-offsite-backup.sh
# makes its access key, proves what it cannot do, and places the key on the three hosts.
resource "aws_iam_user" "writer" {
  name = "petedio-offsite-backup-writer"
  tags = { project = "petedio-offsite-backup" }
}

resource "aws_iam_user_policy" "writer" {
  name = "put-backups-only"
  user = aws_iam_user.writer.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "PutBackups"
      Effect   = "Allow"
      Action   = "s3:PutObject"
      Resource = [for p in local.prefixes : "${aws_s3_bucket.this.arn}/${p}/*"]
    }]
  })
}

output "bucket" { value = aws_s3_bucket.this.id }
output "writer_user" { value = aws_iam_user.writer.name }
