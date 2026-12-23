# Standby collector on AWS

Terraform for the standby log and metric collector (`PET-1029`, `CHG-0018`). The design is in
`docs/runbooks/failover-logging.md`. This root is step 1 of that page.

## What it creates

| Part | Resource | Notes |
|---|---|---|
| Network | VPC `10.73.0.0/24`, one public subnet, an internet gateway | No NAT gateway. The security group has no ingress rule. |
| Host | `t4g.small`, Amazon Linux 2023 arm64, 30 GB encrypted gp3 | IMDSv2 with one hop. Termination protection is on. |
| Stack | Loki, Prometheus with the remote-write receiver, cloudflared | Docker Compose, synced from the bucket every two minutes. |
| Bucket | `petedio-collector-<account>` | `config/` only. Versioned, TLS only, no public access. |
| Role | `petedio-collector-host` with the permissions boundary | Reads its own SSM parameters and `config/`. Writes nothing. |

## What it does not do yet

- **No published push names yet.** `environments/homelab/cloudflare-collector.tf` declares the
  tunnel. After this root is applied, run `bun scripts/seed-collector.ts --profile <profile>`,
  then set `collector_service_token_id` to the id it prints. Until the script writes
  `tunnel_token` to SSM, the host waits and starts nothing.
- **No CI path.** `aws-apply.yml` does not list this root, and `scripts/seed-aws-ci.sh` has no user
  for it. Add both before the first plan. Pedro runs the seed script.
- **No pushes.** Alloy on each host still writes to the lab Loki only (step 4).

## Checks to make before the first apply

- The image tags in `files/docker-compose.yml` are pinned. Confirm each exists before you apply.
- Measure the lab's daily log volume on 240 and size `root_volume_gb` and `retention_days` from it.
