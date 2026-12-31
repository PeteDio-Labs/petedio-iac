# Apply a protected Vault change with a tap

`PET-1028`. `vault-config-protected-apply.yml` applies the changes in
`environments/homelab/vault-config` that the first gated apply refuses. Before it, each of those
was a Mac run of `scripts/apply-vault-config.sh` with the root token.

## Which path a change takes

| The change | Path | Tap |
|---|---|---|
| A `deploy-*` policy or role, `plane-ci`, `secrets-register`, the `pete-bot-cd` policy | `vault-config-apply.yml` ([vault-config-apply.md](vault-config-apply.md)) | `lab-write` |
| Any other policy; a JWT, AppRole or token role; a new `file` or `syslog` audit device | `vault-config-protected-apply.yml` | `vault-admin` |
| `vault_protected_*`, `vault_config_*`, break-glass, a sign-in mount or its config, the web sign-in role, MFA, the SSH CA, a secret mount, a quota, an SSH role that is not `deploy-*`, any delete, replace or rename | `scripts/apply-vault-config.sh` on the Mac | Pedro, in the Mac session's chat |

The protected apply plans the whole root. It applies first-gate changes too when they wait in
the same plan.

One refused change stops the whole plan. Merge a change that needs the Mac when the Mac is ready
to apply it, so it does not hold up the cloud apply.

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

If the guard prints `REFUSED`, nothing applies. The line under it says why.

## What the guard refuses

The second gate fails closed. What it does not read, it refuses, and a refusal is a Mac step.

| It refuses | Why |
|---|---|
| A delete, a replace or a rename | The token has no delete, and a rename leaves the old name live |
| A Mac-only address or name (the `default` policy included), and any name that is not a plain lowercase name | Vault lowercases and trims names, so `Vault-Config-Apply` is `vault-config-apply` |
| Two addresses with one name, for every type | A write is an upsert, so the second would replace the first with no history |
| A policy it cannot read in full: the legacy `policy` attribute, a quoted attribute name, a leading slash, a comment after code, an escape, a heredoc, a dollar sign or a brace in a string | Each one made Vault 2.0.1 grant something a looser reader missed |
| A wildcard where the mount name goes, such as `k*` or `+/data/x`, and a `.` segment | It could match any mount, `kv/admin` included |
| A grant to sign for an SSH role that is not `deploy-*` | The other roles reach more hosts |
| Any path that could match under `kv/<api>/admin`, whatever the capability | `kv/admin` holds the root token and the unseal material |
| Outside `kv/`, a grant of more than read, list or deny with no row in `PROTECTED_GRANTS` | Such a grant can change who may do what, or mint a credential |
| A read of raft storage, raw storage or cubbyhole with no row | It hands out the whole store |
| A role attribute the guard does not read, when it is set | A provider release that adds one must not pass unjudged |
| A role that gains a policy which grants more than reads of `kv/` secrets and plain reads, or one this root does not declare | The policy's grants would reach a new caller unjudged |
| A JWT role without `ref` main and a workflow file on main, or a `sub` of main | A repository alone, a `pull_request` sub or an environment sub lets any branch sign in |
| A JWT role update that moves `repository`, `ref`, `workflow_ref` or `sub`, drops a claim, or widens its event or environment. Adding a claim, or dropping one value from a list, passes | An update narrows, and never changes who signs in |
| A new policy without `allow_overwrite = false` | The provider would overwrite a policy of the same name |
| A JWT or AppRole role with no `token_ttl` or `token_max_ttl`, or an update that raises one | The mount's default would decide the token's life |
| An AppRole role with no secret id, a fixed role id, a public or new address, or an update that unsets or raises `secret_id_ttl` or `secret_id_num_uses` | A role id alone must not sign in, and a secret id stays bounded |
| An update that drops a setting the guard does not read, such as `bound_subject` or `disallowed_policies` | It may be what narrows the role |
| A token role that gains an allowed policy, drops or raises its explicit cap, or raises its period | Whoever may mint from it would get the policy, or a longer token |
| An audit device that is not `file` or `syslog`, or that sets `log_raw`, `hmac_accessor` or a prefix | A raw device logs every token in clear |
| A file audit device outside `/opt/vault/logs/`, or with a mode other than `0600` | The log holds every request |

An SSH role may leave `algorithm_signer`, `allowed_domains_template` and `not_before_duration` out.
The guard accepts each as unknown only when the code does not set it.

A policy that uses a `PROTECTED_GRANTS` row may be held only by the roles `GRANT_HOLDERS` lists for it.
A token keeps its policy until it expires, up to 24 hours after a role drops the policy.

A new grant outside `kv/` needs a row in `PROTECTED_GRANTS` in `scripts/vault-config-guard.py`,
in the same pull request, where a reviewer reads it.

The guard does not judge intent. It passes a policy that gains a wide `kv/` read, write or
destroy outside `kv/admin`, such as `kv/data/iac/*`, and a role that gains a policy holding
such a read. It also passes a policy a role already holds that later gains a `deploy-*`
signing grant. The
plan log prints both, with values, for the approver.

Two limits the guard cannot close offline:

- It sees duplicate names only among resources this root declares. A create under the name of a
  role someone made by hand replaces that role. `vault-config-watch.yml` reports such strays.
- The plan log comes from the plan job on the shared runner. A compromised shared runner could
  print a log that differs from the plan. It cannot change what applies: the apply job plans
  again from `main` on runner-write-250, and the guard judges that plan.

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

Treat a tap on `vault-admin` as lending root to runner-write-250 for 10 minutes. The job holds
a token that can write any policy and most roles. The guard reads the plan. It does not read the
runner. A runner that is already compromised could use the token for a write that is not in the
plan: a policy and a role for itself that read every secret, or a write to
`sys/policies/acl/Vault-Config-Apply`, which Vault lands on `vault-config-apply` past the
policy's read-only stanza (proved on Vault 2.0.1; no policy can close it). Three things answer
that:

- runner-write-250 takes jobs from four workflow files on `main` and nothing else
  ([lab-write-runner.md](lab-write-runner.md)).
- The audit watch lists what the token wrote, from Vault's own log. A write that is not in the
  plan job's list is the signal, and a write to a name with a capital, a space or any character outside a plain name is always a finding. `vault-config-watch.yml` also reports any policy or role in
  Vault that `main` does not declare.
- The token cannot touch the root-token path, the seal, the sign-in mounts or MFA, so the Mac
  can always take Vault back.

The Mac path with the root token had none of the first two.

## Set it up once

| Step | Who | Why not a workflow |
|---|---|---|
| FIRST: create the `vault-admin` environment in the repository settings, with required reviewer Pedro and deployment branch `main` only | Pedro, in a browser | Environments are a repository admin setting. GitHub creates a missing environment with no reviewer, so this comes before the Vault apply. Both jobs also check it before any token is minted (`scripts/vault-admin-environment-check.sh`) |
| Apply `vault-protected-apply.tf` with `scripts/apply-vault-config.sh` | The Mac, on Pedro's word | No path may create its own grants |
| Run `ansible/playbooks/services/configure-runner-write.yml`, which adds this file to the runner's gate | The Mac | The play changes the gate that guards the tapped token |
| Dispatch `deploy-metrics.yml`, which gives the audit watch the `admin-apply` rule | A thread | It is a workflow |

Until the gate on 250 lists the file, the apply job is refused by the runner and nothing is
minted.

## Tests

- `python3 scripts/test-vault-config-guard-protected.py`: the second gate.
- `python3 scripts/test-vault-config-guard.py`: the first gate, unchanged.
- `python3 scripts/test-vault-audit-watch.py`: the `admin-apply` rule.
- The policy itself was loaded into a Vault 2.0.1 dev server and tried with 50 requests. The
  pull request lists them.
- `scripts/vault-admin-environment-check.sh` was run against a local copy of the GitHub answer
  for five cases. Nobody has run it in Actions yet: if the job's token cannot read the
  environment, the plan job stops with the HTTP code and nothing is minted.
