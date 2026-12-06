# Failover switch for auth.pdlab.dev (PET-936). One Lambda moves the record between the Lab
# tunnel and the AWS tunnel. It runs in AWS because a Lab outage takes the Lab runner down too.
#
# TRIGGER. The `lab-dark` alarm already publishes to the alarms topic. This Lambda subscribes to
# that topic and acts only on that alarm: ALARM moves the record to AWS, OK moves it back. A
# direct invoke with {"action":"switch","to":"aws|lab","drill":true} is the drill and the rollback.
#
# SECRET. The Cloudflare token (Zone > DNS > Edit on pdlab.dev) and zone id come from
# kv/services/failover-dns, which scripts/seed-failover-dns.sh writes. They reach SSM as a
# write-only value, so they never reach state. Cloudflare cannot limit a token to one record, so
# failover.py edits only the CNAME it names and refuses any other.
#
# Off by default (var.failover_enabled). Apply by hand from the Mac, like the rest of this root.

locals {
  failover_on    = var.failover_enabled
  failover_name  = "${local.name}-failover"
  param_failover = "/petedio-watchdog/failover_cloudflare"
}

ephemeral "vault_kv_secret_v2" "failover" {
  count = local.failover_on ? 1 : 0

  mount = "kv"
  name  = "services/failover-dns"
}

resource "aws_ssm_parameter" "failover_cloudflare" {
  count = local.failover_on ? 1 : 0

  name = local.param_failover
  type = "SecureString"
  value_wo = jsonencode({
    api_token = ephemeral.vault_kv_secret_v2.failover[0].data["api_token"]
    zone_id   = ephemeral.vault_kv_secret_v2.failover[0].data["zone_id"]
  })
  value_wo_version = 1 # bump to push a rotated value from Vault
}

resource "aws_cloudwatch_log_group" "failover" {
  count = local.failover_on ? 1 : 0

  name              = "/aws/lambda/${local.failover_name}"
  retention_in_days = 14
}

resource "aws_iam_role" "failover" {
  count = local.failover_on ? 1 : 0

  name                 = "${local.failover_name}-fn"
  assume_role_policy   = data.aws_iam_policy_document.assume.json
  permissions_boundary = var.permissions_boundary_arn
}

data "aws_iam_policy_document" "failover" {
  count = local.failover_on ? 1 : 0

  statement {
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem"]
    resources = [aws_dynamodb_table.state.arn]
  }
  statement {
    actions   = ["ssm:GetParameter"]
    resources = [aws_ssm_parameter.failover_cloudflare[0].arn]
  }
  statement {
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.failover[0].arn}:*"]
  }
}

resource "aws_iam_role_policy" "failover" {
  count = local.failover_on ? 1 : 0

  name   = "${local.failover_name}-fn"
  role   = aws_iam_role.failover[0].id
  policy = data.aws_iam_policy_document.failover[0].json
}

data "archive_file" "failover" {
  type        = "zip"
  source_file = "${path.module}/lambda/failover.py"
  output_path = "${path.module}/.build/failover.zip"
}

resource "aws_lambda_function" "failover" {
  count = local.failover_on ? 1 : 0

  function_name    = local.failover_name
  role             = aws_iam_role.failover[0].arn
  runtime          = "python3.13"
  handler          = "failover.handler"
  filename         = data.archive_file.failover.output_path
  source_code_hash = data.archive_file.failover.output_base64sha256
  timeout          = 60
  memory_size      = 128

  # No reserved concurrency: a Free plan account has a limit of 10, and reserving any would drop
  # the unreserved pool below the minimum of 10 and fail the apply. The dwell and the read-back
  # cover two flips racing.

  environment {
    variables = {
      TABLE         = aws_dynamodb_table.state.name
      PARAM_CF      = local.param_failover
      RECORD_NAME   = "auth.pdlab.dev"
      LAB_CNAME     = var.failover_lab_cname
      AWS_CNAME     = var.failover_aws_cname
      AWS_PROBE_URL = "https://auth-aws.pdlab.dev/"
      ALARM_NAME    = aws_cloudwatch_metric_alarm.lab_dark.alarm_name
      MIN_DWELL_S   = "600"
    }
  }

  lifecycle {
    precondition {
      condition     = var.failover_lab_cname != "" && var.failover_aws_cname != "" && var.failover_lab_cname != var.failover_aws_cname
      error_message = "Set failover_lab_cname and failover_aws_cname to the two different tunnel names."
    }
  }

  depends_on = [aws_cloudwatch_log_group.failover, aws_iam_role_policy.failover]
}

resource "aws_lambda_permission" "failover_sns" {
  count = local.failover_on ? 1 : 0

  statement_id  = "AllowAlarmTopic"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.failover[0].function_name
  principal     = "sns.amazonaws.com"
  source_arn    = data.aws_sns_topic.alarms.arn
}

resource "aws_sns_topic_subscription" "failover" {
  count = local.failover_on ? 1 : 0

  topic_arn = data.aws_sns_topic.alarms.arn
  protocol  = "lambda"
  endpoint  = aws_lambda_function.failover[0].arn
}
