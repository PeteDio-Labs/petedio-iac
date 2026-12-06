# Apply vault-config from CI

To apply a `vault-config` change, merge its PR, then dispatch the `vault-config-apply` workflow
on `main`:

1. The `plan` job needs no approval. It prints what the guard examined, each change it allows
   (with added and removed JWT claims), each change it refuses, and a `plan-digest`.
2. Open the run and approve the `apply` job (`lab-write` environment). It re-plans, refuses if the
   digest differs from the `plan` job's, applies the saved plan, and plans again. The second plan
   must be empty.
3. If the guard refuses a change, run `scripts/apply-vault-config.sh` on the Mac instead.

## The three controls

The apply token can write `deploy-*` policies and roles, and Vault cannot limit what a policy
says. So three controls stand around the token, and each covers what the others cannot.

| Control | When it acts | What it stops or shows |
|---|---|---|
| The guard, `scripts/vault-config-guard.py` | Before the apply, in both jobs | A change that widens access. It refuses the plan. |
| The runner, `runner-write-250` | While the apply job holds the token | Other code on the same box. It takes no other job ([`lab-write-runner`](lab-write-runner.md)). |
| The watch, `scripts/vault-config-watch.py` | After, four times a day | A policy or role in Vault that `main` does not declare. It DMs Pedro. |

The watch is detection: it does not undo a write. To respond to a finding, read the run summary,
then remove the undeclared policy or role from the Mac with a root token.

## What the guard reads

The guard parses a policy. It does not search it. It accepts only stanzas of
`path "<path>" { capabilities = [...] }` and full-line comments, in printable ASCII. It refuses
the whole policy on anything else: another attribute, a nested map, a block comment, a heredoc, a
trailing comment, a wildcard, an escape, or a path given twice. So the text it examines is the
text Vault reads.

Each path must then be one of these, with read and list only on `kv`:

- The policy's own service secret: `deploy-<n>` or `<n>` reads `kv/data/services/<n>` and
  `kv/data/db/<n>`, with their metadata and child paths.
- Another service's secret that the policy's row in `SERVICE_READS` lists.
- A path in the policy's row in `PINNED_POLICIES` or `CD_POLICIES`.
- The one internal key the policy's row in `INTERNAL_READS` lists.
- `ssh-client-signer/sign/<its own name>`, with `update` only.

The names in `HIGH_VALUE_SERVICES` open more than one service. The own-name rule never grants
them, so only a `SERVICE_READS` row does.

The guard reads a JWT or SSH role attribute by attribute. An attribute it does not know must be
unset, so a provider release that adds a field cannot add a hole. A JWT role binds `petedio-iac`,
`main`, and a workflow file on `main`. A role binds another repository only through its row in
`ROLE_PINS`, which pins its policies too. A role binds a `pull_request` subject or any repository
in the org only when `plane-ci` is its only policy.

To allow a new read or a new role shape, add a row to the table in a reviewed PR. The tests in
`scripts/test-vault-config-guard.py` hold one passing fixture per kind and change one thing at a
time, and `vault-config-guard-check` runs them on every pull request.

## What the gated path never does

- Delete or replace a resource.
- Change `pete-bot-cd` beyond its pinned path set and one internal key, or its role.
- Change `vault-config-*` policies and roles, the break-glass policy, userpass, MFA, the audit
  device, mounts, the SSH CA, or the `lab-runner` and `pedro` SSH roles.
- Grant a policy path under `sys/`, `auth/` or `identity/`, grant `sudo`, or open a whole mount.
- Attach a policy to a JWT role unless it is `plane-ci`, `secrets-register`, `deploy-*` or already on the role. Use a glob claim or `bound_claims_type`.
- Grant a policy another service's secret, or an internal key, that its row in the guard's tables does not list. Grant any `kv/callers/edge` key outside a pinned row.
- Create an SSH role that is not `deploy-<name>` signing only for itself, or grant signing on any other role.

`scripts/vault-config-guard.py` enforces the list, and the `vault-config-apply` Vault policy grants writes only to `deploy-*` policies and
roles, plus `plane-ci` and `secrets-register`. Everything else is default deny. `python3 scripts/test-vault-config-guard.py` runs the guard's tests.

## First use

The first apply of `vault-config-apply.tf` is a Mac step, because the gated path cannot create its
own role. After it, run the `plan` job alone. A 403 names any path the policy lacks; add it in a
reviewed PR.

## Not included

A Discord alert on each apply. It needs a notify credential this path does not hold.
