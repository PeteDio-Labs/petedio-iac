# Vault sign-in through Authentik (PET-946)

Vault's OIDC method signs in through Authentik. The root token stays the break-glass login. You reach the page on the public name, `https://secrets.pdlab.dev`, and on the Lab address, `https://192.168.50.223:8200`. The public name has no Cloudflare Access gate: Pedro decided on 2026-12-08 that Vault's own Authentik sign-in is the login, because the OIDC redirect has to come back to the page. See "Public name" below.

## What a sign-in can do

The `pedro` OIDC role grants the `keys-list` policy (`vault-config/keys.tf`). That policy lists and reads metadata under `kv/callers/edge`: agent names, versions and owners. It reads no secret value. It also grants `pedro-intake` (`vault-config/oidc.tf`), which writes the records under "Type in a vendor key" and cannot read them. To widen either, change it in its own PR.

The role also sets `bound_audiences` to the public client ID of the Authentik `vault` application (PET-1015). If you recreate that application, update `vault-config/oidc.tf` and run `scripts/apply-vault-config.sh` in the same step. Until then, every Authentik sign-in fails. The break-glass login is unaffected.

## Set up

1. Merge the PR.
2. On the Mac, run `scripts/apply-vault-config.sh` to mount `auth/oidc` and create the `pedro` role.
3. On the Mac, run `scripts/seed-authentik-api-token.sh --profile <aws profile>`. The `bootstrap_token` at `kv/services/authentik` is rejected by Authentik (`403 Token invalid/expired`), so this script mints a working one. It finds the AWS Authentik host (the copy that serves `auth.pdlab.dev`), runs Authentik's own `ak shell` there through SSM to create an API token for `akadmin`, writes it to `kv/admin/authentik-api` (key `api_token`, a prefix only the root token reads), and proves it with one call to the Authentik API. The key never appears in an argument or in the output. The token expires after 4 hours, because SSM keeps the command's output for 30 days. That is enough for the next step. After a return to the lab, pass `--lab` instead: it mints on LXC 119 through pve03, with a 24-hour token. Signing in does not use it, so nothing breaks when it dies. To run the seed again later, run this script again.
4. On the Mac, run `scripts/seed-vault-oidc.sh`. It reads `api_token`, creates the Authentik `vault` provider and application through the API, then writes `auth/oidc/config` from the client it reads back. It prints no secret and creates nothing if the application exists. If Authentik still refuses the token, make the app by hand (slug `vault`, confidential, implicit consent, scopes `openid email profile`, the redirect URIs in the script) and pass `VAULT_OIDC_CLIENT_ID` and `VAULT_OIDC_CLIENT_SECRET`. The last lines of the output are a read-back: a discovery URL, `client id set : True` and `default role  : pedro`.
5. Sign in at `https://secrets.pdlab.dev` (or the Lab address) with method OIDC, or run `vault login -method=oidc role=pedro`. Each OIDC login asks for a TOTP code; to enrol, run `scripts/seed-oidc-totp-pedro.sh`.

## Public name

`secrets.pdlab.dev` reaches Vault through its own `vault` Cloudflare tunnel (`environments/homelab/cloudflare-vault.tf`, PET-947). The connector runs on LXC 223 and dials out, so Vault opens no inbound port. Four layers protect it:

- **The tunnel verifies Vault's certificate.** The origin is `https://127.0.0.1:8200` with the public copy of Vault's certificate as `ca_pool` and `vault-223` as the server name. No rule sets `no_tls_verify`.
- **The edge denies paths.** The tunnel answers 404 for the userpass, approle and GitHub JWT logins, token creation, and the administrative `sys` paths (init, seal, unseal, rekey, raw, storage, policies, mounts, audit and the rest in `vault_edge_deny`). The page's own calls (`sys/seal-status`, `sys/health`, `sys/internal/ui`, `auth/oidc`) stay open. This is defence in depth: Vault's policy is still the check.
- **The login is OIDC only, for one account.** The `pedro` role binds to one verified Authentik email and grants only `keys-list` and the write-only `pedro-intake`. The break-glass userpass login and its TOTP stay reachable on the Lab address, not on the public name.
- **Rate limits.** `vault-config/quotas.tf` caps each client at 50 requests a second overall and 5 per 10 seconds on `auth/oidc/`, with a block after a breach. The listener trusts `X-Forwarded-For` from loopback only, so a quota counts each visitor.

### Go live

Run these in order. The name stays offline until the last step.

1. Merge the PR. The Terraform apply on merge creates the tunnel, its rules and the DNS record. The record points at a tunnel with no connector, so visitors see Cloudflare's error page.
2. Run `scripts/apply-vault-config.sh` on the Mac. It moves the OIDC role's redirect URI to `secrets.pdlab.dev` and creates the two quotas.
3. Run `scripts/seed-authentik-api-token.sh --profile <aws profile>`, then `scripts/seed-vault-oidc.sh`. The second adds the `secrets.pdlab.dev` callback to the Authentik `vault` provider when it is missing, and changes nothing else.
4. Run `scripts/deploy-vault-seal.sh --key-id <id>`. It renders the listener's forwarded-address settings and restarts Vault, which unseals itself through KMS. Pass the key id: a render without it drops the seal, and the playbook refuses to run.
5. Run `scripts/deploy-vault-tunnel.sh`. It runs `configure-vault-tunnel.yml` for the host settings, places the tunnel token on LXC 223, starts the connector, and proves three requests through the public name: the seal status answers 200, and `sys/init` and the userpass login answer 404.

### Take it offline

Run `scripts/deploy-vault-tunnel.sh --stop`. The name stops answering and the Lab address keeps working.

### Rotate the tunnel token

Run `scripts/deploy-vault-tunnel.sh --rotate`. Reading a token does not change it, so a plain run keeps the old token valid. `--rotate` sets a new tunnel secret through Cloudflare's update-tunnel call, which ends the old token's right to open connections. It then clears the tunnel's existing connections, writes the new token and restarts the connector. Rotate after any suspicion that `/etc/cloudflared/vault.env` leaked.

### Update cloudflared

The connector's package is pinned in `ansible/playbooks/vault/configure-vault-tunnel.yml` by version and SHA-256 of the release's `cloudflared-linux-amd64.deb`. To update, change both values together in a reviewed PR, then run `scripts/deploy-vault-tunnel.sh`.

## Type in a vendor key

To give the lab a key that a vendor made, type it into Vault's own form. Your browser encrypts it,
only Vault opens it, and no script, run or chat sees it (`PET-1355`). Your sign-in can write these
records and cannot read them.

| Key | Form | Fields | Then |
|---|---|---|---|
| Gmail app password for Uptime Kuma | [services/kuma-email](https://192.168.50.223:8200/ui/vault/secrets-engines/kv/kv/create?initialKey=services%2Fkuma-email) | `smtp_user`, `smtp_password`, `email_to` | Ask a thread to run `deploy-uptime-kuma.yml` |
| Synapse Discord bot token | [services/synapse-bot](https://192.168.50.223:8200/ui/vault/secrets-engines/kv/kv/create?initialKey=services%2Fsynapse-bot) | `bot_token` | Ask a thread to run the `pete-bot` deploy |

After a change to `pedro-intake` merges, run `scripts/apply-vault-config.sh` on the Mac first. Until then the
form refuses the save, both tapped Vault applies refuse their whole plan, and the drift watch reports it.

1. Connect Tailscale.
2. Open the form's link and sign in with method OIDC, role `pedro`. Accept the lab's certificate if the browser asks.
3. Enter every field in the table. A save replaces the whole record.
4. Select **Save**.

Use the Lab address, not `secrets.pdlab.dev`: the public name runs through Cloudflare, which can see
what you type. Do not type a key in a browser that an agent drives.

If the record exists, the create form refuses to save. Open the record instead, go to its **Secret** tab,
select **Create new version**, and enter every field again.

After a Synapse token, check that the `pete-bot` deploy log says `synapse token: present`. A wrong field
name leaves the deploy green.

To add a key, give it a record of its own and add the path to the `pedro-intake` policy in
`vault-config/oidc.tf`. A change to the sign-in role applies from the Mac.
