# petedio-iac

Greenfield Terraform + Ansible for the PeteDio homelab→AWS migration. Built
AWS-shaped so graduating to real AWS is a provider/endpoint/variable swap, not a
rewrite. Tracker: Plane (workspace `petedio`, project `PET`, key `PET-<n>`); Linear was retired on 2026-08-13.

## Layout

```
environments/homelab/   # the one environment — one .tf per guest, plus vault-config/ (own state)
  backend.tf            # s3 backend on MinIO 221 (bucket tfstate, versioned, use_lockfile)
  providers.tf          # bpg/proxmox (token auth), vault, postgresql, cloudflare
  variables.tf          # proxmox_endpoint defaults to pve02 (.11); .10 is pve03
modules/                # proxmox-lxc, baremetal-host, postgres-db, cloudflare-ingress
ansible/                # inventory/, playbooks/, roles/ — host-level config for every guest
docs/GOTCHAS.md         # hard-won bpg/MinIO/runner/cluster patterns — READ THIS
docs/runbooks/          # procedures; the finished ones carry a status line at the top
scripts/                # operational helpers, lab-verify.sh among them
.github/workflows/terraform.yml   # validate-on-PR, plan+apply-on-merge
```

## Workflow B (CONVENTIONS §4)

1. File the `PET-<n>` work item in Plane, then branch `pet-<n>-<slug>` off fresh `main`.
2. **On PR:** `init` · `fmt -check` · `validate`, on a **GitHub-hosted** runner with no
   Vault, no LAN and no state. **A plan comment comes from a separate workflow** (`terraform-plan-pr.yml`, PET-866)
   that runs main's copy on the runner after a guard and a provider mirror; the PR's own
   workflow run still holds no credentials (PET-104/163).
3. **On merge to `main` (squash):** `terraform plan`, then `apply`, on the self-hosted
   runner. The apply log is the authoritative plan; the other one is your local run.
4. `plane-sync` moves the Plane item on PR events — draft → In Progress, ready → In Review, merged → In Review (Done needs proof, set through petedio-pm). It is advisory: open the item and look.

State in MinIO S3 with S3-native locking (`use_lockfile`, PET-105) and a
`tf-homelab` CI concurrency group serializing plans/applies; bucket versioning is
the recovery net. Existing local workdirs need a one-time `terraform init
-reconfigure` after the lockfile change.

## Running locally

```bash
cd environments/homelab
export AWS_ACCESS_KEY_ID=...        # MinIO access key (.221)
export AWS_SECRET_ACCESS_KEY=...    # MinIO secret key
cp terraform.tfvars.example terraform.tfvars   # fill in token + ssh key (gitignored)
terraform init
terraform plan
```

**Provider lock files (PET-108):** `.terraform.lock.hcl` is committed so CI runs
exactly the provider builds that were reviewed. After the first init (here and in
`vault-config/`), generate cross-platform hashes and commit the result:

```bash
terraform providers lock -platform=linux_amd64 -platform=darwin_arm64 -platform=darwin_amd64
```

Provider upgrades are deliberate: `terraform init -upgrade` in a PR, reviewed via
the plan.

## Secrets (CI)

CI gets its creds from **HashiCorp Vault via GitHub OIDC** (PET-29). The workflow
mints a GitHub Actions OIDC token (`permissions: id-token: write`), and
`hashicorp/vault-action` exchanges it (JWT auth, role `github-actions` on the
`jwt-github` backend) for a short-lived Vault token, then exports the backend +
provider env from KV v2:

| Vault path (`kv/data/…`) | key | env exported |
|---|---|---|
| `iac/minio` | `access_key` | `AWS_ACCESS_KEY_ID` |
| `iac/minio` | `secret_key` | `AWS_SECRET_ACCESS_KEY` |
| `iac/proxmox` | `api_token` | `TF_VAR_proxmox_api_token` |
| `iac/lxc-ssh` | `public_key` | `TF_VAR_ssh_public_key` |
| `iac/cloudflare` | `api_token` | `TF_VAR_cloudflare_api_token` |

The OIDC `sub` claim is bound (vault-config `auth.tf`) to exactly this repo's
**`push` to `main`** and **`pull_request`** events — nothing else can mint a CI
token. TLS to Vault (self-signed homelab CA) is verified against the committed
`environments/homelab/vault-ca.crt` (base64-encoded into vault-action's
`caCertificate`), never `tlsSkipVerify`.

**Cutover complete (PET-29).** CI sources every cred **solely from Vault**. The 4
legacy repo Actions secrets (`MINIO_ACCESS_KEY`, `MINIO_SECRET_KEY`,
`PROXMOX_API_TOKEN`, `LXC_SSH_PUBLIC_KEY`) were **deleted** once a Vault-only apply
proved green on `main` — the lockout guard: never drop the last static fallback
before the Vault path is proven. The Proxmox token was rotated to a scoped privsep
token (runbook below). Never commit creds; `*.tfvars` is gitignored.

### Runbook — rotate the Proxmox API token (PET-55, done)

A **privsep-1** token scoped to `PVEVMAdmin` + `PVEDatastoreUser` on `/` — narrower
than the old `PVEAdmin@/` bootstrap token, but enough for VM/CT lifecycle + disk
allocation:

```bash
# 1. On the PVE node — mint a privsep token (its OWN ACL, not the user's perms).
pveum user token add petedio@pam iac --privsep 1 --output-format json   # capture .value
pveum acl modify / --tokens 'petedio@pam!iac' --roles PVEVMAdmin,PVEDatastoreUser

# 2. Prove it BEFORE Vault: a local `terraform plan` with TF_VAR_proxmox_api_token
#    = the new token must refresh clean. The old token stays the live fallback
#    until this passes.

# 3. Store the full token string in Vault (KV v2). CI reads kv/data/iac/proxmox.
vault kv put kv/iac/proxmox api_token='petedio@pam!iac=<new-secret>'

# 4. Prove in CI (one apply-on-merge green), THEN revoke the old broad token(s):
pveum user token remove petedio@pam petedio        # the bootstrap PVEAdmin token
```
