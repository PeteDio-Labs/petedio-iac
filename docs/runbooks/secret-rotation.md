# Rotate a lab-made token with one tap

`rotate-secret.yml` replaces a token the lab mints for itself. You dispatch it, read the plan and
tap once. No Mac and no root token are involved (`PET-1026`).

A key that a vendor mints (Cloudflare, GitHub, AWS, Anthropic) does not rotate here. See
[vendor-key-rotation.md](vendor-key-rotation.md).

## Rotate one

1. Dispatch [rotate-secret.yml](https://github.com/PeteDio-Labs/petedio-iac/actions/workflows/rotate-secret.yml)
   on `main` with `action = rotate` and the entry's name. To read the plan without a tap, use
   `action = plan`.
2. Read the plan in the run summary: the record, the fields it replaces, the fields it keeps,
   and the deploys that follow.
3. Approve the `lab-write` environment on the run page in a browser.
4. If a listed deploy waits on its own tap, approve it on its run page. The `deploy` job prints
   the link and waits up to an hour for it.
5. Do what the entry's `prove` line says.

```mermaid
flowchart TD
    A[Dispatch rotate-secret.yml] --> B[plan job: read field names and version]
    B --> C{Pedro taps lab-write}
    C --> D[apply job: same digest?]
    D -- no --> X[Refuse. Nothing written]
    D -- yes --> E[Mint on the runner, write with check-and-set]
    E --> F[Read back version and field names]
    F --> G[deploy job: dispatch the first deploy and wait for it]
    G -- green --> H[Dispatch the next deploy, and so on]
    G -- failed, rejected or timed out --> Y[Stop. Later deploys do not start]
    H --> I[Hosts take the new value as each deploy finishes]
```

## Seed a token for the first time

A `seeds` entry in `secrets/rotations.yml` is a random token that Vault does not hold yet. You do not
need a seed script or the Mac for it (`PET-1355`).

1. Dispatch [rotate-secret.yml](https://github.com/PeteDio-Labs/petedio-iac/actions/workflows/rotate-secret.yml)
   on `main` with `action = seed` and the entry's name.
2. Read the plan in the run summary: the record and the fields it adds.
3. Approve the `lab-write` environment on the run page.
4. Do what the entry's `then` line says. A seed dispatches no deploy.

A seed adds fields and never replaces one. It fails in the plan when a field is present, so a second
dispatch writes nothing. To replace a value, rotate it.

| Entry key | Value |
|---|---|
| `record` | `new` when the run creates the record. `add` when the record exists |
| `fields` | A list of field names |
| `prefix` | Optional. Text such as `n8n=` in front of the value |
| `then` | The one step that makes a consumer read the value |

To add a seed, add the entry, then add `kv/subkeys/<path>` with `read` to both policies. Add
`kv/data/<path>` to `rotate-secret` with `create` for a `new` record, or `patch` for `add`.

## What holds it

| Control | What it does |
|---|---|
| `secrets/rotations.yml` | The only records the workflow can name |
| `vault-config/rotate-secret.tf` | The only records the Vault roles can reach. The check fails when it grants a path more or less than the list needs |
| `kv/subkeys` | The script reads field names and the version. Vault returns no value, so neither role can read a secret |
| Check-and-set | The write names the version the plan read. A second writer makes Vault refuse it |
| Digest | The apply job refuses unless its plan equals the one you read |
| Mask | Each new value is registered with the log masker before any other line prints |
| Deploy order | A deploy starts only after the one before it finished green, so a consumer never gets a value its server does not hold yet |
| One at a time | The workflow holds one lock from its plan to its last deploy. A second dispatch waits, so two rotations never deploy across each other |
| Its own run | The dispatch call returns the id of the run it started, and the job follows that run only |

## If it fails

| Where | State | What to do |
|---|---|---|
| Before the write (digest, 403, check-and-set) | Nothing changed | Dispatch again |
| Read-back disagrees | Vault holds an unexpected version | Read the record in the Vault UI before any deploy |
| A deploy fails, is rejected or times out | Vault holds the new value. The deploys after it did not start, so their hosts keep the old value and still agree with each other | Dispatch that deploy, then each one after it, in the order `rotations.yml` lists |

There is no undo. Hosts read the record only when a deploy runs, so a half-finished rotation is
finished by running the deploys. An undo would need the role to read old values.

## Add a token

A token fits when the lab chooses its value, its record is under `kv/services` and in
`secrets/register.yml`, and every consumer reads it from Vault in a deploy workflow.

1. Add an entry to `secrets/rotations.yml`. Use `fields: all` when every field is a token, or
   list the fields to replace.
2. Add the entry's paths to both policies in `vault-config/rotate-secret.tf`: `kv/subkeys/<path>`
   with `read` in both, and `kv/data/<path>` in `rotate-secret` with `create` and `update` for a
   whole record, or `patch` for named fields.
3. Point the register entry's `rotation` line at the workflow.
4. Run `python3 scripts/rotate-secret.py check`.

The policy change is a `kv/`-only change, so it applies through the protected apply
([vault-protected-apply.md](vault-protected-apply.md)), not the Mac.

## Set up once

The two Vault roles are new, and the protected gate refuses a new role whose policy writes
secrets. So one run of `scripts/apply-vault-config.sh` on the Mac creates them. After that, the
Mac is not part of a rotation.

## Tests

```bash
python3 scripts/rotate-secret.py self-test
python3 scripts/rotate-secret.py check
python3 scripts/test-rotate-secret.py
bash scripts/test-rotate-secret-deploys.sh
```
