# vault-config-watch

Source: `.github/workflows/vault-config-watch.yml`

| | |
|---|---|
| **Trigger** | `schedule` four times a day (11:17, 15:17, 19:17 and 23:17 UTC), and `workflow_dispatch`. |
| **Runner** | Self-hosted runner on the LAN (LXC 232 or 233, label `[self-hosted, linux, x64, homelab]`) |
| **Touches** | Reads only. It plans `environments/homelab/vault-config` without the state lock and lists the policy and role names Vault holds. |
| **Vault** | Role `vault-config-watch`: the plan job's read paths, plus `kv/services/secrets-register` for the notify token. |
| **Secrets** | None in Actions. |
| **Gates** | <br>• No approval: it writes nothing.<br>• Green means Vault matched `main` when the job ran.<br>• Red with `FINDINGS` names an undeclared policy or role, a missing one, or a resource whose plan is not empty.<br>• Red with `NOT PROVED` means a listing or the plan could not be read.<br>• A red run DMs Pedro through pete-bot `/v1/notify` when its result differs from the one the last delivered DM reported. A repeated result stays quiet until that DM is 7 days old, and a failed DM is retried by the next run (`scripts/vault-config-watch-notify.py`). A run that cannot mint sends no DM.<br>• `main` only. |
| **Run it** | `gh workflow run vault-config-watch.yml --ref main`. Read the run summary. |

A merge to `vault-config` that waits for its apply shows as a finding until the apply runs. Why
this job exists: [`docs/runbooks/vault-config-apply.md`](../runbooks/vault-config-apply.md).
