# Authentik on AWS

Terraform for Authentik on AWS (`PET-932`). It runs the same stack as LXC 119 on one EC2 host, so a lab outage does not take `auth.pdlab.dev` down. The LDAP outpost stays in the lab and connects out to `auth.pdlab.dev`. AWS is the serving copy, and LXC 119 is the standby (Pedro, 2026-12-06). `docs/runbooks/authentik-aws.md` covers the moves between them.

## What it creates

| Part | Resource | Notes |
|---|---|---|
| Network | VPC `10.72.0.0/24`, one public subnet, an internet gateway | No NAT gateway. The default security group has no rules. |
| Host | `t4g.small`, Amazon Linux 2023 arm64, 30 GB encrypted gp3 | IMDSv2 with one hop, so a container cannot read the instance credentials. Termination protection is on. |
| Firewall | Security group with no ingress rule | The login page arrives through the `authentik-aws` Cloudflare tunnel, which the host dials out to. |
| Shell | SSM Session Manager | No SSH port and no key. Tailscale SSH is optional, after `--tailscale`. |
| Bucket | `petedio-authentik-<account>` | `config/` (what the host syncs), `migrate/` (the copy from 119, 14 days), `backups/` (nightly, 14 days). Versioned, TLS only, no public access. |
| Role | `petedio-authentik-host` with the `petedio-authentik-boundary` boundary | Reads its own SSM parameters and bucket. Writes only `backups/`. |

The Cloudflare side is in `environments/homelab/cloudflare-authentik-aws.tf`: the tunnel, the `auth-aws.pdlab.dev` test name, and `var.authentik_side`, which points `auth.pdlab.dev` at the lab or at AWS.

## How the host stays declared

User data installs Docker and a timer, once. Every two minutes the timer runs `files/authentik-sync.sh`, which Terraform keeps in `config/`. The script:

1. Syncs `config/` and installs the compose file, the scripts and a nightly backup timer.
2. Reads `.env` and the tunnel token from SSM. It waits, with exit 0, while either is missing.
3. Restores the newest copy under `migrate/` when `settings.env` says `ACCEPT_RESTORE=true`. It checks each file against the digest in `migrate/READY`, refuses a database with no users, and records the copy's row counts.
4. Leaves the stack as it is while `state/HOLD` exists.
5. Takes one hop along `UPGRADE_PATH` when the version that runs is not `AUTHENTIK_VERSION`.
6. Starts the stack and waits for it to report healthy.
7. Writes `backups/report.txt`: fixed, read-only facts about the host and its database (versions, duplicate group names, disk, memory, the compose network). It prints no value from `.env`. Read it with `aws s3 cp s3://<bucket>/backups/report.txt -` when SSM is closed to you.

It never starts an empty Authentik. A fresh install serves its initial-setup flow to anyone, so the stack stays down until the first copy is restored. Each run writes `/opt/authentik/state/status.json` with what it examined.

To change the Authentik version, set `authentik_version` and `authentik_upgrade_path` here, then run the apply. The host walks the path one release line per sync run and dumps the database before each hop. `docs/runbooks/authentik-aws.md`, "Changing the Authentik version", has the steps, including when LXC 119 follows.

## Cost

About $15 to $18 a month after the credits end on 2027-04-20, and $0 before:

- `t4g.small`: about $12.30.
- 30 GB gp3: about $2.40.
- The public IPv4 address: about $3.65. It accepts nothing; it replaces a $32 NAT gateway.
- S3 and SSM: cents.

The tags `project=petedio-authentik` and `expires=2027-04-20` mark every resource.

## Rollout, rollback and the return to the lab

`docs/runbooks/authentik-aws.md` is the one home for the order of every move: the cutover to
AWS, the emergency rollback, the rollback drill and the planned return to the lab. In short:

- Pedro runs the scripts that place a credential or stop a server (`PET-511`):
  `seed-aws-ci.sh`, `seed-authentik-aws.sh`, `seed-authentik-standby.sh` and
  `authentik-return-to-lab.sh`. Everything else is a merge or an approved run.
- `seed-authentik-aws.sh --final` is the cutover copy. It stops LXC 119, proves the copy by row
  counts, and starts 119 again when the proof fails.
- LXC 119 is the standby. `ansible/roles/authentik-standby` restores this host's nightly dump
  into 119 with its server and worker stopped.
- `authentik-return-to-lab.sh` moves Authentik back to 119 with no data lost. It writes
  `state/HOLD` on this host, which stops the sync timer from starting the stack again.
