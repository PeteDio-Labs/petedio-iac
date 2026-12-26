# Fewer Mac steps

Most Mac steps come from three gaps. This page names each gap, the fix and the order, so a
thread knows which Mac step to remove next. Pedro dropped a Discord approve button on
2026-12-06: he taps `lab-write` from the GitHub link.

```mermaid
flowchart LR
  subgraph before[Before: a Mac step]
    S1[seed script<br/>root Vault token] --> V1[(Vault)]
    P1[apply-vault-config.sh<br/>root Vault token] --> V1
  end
  subgraph after[After: a tap]
    C[callers.yml<br/>internals list] --> K[keys.yml<br/>sync, one tap]
    K --> V2[(kv/callers/internal/name)]
    D[deploy-* policy<br/>vault-config-apply, one tap] -->|reads| V2
    SVC[service deploy] --> D
  end
```

## Gap 1: the consumer's read grant needed the Mac

Until this change, a `deploy-*` policy could not read `kv/callers/internal/<name>`, so the guard
in `scripts/vault-config-guard.py` refused it and the grant went through
`scripts/apply-vault-config.sh`. The guard now allows exactly one grant of that shape: read
(and list on metadata) of one named key, on a policy whose name starts `deploy-`. It still
refuses a glob, the parent path, `kv/callers/edge` and any write capability. Each policy may read
only the key the guard's `INTERNAL_READS` table lists for it, and at most one. To let another
service read a minted key, add a line to that table in a reviewed PR.

Since PET-993 the same holds for every read. The guard grants a policy only the paths its table
row lists, so a deploy policy for a new service needs a row in `KV_READS` in the PR that adds it.
[`vault-config-apply.md`](vault-config-apply.md) lists the tables.

## Gap 2: a seed script mints a bearer the key manager can mint

`keys.yml` already mints an `internals` entry in `secrets/callers.yml` into
`kv/callers/internal/<name>`. To retire a seed script that mints a random bearer:

1. Add the name to `internals` in `secrets/callers.yml`.
2. Dispatch `keys.yml` with `action=sync` and tap `lab-write`.
3. Grant the service's `deploy-*` policy a read of the key (gap 1), and tap `vault-config-apply`.
4. Make the deploy read `kv/callers/internal/<name>` first and fall back to the old field,
   as `scripts/internal-callers.sh` does for tracerr and search (PET-978).

## Gap 3: hand-named policies such as `pete-bot-cd`

The gated apply writes `deploy-*`, `plane-ci` and `secrets-register` policies. The guard also
accepts an update to `pete-bot-cd`, pinned to its exact path set (`CD_POLICIES` in
`scripts/vault-config-guard.py`). The policy may drop a path or gain one `kv/callers/internal/<name>`
read. It may not gain another service's secret or another signing role.

The guard accepts this only after the apply token can write `sys/policies/acl/pete-bot-cd`. That
change is in `vault-config-apply.tf`, which the guard protects, so it takes one
`apply-vault-config.sh` run by Pedro. After that run, a `pete-bot-cd` change needs no Mac step. The
`pete-bot-cd` role stays a Mac step. To pin another hand-named policy, add it to `CD_POLICIES` and
to `POLICY_NAME_WRITABLE`, then repeat the single Mac run.

## What stays with Pedro

| Kind | Examples | Why |
|---|---|---|
| Created in an outside account | GitHub App keys, Proton, Discord, Anthropic | The account owner makes the secret. |
| Root or privileged Vault changes | `vault-config-*`, break-glass, SSH CA | The guard refuses them on purpose. |
| Minted through another system's API | Cloudflare tokens, Plane PATs, MinIO service accounts | A gated workflow can do this once a parent token sits in Vault. See PET items for each. |

## Order

1. Gap 1 and the first `internals` migration (llm-gateway, which already uses the key manager).
2. Migrate the other random-bearer seeds, one PET item each.
3. Mint Cloudflare tokens from a parent token, in a separate reviewed PR (trust boundary).

## Rule for changes to the gated path itself

A change to `scripts/vault-config-guard.py`, `scripts/vault-config-watch.py`,
`vault-config-apply.tf`, `keys.tf`, `lab-playbook-guard.py` or
`ansible/playbooks/services/configure-runner-write.yml` needs a Codex review on high or Pedro's
own review. A Claude review does not stand in for either, because these files decide what every
other review can miss.

## December 2026 review (`PET-1351`)

I read the comments headed `Host step` in the `petedio-pm` queue, dated December 1 to 26. Of 160, 36
are results, so 124 ask a host for work. A revised step counts again. The sorting is by hand, so
treat a count as approximate.

| Kind | Dec 1-15 | Dec 16-26 | Total | What removes it |
|---|---|---|---|---|
| Playbook or deploy script on a host | 22 | 23 | 45 | Proposals 1 and 2 |
| Vault config apply | 13 | 3 | 16 | Mostly done: the two Vault apply workflows. Sign-in changes stay on the Mac. |
| Read-only check | 11 | 4 | 15 | Proposal 5 |
| GPU and Windows laptop work | 0 | 14 | 14 | Nothing planned: the hardware is the point |
| Placing or rotating a credential | 5 | 7 | 12 | Proposal 4 |
| Terraform applied by hand | 9 | 1 | 10 | Mostly done: `aws-apply.yml` |
| Browser settings | 1 | 9 | 10 | Proposal 3 |
| Merge a PR | 2 | 0 | 2 | Done: threads merge |

The 45 playbook and deploy steps, against the runner paths on December 25:

| Today | Steps |
|---|---|
| `petedio-media-iac` role, which has no runner path | 9 |
| Playbook or script the runner does not list, such as `code-ide-251`, Loki and n8n | 15 |
| Commands typed on a host | 9 |
| Part of the step has a runner path | 7 |
| All of the step has a runner path | 5 |

`queue.py add` in `petedio-pm` refuses a step of the last two rows unless it states why.

### Proposals that wait on Pedro

Each one widens what a runner or bot can do, or touches a credential, so none is built.

| # | Proposal | Removes | Risk |
|---|---|---|---|
| 1 | `playbook_check`, and `playbook_apply` behind the tap, for `petedio-media-iac` roles | Up to 9 | The runner gets SSH to the media guests |
| 2 | Add `configure-n8n.yml` and `configure-logs.yml` to the guest list, and a `deploy-code-ide-251.yml` | Up to 11 | The runner gets root on three more guests |
| 3 | Declare GitHub rulesets and Cloudflare Access in Terraform, applied behind the tap | Some of 10 | A stored token that can change sign-in |
| 4 | A tapped workflow that mints random internal tokens into Vault | Some of 12 | The runner can create a credential. Vendor keys stay manual. |
| 5 | More `lab_probe` targets: unit state and GPU state on a guest | Some of 15 | A wider read on the runner |
