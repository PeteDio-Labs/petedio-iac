# Public trace view and account detection

This root serves a read-only list of what lab-agent did, and watches the AWS account
(`PET-806`, `CHG-0012`). It spends AWS credits, which end on 2027-04-20.

```mermaid
flowchart LR
  A[lab-agent in the Lab] -- signed batch --> I[POST /ingest]
  I --> D[(DynamoDB, 30 days)]
  D --> R[GET /traces, off until public]
  R --> P[pdlab.dev page]
  T[CloudTrail] --> B[(S3, 90 days)]
  G[GuardDuty] -- medium or higher --> M[Discord DM]
```

## Monthly cost

These are estimates from list prices, not a bill. Check Cost Explorer after the first week.

| Part | Estimate a month |
|---|---|
| Lambda, API Gateway, DynamoDB at a few thousand traces a day | under $0.50 |
| CloudTrail, one trail of management events, plus S3 storage | under $0.10 |
| GuardDuty, after its 30-day free trial, foundational checks only | $1 to $3 |
| CloudWatch logs, 14 days | under $0.10 |
| Total | about $1 to $4, against the $25 set for `PET-806` |

Each route is held to 1 request a second. A flood that holds that rate on both routes for a whole month
costs about $10, so the total stays under the $25 set for `PET-806`. While a flood lasts, the page and the
publisher can get `429`, and the publisher drops that batch.

## What a trace holds

| Field | Example |
|---|---|
| `at`, cut to the hour | `2027-01-10T09:00:00Z` |
| `surface` | `mcp` or `ask` |
| `steps`: tool name, success, milliseconds | `list_guests`, `true`, `120` |
| `turns`, `tokensIn`, `tokensOut`, `incomplete` | `3`, `2100`, `180`, `false` |

Nothing else is accepted. No question, answer, argument, error text, caller, host or address has a field.
The media assistant and `get_now_playing` are left out, because they show what is being watched.
`notify_pedro` is listed as `other`. The list shows a
trace only when it is `delay_hours` old, 24 by default.

## Go live

Each step depends on the one before it.

1. Merge the pull request. Nothing changes in AWS.
2. Run `scripts/seed-aws-ci.sh --profile <admin profile>`. It creates the two CI users, the boundary and
   the ingest key.
3. Apply `vault-config`, so the CI roles and the pete-bot deploy can read the new paths.
4. Dispatch `aws-apply` with root `trace`, `first_apply` and `apply`, and tap `lab-write`.
5. Set `lab_agent_trace_url` in `ansible/playbooks/configure-pete-bot.yml` to the `ingest_url` output, in a
   pull request, and run the pete-bot deploy.
6. To make the list public, set `public` to `true` in a pull request and apply it. Setting it back to
   `false` applies the same way.

## Limits

- The session that wrote this root could not sign in to AWS. If the account already has a GuardDuty
  detector in `us-east-2`, the first apply fails: add an `import` block for it. A second trail adds a
  charge for management events, so check for an existing one first.
- The account's service control policy can deny CloudTrail or GuardDuty. The apply shows it.
- GuardDuty and its DM run in `us-east-2` only. A resource that a stolen key starts in another region
  raises no DM. The trail does record every region.
- The apply user cannot delete the trail, the detector or a log object. It can still suspend the detector,
  change what the trail records, shorten the log expiry or break the DM. Its key is released only by a
  `lab-write` tap.
