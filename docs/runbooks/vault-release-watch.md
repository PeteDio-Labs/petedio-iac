# Vault release watch (PET-947)

Vault answers on the public internet at `secrets.pdlab.dev`, so a release that fixes a vulnerability matters within hours. A timer on the metrics host (LXC 240) compares the running Vault with Vault's changelog, and the existing alert evaluator DMs you through the Lab-Agent bot.

## How it works

Every six hours, `/usr/local/sbin/vault-release-watch` reads two things:

- **The running version** from `/v1/sys/health`, which needs no token. The script checks the answer against Vault's public certificate.
- **The changelog**, `CHANGELOG.md` in `hashicorp/vault` on GitHub. Each `## x.y.z` section is a released version, and a heading marked Unreleased is skipped. A version counts as a security release when its section holds a `SECURITY:` heading or a CVE number.

It writes `vault_release_*` metrics to the node exporter's textfile directory, and `roles/metric-alerts` evaluates these rules:

| Rule | Fires when | Posts |
|---|---|---|
| `vault-security-release` | A newer release is a security release | `SECURITY RELEASE: ... Update Vault now` |
| `vault-security-release-unpatched` | The oldest unapplied security release is more than a day old | `STILL UNPATCHED: ...` |
| `vault-release-available` | A newer release exists and none is a security release | `A newer Vault release exists` |
| `vault-release-unjudged` | The changelog has no section for the installed version | The check cannot tell what is newer |
| `vault-release-check-stale` | No good run in 14 hours | The check is blind |
| `vault-release-check-unread` | The metrics file never appeared | The check is blind |

A new release changes the `latest` label, so it is a new series and posts again. Updating Vault changes `installed`, which resolves the old series.

## Read it by hand

```bash
ssh root@192.168.50.240 /usr/local/sbin/vault-release-watch --check
```

The output names the installed version, how many versions the changelog held, how many are newer, and which of those are security releases. A failed read exits 1 and prints `FAILED`, and it leaves the last good metrics file as it was.

## Deploy

Run the metrics deploy: `gh workflow run deploy-metrics.yml --ref main`. The play runs the watcher once and fails when it cannot read Vault or the changelog. The alert rules post the day the metrics first show a newer release, so a Vault that is already behind DMs you at once.

## Limits

- The changelog is HashiCorp's own text. A fix they do not label `SECURITY:` and give no CVE reads as a plain update.
- A newer release on another line (for example 2.2 while Vault runs 2.0) counts as newer, because the check compares version numbers only.
