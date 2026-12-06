# offsite-watchdog (PET-722)

An AWS Lambda that watches the lab from outside it. The lab sends a heartbeat to the function
URL every 2 minutes. A scheduled run of the same function posts to the Lab-Agent DM on Discord when the heartbeat
stops (house power, internet, pve03 or 247 down) and probes the public endpoints in
`var.public_checks`. It costs $0 to $1 a month: one Lambda, one on-demand DynamoDB table, one
EventBridge rule, three SSM parameters.

## Account limits

The account is "Dream It Ship It" (us-east-2) on the AWS Free plan. As of 2026-10-21 it holds $100
of credit that expires on **2027-04-20**, and access ends when the credit or the time runs out
unless the plan is upgraded. This module spends cents a month, so the date is the limit. Before
2027-04-06, upgrade the account to a paid plan or move the module (PET-723 tracks it). When the
plan ends, the watchdog stops without warning: the lab's heartbeat gets no answer, and the
`lab-watchdog` unit shows the failed beat on 247.

Nothing here runs from CI. Apply it by hand from claude-247, on Pedro's word.

## Account rules

Treat the $100 credit as a hard limit. Pedro set these rules on 2026-10-21:

- Do not join an AWS Organization, set up Control Tower, or enable advanced features. Any of these ends credit earning immediately.
- Use only Free plan-eligible services and the smallest sizes. Flag any change that spends credit.
- Credits take 10 to 30 minutes to appear under Billing > Credits.
- The plan has no surprise bill. When the credit or the period ends, access stops, and a 90-day window lets you upgrade and reopen.
- The Budgets, Lambda and other bonus activities earn +$20 each only when you start them from the Console Home "Explore AWS" widget (filter: Earn AWS credits). Create the budget first.
- A bonus activity that launches an EC2 instance or an RDS database spends credit. Terminate or delete it when you finish.
- Upgrading to a paid plan keeps unused credit valid for up to 12 months from sign-up. Anything above it is billed.

## Before the first apply

1. Create a $5 monthly AWS Budget with email alerts. Do it before any resource exists.
2. Create the boundary policy and the IAM user `petedio-terraform-watchdog` with its inline policy (next section), and an access key.
3. Run `scripts/seed-watchdog-discord.sh`. It copies the Lab-Agent bot token from
   `kv/services/pete-bot`, opens Pedro's DM, and stores the token and the DM channel id in
   `kv/services/aws-watchdog` and `kv/services/lab-watchdog`. A webhook cannot post into a DM, so
   both watchdogs post as the bot. The token is shared with pete-bot: rotating it silences both.
4. Run `scripts/seed-aws-watchdog-vault.sh`. It stores the AWS keys and a generated heartbeat
   secret in `kv/services/aws-watchdog`, and refuses to run before step 3.

## Apply

```bash
cd environments/offsite-watchdog
# Any token that reads kv/services/aws-watchdog works. The ansible AppRole does.
export VAULT_ADDR=https://192.168.50.223:8200 VAULT_CACERT=../homelab/vault-ca.crt
export AWS_ACCESS_KEY_ID=<MinIO state key> AWS_SECRET_ACCESS_KEY=<MinIO state secret>
terraform init && terraform plan -var permissions_boundary_arn=<ARN of petedio-watchdog-boundary>
```

The two `AWS_*` variables are the MinIO state backend's keys. The AWS provider ignores them and
authenticates from Vault, so the two never collide. Read the plan before the apply: expect 14
resources to add (three SSM parameters, the table, a log group, a role and its policy, the function,
its URL and two URL permissions, an EventBridge rule, its target and permission).
The plan should show no destroys. PET-722 had not been applied when PET-728 replaced the
`discord_webhook` parameter, so no state holds it. A destroy of `aws_ssm_parameter.discord_webhook`
means someone applied the earlier version: read it, and accept it.

After the apply, run `scripts/seed-aws-watchdog-vault.sh --heartbeat-url` with the
`heartbeat_url` output, then `scripts/deploy-lab-watchdog.sh` to land the heartbeat on 247.

## IAM: the boundary policy and the apply user

The apply user creates an IAM role, so it could create a role more powerful than itself and run
code as that role through the Lambda. A permissions boundary closes that: the user may create the
function role only with the boundary below attached, and no policy attached to the role can grant
more than the boundary allows. Pedro creates the boundary, so the apply user cannot edit it.

**1. Create the boundary policy** `petedio-watchdog-boundary` (IAM, Policies, Create policy, JSON),
as a different identity than the apply user:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": ["dynamodb:GetItem", "dynamodb:PutItem"],
     "Resource": "arn:aws:dynamodb:*:*:table/petedio-watchdog-state"},
    {"Effect": "Allow", "Action": "ssm:GetParameter",
     "Resource": "arn:aws:ssm:*:*:parameter/petedio-watchdog/*"},
    {"Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
     "Resource": "arn:aws:logs:*:*:log-group:/aws/lambda/petedio-watchdog:*"}
  ]
}
```

Pass its ARN as `-var permissions_boundary_arn=<ARN>` on each plan and apply. The repository ignores
`*.tfvars` and the ARN holds the account ID, so no file in git carries it. Record the ARN on PET-722.
Replace `ACCOUNT_ID` below with the account's 12 digits.

**2. Attach this inline policy to `petedio-terraform-watchdog`, named `petedio-watchdog-apply`.** It is scoped by name, and every
role action requires the boundary:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": "lambda:*",
     "Resource": "arn:aws:lambda:*:*:function:petedio-watchdog"},
    {"Effect": "Allow", "Action": "events:*",
     "Resource": "arn:aws:events:*:*:rule/petedio-watchdog-*"},
    {"Effect": "Allow", "Action": "dynamodb:*",
     "Resource": "arn:aws:dynamodb:*:*:table/petedio-watchdog-*"},
    {"Effect": "Allow", "Action": "logs:*",
     "Resource": "arn:aws:logs:*:*:log-group:/aws/lambda/petedio-watchdog*"},
    {"Effect": "Allow", "Action": "ssm:*",
     "Resource": "arn:aws:ssm:*:*:parameter/petedio-watchdog/*"},
    {"Effect": "Allow", "Action": ["iam:CreateRole", "iam:PutRolePolicy"],
     "Resource": "arn:aws:iam::ACCOUNT_ID:role/petedio-watchdog-*",
     "Condition": {"StringEquals": {
       "iam:PermissionsBoundary": "arn:aws:iam::ACCOUNT_ID:policy/petedio-watchdog-boundary"}}},
    {"Effect": "Allow",
     "Action": ["iam:DeleteRole", "iam:GetRole", "iam:TagRole", "iam:DeleteRolePolicy",
                "iam:GetRolePolicy", "iam:ListRolePolicies", "iam:ListAttachedRolePolicies",
                "iam:ListInstanceProfilesForRole"],
     "Resource": "arn:aws:iam::ACCOUNT_ID:role/petedio-watchdog-*"},
    {"Effect": "Allow", "Action": "iam:PassRole",
     "Resource": "arn:aws:iam::ACCOUNT_ID:role/petedio-watchdog-*",
     "Condition": {"StringEquals": {"iam:PassedToService": "lambda.amazonaws.com"}}},
    {"Effect": "Allow", "Action": "iam:GetPolicy",
     "Resource": "arn:aws:iam::ACCOUNT_ID:policy/petedio-watchdog-boundary"},
    {"Effect": "Allow",
     "Action": ["logs:DescribeLogGroups", "ssm:DescribeParameters", "dynamodb:ListTables",
                "lambda:ListFunctions", "events:ListRules", "sts:GetCallerIdentity"],
     "Resource": "*"}
  ]
}
```

`iam:PutRolePolicy` carries the boundary condition on purpose: AWS evaluates the boundary on the
role, so an inline policy that grants more has no effect beyond the boundary. The user holds no
`iam:AttachRolePolicy`, `iam:DeleteRolePermissionsBoundary` or `iam:PutRolePermissionsBoundary`.

If the plan needs an action the policy lacks, the apply names it. Add that one action and record it
here, and never add `iam:*` or drop the boundary condition.

## Budget and anomaly permissions

`budgets.tf` (PET-803) manages two budgets and a Cost Anomaly Detection monitor. The apply user
needs actions that the inline policy above does not grant. **Do not add them to the inline policy.**
IAM caps all of a user's inline policies at 2,048 bytes, and the merged document is 2,076 (PET-907).
Put them in a customer-managed policy named `petedio-watchdog-budgets` (6,144-byte limit) and attach
it to `petedio-terraform-watchdog`. An admin identity, not the apply user, creates and attaches it:
the apply user holds no `iam:AttachUserPolicy`, so it cannot change its own grants. Budget actions take
a budget ARN; the `ce:` anomaly actions do not support resource scoping for monitors that do not exist
yet, so they use `*`. The policy document is these two statements:

```json
{"Effect": "Allow",
 "Action": ["budgets:ViewBudget", "budgets:ModifyBudget", "budgets:TagResource",
            "budgets:UntagResource", "budgets:ListTagsForResource"],
 "Resource": "arn:aws:budgets::ACCOUNT_ID:budget/petedio-credit-*"},
{"Effect": "Allow",
 "Action": ["ce:CreateAnomalyMonitor", "ce:GetAnomalyMonitors", "ce:UpdateAnomalyMonitor",
            "ce:DeleteAnomalyMonitor", "ce:CreateAnomalySubscription",
            "ce:GetAnomalySubscriptions", "ce:UpdateAnomalySubscription",
            "ce:DeleteAnomalySubscription", "ce:TagResource", "ce:UntagResource",
            "ce:ListTagsForResource"],
 "Resource": "*"}
```

Create it with `aws iam create-policy --policy-name petedio-watchdog-budgets --policy-document file://<doc>`,
where the document wraps the two statements in `{"Version": "2012-10-17", "Statement": [ ... ]}`, then run
`aws iam attach-user-policy --user-name petedio-terraform-watchdog --policy-arn <arn>`.

Pass `-var 'budget_alert_emails=["you@example.com"]'` on each plan and apply. Both budgets exclude
credits from the calculation, so they track gross spend. `petedio-monthly-5usd` stays hand-made.

## Rotation

- Discord bot token or DM: re-run `scripts/seed-watchdog-discord.sh`, then bump `value_wo_version`
  on `discord_bot_token` and `discord_dm_channel_id` in `main.tf`, apply, and run
  `scripts/deploy-lab-watchdog.sh`.
- Heartbeat secret: delete the field in Vault, re-run the seed script, bump `value_wo_version` on
  `heartbeat_secret`, apply, then run `scripts/deploy-lab-watchdog.sh`.

## Tests

`python3 scripts/test-offsite-watchdog.py` drives `lambda/handler.py` against fakes. It is not wired
into CI. CI runs `terraform validate` on this root without credentials. Run `terraform plan` from 247 for the real check.

## CloudWatch alarms, lab events and billing alarm

`alarms.tf` adds the CloudWatch layer. It costs about $2 to $3 a month.

| Piece | What it does |
|---|---|
| `lab-dark` alarm | Fires when `HeartbeatAgeSeconds` stays above `heartbeat_max_age_seconds` for two 5-minute periods, or when the checker reports nothing. It emails the `petedio-watchdog-alarms` topic. `extra_alarm_action_arns` takes a failover action later. |
| `check-<name>` alarms | One per entry in `public_checks`, such as Authentik on EC2. They read `CheckUp`. |
| Billing alarm | A fifth notification on the `petedio-credit-burn` budget (`budgets.tf`) emails when gross charges pass `billing_alarm_usd`. It replaces a CloudWatch billing alarm: the organization's service control policy denies SNS in us-east-1, where `EstimatedCharges` lives. It needs no topic and no "Receive Billing Alerts" setting. |
| Lab events | `POST <events_url>` with the heartbeat secret header and a JSON list of up to 50 events. Each event keeps `id`, `ts`, `source`, `level` and `msg`, and lands in `/aws/lambda/petedio-watchdog` as a `lab_event` line. The lab has no sender yet: Alloy forwards only to Loki. A later change adds a sender that converts the lab's event lines to this format, and until then the endpoint receives nothing. |

The function writes its metrics as embedded-metric-format log lines, so the function role needs
no new permission and the boundary policy stays as it is.

CloudWatch Synthetics canaries cost about $10 a month each at a 5-minute rate. The Lambda probes
already check the same endpoints from outside, so this module does not add canaries.

Confirm each email subscription once. AWS sends a message per address and topic, and an
unconfirmed subscription receives nothing.

### Alarm permissions

An admin creates one SNS topic first, `petedio-watchdog-alarms` in us-east-2, with the default access policy. Terraform only reads it.
Put the JSON below in a customer-managed policy named `petedio-watchdog-alarms` and attach it to
`petedio-terraform-watchdog`, as for the budgets policy. An admin identity creates it.

```json
{"Effect": "Allow",
 "Action": "cloudwatch:PutMetricAlarm",
 "Resource": "arn:aws:cloudwatch:*:ACCOUNT_ID:alarm:petedio-watchdog-*",
 "Condition": {"ForAllValues:StringEquals": {"cloudwatch:AlarmActions": [
   "arn:aws:sns:us-east-2:ACCOUNT_ID:petedio-watchdog-alarms"]}}},
{"Effect": "Allow",
 "Action": ["cloudwatch:DeleteAlarms", "cloudwatch:ListTagsForResource",
            "cloudwatch:TagResource", "cloudwatch:UntagResource"],
 "Resource": "arn:aws:cloudwatch:*:ACCOUNT_ID:alarm:petedio-watchdog-*"},
{"Effect": "Allow",
 "Action": ["sns:GetTopicAttributes",
            "sns:Subscribe", "sns:Unsubscribe", "sns:GetSubscriptionAttributes",
            "sns:ListTagsForResource", "sns:TagResource", "sns:UntagResource"],
 "Resource": "arn:aws:sns:*:ACCOUNT_ID:petedio-watchdog-*"},
{"Effect": "Allow",
 "Action": ["cloudwatch:DescribeAlarms", "sns:ListTopics", "sns:ListSubscriptionsByTopic"],
 "Resource": "*"}
```

The condition on `PutMetricAlarm` limits every alarm's actions to the watchdog topic, so
the apply user cannot attach an EC2 stop or another destination. A failover action needs its own
reviewed grant. The policy leaves out `sns:CreateTopic`, `sns:DeleteTopic`, `sns:SetTopicAttributes` and
`sns:Publish`. A user who can create or delete a topic can set its access policy and grant itself
publishing, so an admin owns the topics. If a plan asks for one of these, an admin reviews it.

## Failover switch for `auth.pdlab.dev` (PET-936)

`failover.tf` and `lambda/failover.py` move the `auth.pdlab.dev` CNAME between the Lab tunnel and the
AWS tunnel. It runs in AWS, because a Lab outage also stops the Lab runner. It stays off until you set
`failover_enabled = true`.

A schedule runs it every `check_interval_minutes`. Each tick reads the Lab heartbeat that the watchdog
stores, so the switch is level-triggered: a refused attempt is tried again on the next tick.

| Situation | Result |
|---|---|
| Heartbeat live | Nothing moves. With the record on AWS, it emits `FailbackNeeded`. |
| Heartbeat dark, but `https://auth.pdlab.dev/-/health/live/` answers | Nothing moves. The heartbeat says 247 cannot reach AWS, not that Authentik is down. |
| Heartbeat dark and Authentik not answering, on one tick | It waits. |
| Same, on two ticks in a row, and the AWS host is healthy with a copy under `failover_max_copy_age_hours` | The record moves to AWS. |
| Same, and the AWS host is unhealthy, stale or holds an old copy | It emits `FailoverStuck` and tries again next tick. |
| A manual failback, then a dark heartbeat | The record stays on the Lab for 6 hours, or until the heartbeat returns. |
| Direct invoke `{"action":"switch","to":"aws","drill":true}` | The recorded drill. It still needs the AWS host healthy. |
| Direct invoke `{"action":"switch","to":"lab","confirm_lab":true}` | The failback and the rollback. It refuses without `confirm_lab`. |

**The AWS health proof is the host's own status file,** `backups/status.json` in the Authentik bucket.
It must be under 10 minutes old, with phase `ok`, `server_health` `healthy` and a restored copy. A probe of
`auth-aws.pdlab.dev` proves nothing, because Cloudflare Access answers an anonymous request at the edge,
before the tunnel.

**The AWS copy has an age limit.** `environments/authentik` restores one copy and refuses later ones once
`accept_restore` is false, so the copy ages. Past `failover_max_copy_age_hours` (48) the switch refuses and
emails `stuck`. Until a scheduled copy exists, expect that: the switch is safe and it cannot act.

**Failback is manual on purpose.** A Lab heartbeat does not show that Authentik on LXC 119 serves, and
data written on AWS does not copy back. Check 119, decide what to do with AWS-side data, then invoke the
switch with `confirm_lab`. The `failback` alarm emails you after three live-Lab ticks with the record on AWS.

Three alarms email the alarms topic: `petedio-watchdog-failover-stuck`, `-failback` and `-errors`.

Each rule is covered by `python3 scripts/test-failover-switch.py` (42 checks): one CNAME by exact name, a
record that matches neither tunnel is refused, a read-back after the write, and one `failover_event` log
line per decision without the token.

Known limits:

- Authentik data written on AWS stays on AWS after a switch. A false dark Lab (a dead heartbeat sender,
  or an outage between the Lab and the Lambda URL) can move logins to AWS while the Lab is healthy.
- The Cloudflare token can edit every DNS record in the zone. The code limits itself to one record;
  the token does not.
- `homelab` sets `ignore_changes = [content, comment]` on the `auth.pdlab.dev` record, so
  `authentik_side` only decides where it starts. Read the record, not the variable, to learn the side.

### Failover permissions (an admin adds these before the apply)

The boundary and the apply policy above do not cover this function. An admin identity, not the apply
user, makes the three changes below in one sitting. Until then the apply fails on a named action, which
is the intended stop.

1. **Boundary** `petedio-watchdog-boundary`: add one statement so the role reads the status file.

```json
{"Effect": "Allow", "Action": "s3:GetObject",
 "Resource": "arn:aws:s3:::petedio-authentik-ACCOUNT_ID/backups/status.json"}
```

2. **Apply policy** `petedio-watchdog-apply`: change the Lambda resource from
   `function:petedio-watchdog` to `function:petedio-watchdog*`.
3. **Apply policy**: add an explicit deny, so the apply keys cannot read the DNS token.

```json
{"Effect": "Deny", "Action": ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParameterHistory"],
 "Resource": "arn:aws:ssm:*:ACCOUNT_ID:parameter/petedio-watchdog/failover_cloudflare"}
```

Terraform neither writes nor reads that parameter, so the deny costs nothing. One reader remains: the
apply keys hold `lambda:*` on the function, so they can replace its code and read the token through the
function role. That is the same trust as the keys themselves, which sit in Vault and are read by the Mac
apply. To close it, deny `lambda:UpdateFunctionCode` and `lambda:UpdateFunctionConfiguration` on
`function:petedio-watchdog-failover` for the apply user and deploy that function from an admin identity.
This README leaves that choice to Pedro.

### Enable and drill (Mac, after the permissions above and a copy under the age limit)

1. Run `scripts/seed-failover-dns.sh --profile <aws profile>`. It writes
   `/petedio-watchdog/failover_cloudflare` and prints the Vault cleanup command.
2. Read the Lab tunnel name from the `auth.pdlab.dev` record and the AWS one from
   `terraform output authentik_aws_tunnel_id` in `environments/homelab`, plus `.cfargotunnel.com`.
3. Apply here with `-var failover_enabled=true`, `failover_lab_cname`, `failover_aws_cname` and
   `failover_status_bucket=petedio-authentik-<account id>`.
4. Drill: invoke `petedio-watchdog-failover` with `{"action":"switch","to":"aws","drill":true}`, check
   `https://auth.pdlab.dev` answers, then invoke `{"action":"switch","to":"lab","confirm_lab":true,"drill":true}`
   and check again. Post both payloads and the `failover_event` log lines on PET-936.

`scripts/lab-verify.sh` now asks `https://auth.pdlab.dev/-/health/live/`, because the Terraform record
ignores content changes and no plan shows a record that points at a dead tunnel.
