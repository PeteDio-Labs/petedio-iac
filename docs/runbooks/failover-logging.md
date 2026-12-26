# Logs and alerts after the AWS flip

This page is the design for `PET-1029` (`CHG-0018`). It was written before any code. Parts exist on `main` since then, such as
`environments/collector/` and `scripts/seed-collector.ts`, and what is deployed is unchecked. It needs a clean
review of a trust-boundary change before any code merges, because it adds a service that accepts
pushes from outside the lab.

## The gap

Every host pushes logs to Loki on 240 (`alloy_journal_loki_url` in
`ansible/roles/alloy-journal/defaults/main.yml`). The metric alerts and the watchdog also run in
the lab. When the lab is off, nothing ships and nothing pages.

## Design

| Part | Decision |
|---|---|
| Collector | One `t4g.small` in a new `environments/collector` root, with Loki and Prometheus in Docker. It copies the shape of `environments/authentik`: no inbound port, SSM for the shell, config synced from a bucket. |
| Ingress | A Cloudflare tunnel that the collector dials out to, behind a Cloudflare Access service token. The token is the push credential. |
| Hosts | Alloy writes to the lab Loki and to the collector. A failed write to one side does not block the other. |
| AWS services | Authentik on EC2 ships to the collector. |
| Replay | Event IDs stay idempotent, so a replay after the flip does not double post. |
| Labels | `probe_from=lab` and `probe_from=aws`. A target unreachable from AWS never reads as down. |
| Outside watchdog | An alarm in `environments/offsite-watchdog` pages when the collector or the lab goes quiet. |

`PET-934`, the switch panel that the item names, is cancelled. The monitoring row on that panel
is dropped.

## Order of work

1. The `environments/collector` root and its runbook, with a plan-only `aws-apply.yml` root.
2. The seed script for the service token. Pedro runs it (`PET-511`).
3. The Cloudflare tunnel and Access policy in `environments/homelab`.
4. The Alloy dual-write in `ansible/roles/alloy-journal`, behind a variable that is off. The role takes `alloy_journal_standby_url` and the two halves of the service token. No playbook passes them yet.
   Metrics take the same token: set `alloy_journal_standby_metrics_url` on the metrics host, and Alloy
   there reads the lab Prometheus through `/federate` and remote-writes to the collector.
5. The watchdog alarm: `collector_instance_id` in `environments/offsite-watchdog`. It checks the
   instance, not Loki. `lab_dark` in the same root already pages when the lab goes quiet.
6. A game-day flip that proves log lines and a page arrive on the AWS side. This is the same game
   day as `PET-933`.

Each step is its own pull request. Steps 2, 3 and the apply of step 1 need Pedro's tap.

## Open questions

- Which retention fits the credit budget? Loki on a 30 GB volume holds about two weeks of the
  current lab volume. Measure it on 240 before you set it.
