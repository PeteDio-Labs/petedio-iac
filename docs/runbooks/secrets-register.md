# Secrets register

`secrets/register.yml` lists every Vault path the code reads. It records an owner, a rotation
method and an expiry rule for each, and it holds no values (`PET-685`).

## What checks it

| Check | Where it runs | Fails when |
|---|---|---|
| `offline` job | every pull request, GitHub-hosted | code reads a `kv/...` path with no register entry, or an entry has no reader and no `consumers_external` |
| `nightly` job | 06:17 UTC on the homelab runner | the offline failures, plus a path absent from Vault, or an expiry within 30 days |

An expiry never fails the `offline` job. A pull request cannot renew a credential, so a due
entry prints a warning there and the job stays green. Before 2026-12-11 it failed, and one
token with 20 days left turned every pull request red.

The nightly job mints the `secrets-register` Vault role. That role reads KV metadata (path
names, versions and timestamps) and one secret, `kv/services/secrets-register`. It DMs Pedro
through pete-bot when it fails, and the DM names what is wrong and how to renew it.

| Cause of the red run | When the DM goes |
|---|---|
| An entry is due | At 30, 14 and 7 days left, then every day from 3 days left and after the expiry |
| A register problem, such as a path absent from Vault | Every night |
| The check could not finish, such as Vault refusing reads | Every night, with the last line of the log |

Between alert days the run stays red and the DM step says why it sent nothing. To reach a
due entry's rotation method from the DM, write it in the entry's `rotation` field. The checker
retries a Vault read that answers 429 or a server error four times before it gives up. The last line of every run says what it examined, and a run
below 10 entries or 40 files fails.

## Read the generated register

`scripts/secrets-register.py --report [FILE]` renders the register as a table: Vault path, owner,
the Vault roles that can read it (from `vault-config/policies.tf`), the code that reads it,
rotation method, last write and expiry. Every `pull_request` run attaches it as the
`secrets-register` artifact and to the job summary. The nightly run adds a live copy with
last-write times from Vault KV metadata. The report runs the checks first, so a failing register
exits non-zero. It holds no values.

An entry can list `fields` for a credential that shares a path with others, such as the
per-app deploy key in `kv/services/pete-bot` (`PET-724`). A `kind: external` entry can carry
`rotated: YYYY-MM-DD`, which the report prints as its last write.

## Add a secret

1. Add an entry to `secrets/register.yml` in the same pull request that adds the code.
2. Name the script that seeds or rotates it in `rotation`. Write `unrecorded: <why>` when none exists.
3. Set `expiry` to `{rule: none}`, `{rule: ttl_days, days: N}` (counted from the path's last write)
   or `{rule: date, date: YYYY-MM-DD}`.

A path that code reads through a template, such as `kv/services/plane-$name`, needs one entry
for each concrete path (`kv/services/plane-tom`, `kv/services/plane-sonia`). The checker rejects
a wildcard entry, because it cannot read the metadata of a path it cannot name. Write the
date unquoted (`date: 2026-12-31`); a quoted date, an unknown rule or a missing `expiry` fails.
`optional: true` lets a path be absent from Vault. `status: retired` waives the reader,
the Vault metadata read and the absence check for a path kept for history.
`kind: external` records a credential that is not a KV path, such as a Vault token.
`kind: tracked` records a key the lab cannot mint: a Plane PAT, the Anthropic key, a GitHub App key
or the Discord bot token. The entry holds metadata only. It needs `rotate_at` (the page or command
where its owner rotates it, never `unrecorded`) and `expiry: {rule: date, date: YYYY-MM-DD}`, because
the lab cannot read the expiry itself. The check fails an entry without both, and the nightly job
warns on the same days as any dated entry (30, 14, 7 and 3 days, then daily) (`PET-981`).

## Run it by hand

```bash
python3 scripts/secrets-register.py --self-test   # an entry that expires in 7 days must be due
python3 scripts/secrets-register.py               # register against code
VAULT_ADDR=https://192.168.50.223:8200 VAULT_CACERT=environments/homelab/vault-ca.crt \
  VAULT_TOKEN=... python3 scripts/secrets-register.py --live
```

## Set up the nightly job

1. Run `scripts/apply-vault-config.sh` to create the `secrets-register` role and policy.
2. Run `scripts/seed-secrets-register.sh` to copy pete-bot's notify token.
3. Run the `secrets-register` workflow once with `workflow_dispatch`.

## Known gaps

- The checker finds reads by text. A path built at run time without a literal prefix is invisible to it.
- Entries marked `unrecorded` have no seed script. Each is a rotation nobody can repeat.
- AppRole `secret_id` expiry (`PET-687`) is not in the register yet, because a `secret_id`
  is not a KV path and the Mac holds no record of its mint date.

## The claude-ops token (retired)

Pedro retired claude-ops on claude-247 on 2026-12-22 (`PET-1227`). The register no longer tracks
its Vault token, the handoff path or the re-issue workflow. The `claude-ops` policy and token role
leave Vault with one `apply-vault-config.sh` run from the Mac.
