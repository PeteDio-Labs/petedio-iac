# Apply vault-config from CI

To apply a `vault-config` change, merge its PR, then dispatch the `vault-config-apply` workflow
on `main`:

1. The `plan` job needs no approval. It prints what the guard examined, each change it allows
   (with added and removed JWT claims), each change it refuses, and a `plan-digest`.
2. Open the run and approve the `apply` job (`lab-write` environment). It re-plans, refuses if the
   digest differs from the `plan` job's, applies the saved plan, and plans again. The second plan
   must be empty.
3. If the guard refuses a change, use the protected apply ([vault-protected-apply.md](vault-protected-apply.md)). Its
   table says which changes still need `scripts/apply-vault-config.sh` on the Mac.

## The three controls

The apply token can write `deploy-*` policies and roles, and Vault cannot limit what a policy
says. So three controls stand around the token, and each covers what the others cannot.

| Control | When it acts | What it stops or shows |
|---|---|---|
| The guard, `scripts/vault-config-guard.py` | Before the apply, in both jobs | A change that widens access. It refuses the plan. |
| The runner, `runner-write-250` | While the apply job holds the token | Other code on the same box. It takes no other job ([`lab-write-runner`](lab-write-runner.md)). |
| The watch, `scripts/vault-config-watch.py` | After, four times a day | A policy or role in Vault that `main` does not declare. It DMs Pedro once per result, not once per run. |

The watch is detection: it does not undo a write. To respond to a finding, read the run summary,
then remove the undeclared policy or role from the Mac with a root token. The watch has two
limits. An edit that someone makes and reverts between two runs leaves no trace in it; Vault's
audit log on 223 holds that. And it runs on the shared runners, so code there could blind a run.
A blinded run can hide a finding and cannot invent one.

## What the guard reads

The guard parses a policy. It does not search it. It accepts only stanzas of
`path "<path>" { capabilities = [...] }` and full-line comments, in printable ASCII. It refuses
the whole policy on anything else: another attribute, a nested map, a block comment, a heredoc, a
trailing comment, a wildcard, an escape, or a path given twice. So the text it examines is the
text Vault reads.

Each path must then be one of these, with read and list only on `kv`:

- A read the policy's row in `KV_READS` lists, on the data or the metadata side.
- A path in the policy's row in `PINNED_POLICIES` or `CD_POLICIES`.
- The one internal key the policy's row in `INTERNAL_READS` lists.
- `ssh-client-signer/sign/<its own name>`, with `update` only, when `SSH_SIGNERS_OWN` lists the policy.

No rule turns a policy's name into a read. A name is free to choose and a secret is not, so a
policy for a new service needs a row in `KV_READS`, and in `SSH_SIGNERS_OWN` when it signs, in the same PR.

The guard reads a JWT or SSH role attribute by attribute. An attribute it does not know must be
unset, so a provider release that adds a field cannot add a hole. A JWT role:

- attaches the policy of its own name and no other,
- binds `petedio-iac`, `main` and one workflow file on `main`, unless its row in `ROLE_PINS`
  names another repository,
- sets `token_ttl` and `token_max_ttl` to 900 seconds or less,
- keeps every claim it binds on an update, never widens `environment` or `event_name`, and never changes `repository`, `ref`, `workflow_ref` or its subject,
- names the org's audience and no other,
- binds a `pull_request` subject or any repository in the org only when it is `plane-ci`.

The guard also reads the configuration the plan came from. It refuses a provisioner, a data
source, a module, and any resource or provider that is not Vault's, because each one runs code
while the job holds a token. `vault-config-guard.py --static` checks the same on the `.tf` files
before Terraform runs, since a data source runs during the plan itself. That check also pins
`versions.tf`, `providers.tf`, `backend.tf` and `.terraform.lock.hcl` by hash, and
`terraform init` runs with `-lockfile=readonly`: those four files choose which provider binary
runs and where the state and the token go. To bump the Vault provider, change the lock file and
its hash in `PINNED_FILES` in one PR.

A change is a create or an update of one address. The guard refuses any other action, a value
marked sensitive (the approver would not see it), and a name that two addresses declare (a Vault
write replaces what holds the name).

To allow a new read or a new role shape, add a row to the table in a reviewed PR. The tests in
`scripts/test-vault-config-guard.py` hold one passing fixture per kind and change one thing at a
time, and `vault-config-guard-check` runs them on every pull request.

## What the gated path never does

- Delete or replace a resource.
- Change `pete-bot-cd` beyond its pinned path set and one internal key, or its role.
- Change `vault-config-*` policies and roles, the break-glass policy, userpass, MFA, the audit
  device, mounts, the SSH CA, or the `lab-runner` and `pedro` SSH roles.
- Grant a policy path under `sys/`, `auth/` or `identity/`, grant `sudo`, or open a whole mount.
- Attach a policy to a JWT role other than the policy of the role's own name. Use a glob claim or `bound_claims_type`.
- Grant a policy a secret, or an internal key, that its row in the guard's tables does not list. Grant any `kv/callers/edge` key outside a pinned row.
- Create an SSH role that is not `deploy-<name>` signing only for itself, or grant signing on any other role.

`scripts/vault-config-guard.py` enforces the list, and the `vault-config-apply` Vault policy grants writes only to `deploy-*` policies and
roles, plus `plane-ci`, `secrets-register` and the `pete-bot-cd` policy. Everything else is default deny. `python3 scripts/test-vault-config-guard.py` runs the guard's tests.

## First use

The first apply of `vault-config-apply.tf` is a Mac step, because the gated path cannot create its
own role. After it, run the `plan` job alone. A 403 names any path the policy lacks; add it in a
reviewed PR.

## Not included

A Discord alert on each apply. It needs a notify credential this path does not hold.
