# Standby log and metric collector on AWS (PET-1029, design in docs/runbooks/failover-logging.md).
# One t4g.small runs Loki, Prometheus and a cloudflared connector. Hosts in the lab and services on
# AWS push to it while the lab is off, so logs keep arriving and an outside watchdog can page.
#
# No inbound port. The security group has no ingress rule. Pushes arrive through a Cloudflare
# tunnel that the host dials out to, behind a Cloudflare Access service token. An admin reaches
# the host through SSM Session Manager.
#
# No secret in this root. The host reads the tunnel token from SSM Parameter Store at run time.
# A seed script writes it and Pedro runs it (PET-511). Terraform names the parameter and never
# holds its value.
#
# Declared, not hand-run. Terraform writes the compose file and the sync script to the bucket's
# config/ prefix. A timer on the host syncs that prefix every two minutes.
provider "aws" {
  region  = var.aws_region
  profile = var.aws_profile

  default_tags {
    tags = local.tags
  }
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  tags = {
    project = "petedio-collector"
    expires = var.credit_expires
  }
  account_id   = data.aws_caller_identity.current.account_id
  bucket       = "${var.name}-${local.account_id}"
  param_prefix = "/${var.name}"
  az           = "${var.aws_region}a"
}

# ── Network: one public subnet, no NAT, no inbound ─────────────────────────────────────────────
resource "aws_vpc" "this" {
  cidr_block           = var.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true
  tags                 = { Name = var.name }
}

resource "aws_internet_gateway" "this" {
  vpc_id = aws_vpc.this.id
  tags   = { Name = var.name }
}

resource "aws_subnet" "public" {
  vpc_id                  = aws_vpc.this.id
  cidr_block              = cidrsubnet(var.vpc_cidr, 2, 0)
  availability_zone       = local.az
  map_public_ip_on_launch = true
  tags                    = { Name = "${var.name}-public" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.this.id
  tags   = { Name = "${var.name}-public" }
}

resource "aws_route" "default" {
  route_table_id         = aws_route_table.public.id
  destination_cidr_block = "0.0.0.0/0"
  gateway_id             = aws_internet_gateway.this.id
}

resource "aws_route_table_association" "public" {
  subnet_id      = aws_subnet.public.id
  route_table_id = aws_route_table.public.id
}

resource "aws_security_group" "host" {
  name        = "${var.name}-host"
  description = "Collector host: no inbound, outbound for the tunnel, images, SSM and S3."
  vpc_id      = aws_vpc.this.id
  tags        = { Name = "${var.name}-host" }
}

resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.host.id
  description       = "Outbound only: cloudflared, image pulls, SSM and S3 all dial out."
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

# ── Bucket: config the host syncs ──────────────────────────────────────────────────────────────
resource "aws_s3_bucket" "this" {
  bucket = local.bucket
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

resource "aws_s3_bucket_lifecycle_configuration" "this" {
  bucket = aws_s3_bucket.this.id

  rule {
    id     = "config-history"
    status = "Enabled"
    filter {
      prefix = "config/"
    }
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }
}

# Refuse any request that is not TLS.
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

locals {
  config_files = {
    "docker-compose.yml" = file("${path.module}/files/docker-compose.yml")
    "loki.yml"           = templatefile("${path.module}/files/loki.yml.tftpl", { retention_hours = var.retention_days * 24 })
    "prometheus.yml"     = file("${path.module}/files/prometheus.yml")
    "settings.env" = join("\n", [
      "# Written by environments/collector (PET-1029). The host reads it on every sync.",
      "BUCKET=${local.bucket}",
      "PARAM_PREFIX=${local.param_prefix}",
      "AWS_REGION=${var.aws_region}",
      "RETENTION=${var.retention_days}d",
      "",
    ])
    "collector-sync.sh" = file("${path.module}/files/collector-sync.sh")
  }
}

resource "aws_s3_object" "config" {
  for_each = local.config_files

  bucket       = aws_s3_bucket.this.id
  key          = "config/${each.key}"
  content      = each.value
  content_type = "text/plain"
  etag         = md5(each.value)
}

# ── Host role: read its own parameter and config, answer SSM ──────────────────────────────────
resource "aws_iam_role" "host" {
  name                 = "${var.name}-host"
  permissions_boundary = var.permissions_boundary_arn
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "host" {
  name = "${var.name}-host"
  role = aws_iam_role.host.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "OwnParameters"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath"]
        Resource = "arn:${data.aws_partition.current.partition}:ssm:${var.aws_region}:${local.account_id}:parameter${local.param_prefix}/*"
      },
      {
        Sid       = "DecryptThroughSsm"
        Effect    = "Allow"
        Action    = "kms:Decrypt"
        Resource  = "*"
        Condition = { StringEquals = { "kms:ViaService" = "ssm.${var.aws_region}.amazonaws.com" } }
      },
      {
        Sid      = "ListOwnBucket"
        Effect   = "Allow"
        Action   = "s3:ListBucket"
        Resource = aws_s3_bucket.this.arn
      },
      {
        Sid      = "ReadConfig"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${aws_s3_bucket.this.arn}/config/*"
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "ssm_core" {
  role       = aws_iam_role.host.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "host" {
  name = "${var.name}-host"
  role = aws_iam_role.host.name
}

# ── The host ───────────────────────────────────────────────────────────────────────────────────
data "aws_ssm_parameter" "al2023_arm64" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

resource "aws_instance" "host" {
  ami                    = data.aws_ssm_parameter.al2023_arm64.insecure_value
  instance_type          = var.instance_type
  subnet_id              = aws_subnet.public.id
  vpc_security_group_ids = [aws_security_group.host.id]
  iam_instance_profile   = aws_iam_instance_profile.host.name

  user_data = templatefile("${path.module}/files/user-data.sh.tftpl", {
    bucket = local.bucket
    region = var.aws_region
  })
  user_data_replace_on_change = false

  # IMDSv2 only, one hop: a container cannot reach the instance credentials.
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.root_volume_gb
    encrypted             = true
    delete_on_termination = false
    tags                  = merge(local.tags, { Name = var.name })
  }

  disable_api_termination = true

  tags = { Name = var.name }

  lifecycle {
    ignore_changes = [ami, user_data]
  }

  depends_on = [
    aws_s3_object.config,
    aws_iam_role_policy.host,
    aws_iam_role_policy_attachment.ssm_core,
  ]
}
