# Failover switch for auth.pdlab.dev (PET-936). One Lambda moves the record between the Lab
# tunnel and the AWS tunnel. It runs in AWS because a Lab outage takes the Lab runner down too.
#
# TRIGGER. A schedule runs it every var.check_interval_minutes. Each tick reads the Lab heartbeat
# that the watchdog stores, so a refused attempt is retried (level-triggered). A dark Lab moves the
# record to AWS once Authentik's health URL also fails and the AWS host's own status file in S3
# shows it healthy with a recent copy. FAILBACK IS MANUAL: a
# direct invoke with {"action":"switch","to":"lab","confirm_lab":true}. See lambda/failover.py.
#
# SECRET. The Cloudflare token (Zone > DNS > Edit on pdlab.dev) and zone id come from
# kv/services/failover-dns, which scripts/seed-failover-dns.sh writes. They reach SSM as a
# write-only value, so they never reach state. Cloudflare cannot limit a token to one record, so
# failover.py edits only the CNAME it names and refuses any other.
#
# LOGS. The function writes to the watchdog's log group, because the boundary policy allows only
# that group (README, "IAM"). Reading status from S3 needs one more boundary statement (README,
# "Failover permissions"), which an admin adds before the apply.
#
# Off by default (var.failover_enabled). Apply by hand from the Mac, like the rest of this root.

locals {
  failover_on         = var.failover_enabled
  failover_name       = "${local.name}-failover"
  param_failover      = "/petedio-watchdog/failover_cloudflare"
  failover_status_key = "backups/status.json"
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
    actions   = ["s3:GetObject"]
    resources = ["arn:aws:s3:::${var.failover_status_bucket}/${local.failover_status_key}"]
  }
  statement {
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.fn.arn}:*"]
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
  timeout          = 90
  memory_size      = 128

  # No reserved concurrency: a Free plan account has a limit of 10, and reserving any would drop
  # the unreserved pool below the minimum of 10 and fail the apply. Ticks run five minutes apart
  # and the read-back catches a race with a manual invoke.

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.fn.name
  }

  environment {
    variables = {
      TABLE             = aws_dynamodb_table.state.name
      PARAM_CF          = local.param_failover
      RECORD_NAME       = "auth.pdlab.dev"
      LAB_CNAME         = var.failover_lab_cname
      AWS_CNAME         = var.failover_aws_cname
      STATUS_BUCKET     = var.failover_status_bucket
      STATUS_KEY        = local.failover_status_key
      STATUS_MAX_AGE_S  = "600"
      HEARTBEAT_MAX_AGE = tostring(var.heartbeat_max_age_seconds)
      AUTH_PROBE_URL    = "https://auth.pdlab.dev/-/health/live/"
      MAX_COPY_AGE_S    = tostring(var.failover_max_copy_age_hours * 3600)
      FAILBACK_HOLD_S   = "21600"
    }
  }

  lifecycle {
    precondition {
      condition     = var.failover_lab_cname != "" && var.failover_aws_cname != "" && var.failover_lab_cname != var.failover_aws_cname && var.failover_status_bucket != ""
      error_message = "Set failover_lab_cname, failover_aws_cname (two different tunnel names) and failover_status_bucket."
    }
  }

  depends_on = [aws_iam_role_policy.failover]
}

resource "aws_cloudwatch_event_rule" "failover_tick" {
  count = local.failover_on ? 1 : 0

  name                = "${local.failover_name}-tick"
  schedule_expression = "rate(${var.check_interval_minutes} minutes)"
}

resource "aws_cloudwatch_event_target" "failover_tick" {
  count = local.failover_on ? 1 : 0

  rule = aws_cloudwatch_event_rule.failover_tick[0].name
  arn  = aws_lambda_function.failover[0].arn
}

resource "aws_lambda_permission" "failover_tick" {
  count = local.failover_on ? 1 : 0

  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.failover[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.failover_tick[0].arn
}

# The switch must never fail quietly. Each alarm emails the alarms topic.
resource "aws_cloudwatch_metric_alarm" "failover_stuck" {
  count = local.failover_on ? 1 : 0

  alarm_name          = "${local.failover_name}-stuck"
  alarm_description   = "The Lab is dark and the switch could not move auth.pdlab.dev to AWS, usually because the AWS host's status file is stale or unhealthy (PET-936)."
  namespace           = "PeteDio/Failover"
  metric_name         = "FailoverStuck"
  statistic           = "Maximum"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  period              = var.check_interval_minutes * 60
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"

  alarm_actions = [data.aws_sns_topic.alarms.arn]
  ok_actions    = [data.aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "failback_needed" {
  count = local.failover_on ? 1 : 0

  alarm_name          = "${local.failover_name}-failback"
  alarm_description   = "auth.pdlab.dev points at AWS while the Lab heartbeat is live. Failback is manual: check Authentik on 119, then invoke the switch with confirm_lab (PET-936)."
  namespace           = "PeteDio/Failover"
  metric_name         = "FailbackNeeded"
  statistic           = "Maximum"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  period              = var.check_interval_minutes * 60
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  treat_missing_data  = "notBreaching"

  alarm_actions = [data.aws_sns_topic.alarms.arn]
  ok_actions    = [data.aws_sns_topic.alarms.arn]
}

# A tick that raises (an unreadable record, a Cloudflare error) shows as a Lambda error.
resource "aws_cloudwatch_metric_alarm" "failover_errors" {
  count = local.failover_on ? 1 : 0

  alarm_name          = "${local.failover_name}-errors"
  alarm_description   = "The failover switch raised on two ticks in a row (PET-936). A function that stopped running raises nothing; the heartbeat alarms cover a dark Lab."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = local.failover_name }
  statistic           = "Sum"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  period              = var.check_interval_minutes * 60
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  treat_missing_data  = "notBreaching"

  alarm_actions = [data.aws_sns_topic.alarms.arn]
}
