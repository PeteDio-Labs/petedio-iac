# The public trace view and account detection (PET-806, CHG-0012). Design and cost: README.md.
provider "aws" {
  region  = "us-east-2"
  profile = var.aws_profile

  default_tags {
    tags = { project = "petedio-trace", expires = "2027-04-20" }
  }
}

data "aws_caller_identity" "current" {}

locals {
  name    = "petedio-trace"
  account = data.aws_caller_identity.current.account_id
  params = {
    # scripts/seed-aws-ci.sh places this one. Terraform never reads it, so no state holds it.
    secret = "/petedio-trace/ingest_secret"
    # The watchdog root already places these two for the same Lab-Agent DM.
    discord_token   = "/petedio-watchdog/discord_bot_token"
    discord_channel = "/petedio-watchdog/discord_dm_channel_id"
  }
  param_arn = { for k, v in local.params : k => "arn:aws:ssm:us-east-2:${local.account}:parameter${v}" }

  functions = {
    ingest  = { env = { TABLE = aws_dynamodb_table.traces.name, PARAM_SECRET = local.params.secret } }
    read    = { env = { TABLE = aws_dynamodb_table.traces.name, DELAY_HOURS = tostring(var.delay_hours), PUBLIC = tostring(var.public) } }
    finding = { env = { PARAM_DISCORD_TOKEN = local.params.discord_token, PARAM_DISCORD_CHANNEL = local.params.discord_channel } }
  }
  grants = {
    ingest  = [{ actions = ["dynamodb:PutItem"], resources = [aws_dynamodb_table.traces.arn] }, { actions = ["ssm:GetParameter"], resources = [local.param_arn.secret] }]
    read    = [{ actions = ["dynamodb:Query"], resources = [aws_dynamodb_table.traces.arn] }]
    finding = [{ actions = ["ssm:GetParameter"], resources = [local.param_arn.discord_token, local.param_arn.discord_channel] }]
  }
}

resource "aws_dynamodb_table" "traces" {
  name         = "${local.name}-events"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"
  range_key    = "sk"

  attribute {
    name = "pk"
    type = "S"
  }
  attribute {
    name = "sk"
    type = "S"
  }

  ttl {
    attribute_name = "expires"
    enabled        = true
  }
}

data "archive_file" "fn" {
  type        = "zip"
  source_file = "${path.module}/lambda/handler.mjs"
  output_path = "${path.module}/.build/handler.zip"
}

resource "aws_cloudwatch_log_group" "fn" {
  for_each          = local.functions
  name              = "/aws/lambda/${local.name}-${each.key}"
  retention_in_days = 14
}

data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

# One role per function, so the public reader can only query.
resource "aws_iam_role" "fn" {
  for_each             = local.functions
  name                 = "${local.name}-${each.key}"
  assume_role_policy   = data.aws_iam_policy_document.assume.json
  permissions_boundary = var.permissions_boundary_arn
}

data "aws_iam_policy_document" "fn" {
  for_each = local.functions

  dynamic "statement" {
    for_each = local.grants[each.key]
    content {
      actions   = statement.value.actions
      resources = statement.value.resources
    }
  }
  statement {
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.fn[each.key].arn}:*"]
  }
}

resource "aws_iam_role_policy" "fn" {
  for_each = local.functions
  name     = "${local.name}-${each.key}"
  role     = aws_iam_role.fn[each.key].id
  policy   = data.aws_iam_policy_document.fn[each.key].json
}

resource "aws_lambda_function" "fn" {
  for_each         = local.functions
  function_name    = "${local.name}-${each.key}"
  role             = aws_iam_role.fn[each.key].arn
  runtime          = "nodejs24.x"
  architectures    = ["arm64"]
  handler          = "handler.${each.key}"
  filename         = data.archive_file.fn.output_path
  source_code_hash = data.archive_file.fn.output_base64sha256
  timeout          = 10
  memory_size      = 256

  environment {
    variables = each.value.env
  }

  depends_on = [aws_cloudwatch_log_group.fn, aws_iam_role_policy.fn]
}
