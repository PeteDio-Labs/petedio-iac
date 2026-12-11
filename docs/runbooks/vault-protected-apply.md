# Apply a protected Vault change with a tap

`PET-1028`. `vault-config-protected-apply.yml` applies the changes in
`environments/homelab/vault-config` that the first gated apply refuses. Before it, each of those
was a Mac run of `scripts/apply-vault-config.sh` with the root token.

## Which path a change takes

| The change | Path | Tap |
|---|---|---|
| A `deploy-*` policy or role, `plane-ci`, `secrets-register`, the `pete-bot-cd` policy | `vault-config-apply.yml` ([vault-config-apply.md](vault-config-apply.md)) | `lab-write` |
| Any other policy; a JWT, AppRole, token or SSH role; a new audit device; a quota | `vault-config-protected-apply.yml` | `vault-admin` |
| `vault_protected_*`, `vault_config_*`, break-glass, a sign-in mount or its config, MFA, the SSH CA, a secret mount, the `pedro` and `lab-runner` SSH roles, any delete or replace | `scripts/apply-vault-config.sh` on the Mac | Pedro, in the Mac session's chat |

The protected apply plans the whole root. It applies first-gate changes too when they wait in
the same plan.

## Run it

1. Merge the pull request. It needs a clean high review, because `vault-config/**` is tier 2.
2. Dispatch `vault-config-protected-apply.yml` on `main`. The plan job needs no tap.
3. Read the plan job's log. Each change has a line `ok <address> [action]`, then the policy
   paths, bound claims and attached policies that change. The last line is `plan-digest`.
4. Pedro approves the `vault-admin` job in the GitHub web UI. The apply job plans again and
   applies only when its digest equals the plan job's.
5. The run ends with `apply: N change(s) applied; plan after apply is empty`.
6. The audit watch reports each write as `admin-apply` ([vault-audit-watch.md](vault-audit-watch.md)).
   Compare that list with the plan job's.

If the guard prints `REFUSED`, nothing applies. The line under it says why. A Mac-only address
goes to the Mac. A grant on a system path needs a row in `PROTECTED_GRANTS` in
`scripts/vault-config-guard.py`, in the same pull request, where a reviewer reads it.

## How it holds

```mermaid
flowchart TD
    PR[Pull request to vault-config] -->|clean high review| MAIN[main]
    MAIN --> PLAN[plan job, shared runner<br/>read-only token]
    PLAN -->|guard --protected<br/>prints changes and digest| TAP{Pedro approves<br/>vault-admin}
    TAP --> APPLY[apply job, runner-write-250<br/>10-minute token]
    APPLY -->|plans again, guard,<br/>digest must match| VAULT[(Vault 223)]
    VAULT -->|audit line per request| WATCH[vault-audit-watch, metrics-240]
    WATCH -->|admin-apply: what was written| DM[DM to Pedro]
    GUARD[Guard refuses:<br/>delete, Mac-only address or name,<br/>role with a Mac-only policy,<br/>untabled grant on a system path] -.-> PLAN
    GUARD -.-> APPLY
    POLICY[Vault policy refuses:<br/>delete, own policy and role,<br/>vault-config-*, break-glass,<br/>mounts, MFA, SSH CA, secret ids, tokens] -.-> VAULT
```

Four layers, outermost first. `vault-protected-apply.tf` has the detail.

1. **Binding.** Vault gives the apply token only to this workflow file, on `main`, by dispatch,
   in the `vault-admin` environment. A `lab-write` approval does not unlock it.
2. **Guard.** The second gate in `scripts/vault-config-guard.py` (`examine_protected`).
3. **Policy.** `vault-protected-apply` has no delete and cannot write itself.
4. **Watch.** Every privileged write the role makes is a finding named `admin-apply`.

## What the tap means

For 10 minutes the job on runner-write-250 holds a token that can write any policy that is not
Mac-only. The guard reads the plan. It does not read the runner. A runner that is already
compromised could use the token for a write that is not in the plan, such as a policy and a role
for itself. Three things answer that:

- runner-write-250 takes jobs from two workflow files on `main` and nothing else
  ([lab-write-runner.md](lab-write-runner.md)).
- The audit watch lists what the token wrote, from Vault's own log. A write that is not in the
  plan job's list is the signal. `vault-config-watch.yml` also reports any policy or role in
  Vault that `main` does not declare.
- The token cannot change break-glass, the root-token path, the sign-in mounts or this path's
  own grants, so the Mac can always take Vault back.

The Mac path with the root token had none of the first two.

## Set it up once

| Step | Who | Why not a workflow |
|---|---|---|
| Create the `vault-admin` environment in the repository settings: required reviewer Pedro, deployment branch `main` only | Pedro, in a browser | Environments are a repository admin setting |
| Apply `vault-protected-apply.tf` with `scripts/apply-vault-config.sh` | The Mac, on Pedro's word | No path may create its own grants |
| Run `ansible/playbooks/services/configure-runner-write.yml`, which adds this file to the runner's gate | The Mac | The play changes the gate that guards the tapped token |
| Dispatch `deploy-metrics.yml`, which gives the audit watch the `admin-apply` rule | A thread | It is a workflow |

Until the gate on 250 lists the file, the apply job is refused by the runner and nothing is
minted.

## Tests

- `python3 scripts/test-vault-config-guard-protected.py`: the second gate.
- `python3 scripts/test-vault-config-guard.py`: the first gate, unchanged.
- `python3 scripts/test-vault-audit-watch.py`: the `admin-apply` rule.
- The policy itself was loaded into a Vault 2.0.1 dev server and tried with 42 requests. The
  pull request lists them.
