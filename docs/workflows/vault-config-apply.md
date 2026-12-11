# vault-config-apply

Source: `.github/workflows/vault-config-apply.yml`

| | |
|---|---|
| **Trigger** | `workflow_dispatch` with input `pet`. |
| **Runner** | Plan: a LAN runner (LXC 232 or 233, label `[self-hosted, linux, x64, homelab]`). Apply: `runner-write-250` only (label `[self-hosted, linux, x64, lab-write]`), which takes no other job ([`lab-write-runner`](../runbooks/lab-write-runner.md)). |
| **Touches** | Plan and apply of `environments/homelab/vault-config` (Vault policies, auth roles) with its own state in MinIO. |
| **Vault** | Plan: role `vault-config-plan`. Apply: role `vault-config-apply`. Both read `kv/iac/minio`. |
| **Secrets** | None in Actions. |
| **Gates** | <br>• `plan` needs no approval; it prints what the guard examined and a digest.<br>• `apply` waits on `lab-write` and re-plans. It applies only when the guard passes and the digest equals the plan job's.<br>• A plan with no changes skips the apply job.<br>• Anything the guard refuses stays a Mac step (`scripts/apply-vault-config.sh`). Limits: `vault-config/vault-config-apply.tf`.<br>• [`vault-config-watch`](vault-config-watch.md) reads Vault afterwards and reports what `main` does not declare.<br>• `main` only. |
| **Run it** | `gh workflow run vault-config-apply.yml --ref main -f pet=PET-<n>`. Pedro approves the apply job. |


