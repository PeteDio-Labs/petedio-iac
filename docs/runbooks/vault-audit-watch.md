# Vault audit watch

The watch reports a privileged Vault write that nobody is expected to make. Vault on 223 writes
each request to a syslog audit device, the journal shipper sends the line to Loki on metrics-240,
and a timer there reads the lines every two minutes.

```mermaid
flowchart LR
  V[Vault 223] -->|syslog audit device| J[journald, vault.service]
  J -->|Alloy, within seconds| L[(Loki on 240)]
  L --> W[vault-audit-watch timer on 240]
  W -->|finding| E[Loki events, kind=vault-audit]
  W -->|page mode| D[Discord DM]
  T[A thread] -->|lab_probe vault_audit| L
```

The watch holds no Vault token and never calls Vault. The record leaves the Vault host before
anyone on that host can edit it, and the file device on 223 stays as the record of last resort.

## What it reports

| Finding | Meaning |
|---|---|
| `privileged-write` | A write to a policy, an auth role, a mount, an audit device or a token-create path, by a caller with no row for it in `vault_audit_watch_allowed`. |
| `root-token` | A root token made requests. One line per address, with a count. |
| `root-change` | Root that carries a declared change ID, from the declared address and inside its window. Recorded in Loki with the change ID, never paged. It stops counting once the change feed shows that change closed, and when the feed cannot be read (PET-1098). The watch keeps every close it learns in its state file, so Loki's retention does not reopen a change. It also remembers each request it let through for a day and pages it if a close dated before the request arrives later, because the feed lags a close by up to 10 minutes. |
| `unknown-address` | A request came from an address that `vault_audit_watch_known_addresses` does not list. Off while the list is empty. |
| `admin-apply` | The protected apply wrote a policy, a role, an audit device or a quota. Expected after a `vault-admin` tap: compare it with the plan job's list ([vault-protected-apply.md](vault-protected-apply.md)). With no tap, treat it as a `privileged-write`. |
| `silence` | No audit line reached Loki for an hour. The device, the journal or the shipper stopped. |
| `overflow` | More than 50,000 lines in one window. The watch judges what it read and resumes there on the next run. |
| `unparsed` | Lines looked like audit entries and did not parse as audit JSON, so nobody checked them. The shipper's redaction can break a line. So can a cut line that arrives without its other part. |

## Who gets a DM (PET-1027)

A DM is for a finding that needs you. A finding in the quiet tier goes to Loki and to the hub as a
`digest` post, which the hub records with no DM. Claude reads it through `lab_catch_up` and
`lab_list_posts`. The tier is two lists in `defaults/main.yml`, and an empty list means everything pages.

| Finding | Tier |
|---|---|
| A rule in `vault_audit_watch_digest_rules` (empty) | digest |
| `admin-apply` | DM: it is the receipt you compare with the plan, and the tapped token can write outside the plan |
| `root-token` from an address in `vault_audit_watch_quiet_root_addresses` (empty) | digest |
| `root-token` from any other address, including 192.168.50.4 (pete-pi-1, unexplained) | DM |
| `privileged-write`, `unknown-address`, `silence`, `overflow`, `unparsed`, a read failure | DM |

A `root-token` or `unparsed` finding also has a repeat window (`vault_audit_watch_repeat_window_seconds`, four
hours). The first DM for a rule, caller, operation, path and address pages. The same finding inside the
window goes to the digest, and the next DM comes when the window ends. A different address pages at
once. The watch keeps the window in its state file, so a state reset pages again.

To make a root step quiet and attributable, mint its token with
`scripts/mint-root-change-token.sh`, so the request carries a change ID.

A refused write is not a finding, because it changed nothing. A root token and an unlisted
address are findings even when Vault refused the request.

A caller is `role:<name>` only when the token's display name comes from that auth method. Token
metadata alone does not count, because whoever creates a token can set it.

Each run ends three minutes behind the clock and reads the previous hour again (the silence limit),
so a line the shipper delivers late is still judged once. A stall longer than that hour is a
`silence` finding.

## Read it

To see what Vault was asked and what the watch found, dispatch `lab-action.yml` with
`lab_probe`, target `vault_audit` and `hours=1` to `hours=24`. The run log lists counts by
caller, operation, path prefix and address, then the findings. The last line says how many
lines it read.

In Grafana, the findings are `{job="events", kind="vault-audit"}` and the raw lines are
`{host="vault-223", unit="vault.service"}`.

## Cut lines

The journal on 223 cuts an audit line longer than 2000 characters into two or more entries.
Vault writes `"type"` last, so only the last entry holds `"type":"response"`. On 2026-12-11 the
Mac counted 276 of 613 response lines cut this way (`PET-1027`). The watch therefore reads every
line of the unit.

- The watch judges a cut line from its first part alone. Vault 2.0.1 writes an entry's keys in
  the order auth, error, request, response, time, type. The first 2000 characters hold who asked,
  whether Vault refused, and what was asked. The part that gets cut is the response.
- Loki takes pushes with no credential, so a host on the LAN can push a fake part between two
  real ones, and no stamp tells them apart. A push cannot change a first part that is already in
  Loki. That is why the watch does not judge the joined line.
- When the request does not end in the first part, the watch tries each line stamped within one
  second after it as the next part, and judges every one that completes the request.
- The watch still joins the parts, only to count them. A rest that no first part accounts for is
  `unparsed`.
- The summary line counts the cut lines judged from their first part and the lines that are not
  audit responses (Vault's own log lines and the whole audit request entries).
- A cut request entry reads the same as its response, and the watch judges the pair once. The
  cost: a request entry carries no refusal. A refused privileged write whose request entry is
  cut is reported as a write. Read the line in Grafana before you act on such a finding.
- The `overflow` finding `cut lines were not judged from their first part` means a crowd of
  part-shaped lines used up the watch's limit. Only a push makes that. The write in such a line
  is named without its caller.
- The probe prints the key order of one whole response. If it does not start with
  `auth,error,request` or `auth,request`, tell the thread: the watch's reading of first parts
  depends on it.
- The watch recognises a first part by its shape: a line that opens an object and parses as far
  as it goes. It does not use the length. The first deploy, on 2026-12-12, read no cut line
  because the parts in Loki were not 2000 characters long.
- After a deploy, the probe's last lines should show cut lines judged from their first part and
  an unparsed count near zero. The probe also prints the shapes of the lines it could not read:
  length, whether the line opens an object, how far it parses, and whether it ends one. It never
  prints their text. Give those shapes to the thread when the unparsed count stays high.
- To turn the handling of cut lines off, set `vault_audit_watch_split_at` to `0`.

## Move from observe to page

The role ran in `observe` until 2026-12-15: findings went to Loki and the journal, and no DM was
sent. It runs in `page` since a 24-hour read showed only root token findings. To take it back to
`observe`, set the mode and dispatch `deploy-metrics.yml`. The steps that moved it:

1. Read a day of findings with the probe.
2. For each routine write, add the narrowest row to `vault_audit_watch_allowed` in
   `ansible/roles/vault-audit-watch/defaults/main.yml`. A row grants nothing in Vault.
3. Fill `vault_audit_watch_known_addresses` from the addresses the probe lists.
4. Set `vault_audit_watch_mode: page` and dispatch `deploy-metrics.yml`.

Do not add a row for a root token. A root session is always worth a line.

## Deploy

| Change | How it lands |
|---|---|
| The syslog audit device (`vault-config/audit.tf`) | `scripts/apply-vault-config.sh` on the Mac. The gated apply refuses an audit device. |
| The watch, its rules and its timer | Dispatch `deploy-metrics.yml` on `main`. No Mac step. |

Land the watch first or second: with no device, the watch reads zero lines and reports
`silence` after an hour.

## Limits

- Loki takes pushes with no authentication. Another host can add a fake audit line. The watch
  judges every distinct line, so a fake line can raise a finding and cannot replace a real one
  that reached Loki. A fake line does reset the `silence` clock, so a LAN host that stops the
  shipper and pushes fake lines hides the stop. Closing that takes authenticated pushes to
  Loki, which is a follow-up.
- One run records 2,000 findings at most and counts the rest in an `overflow` finding. A
  burst of fake lines can push a real finding into that uncounted rest. The burst pages, and
  the audit lines stay in Loki.
- The syslog copy is best effort. journald drops lines above its rate limit, and a caller can
  cause that with a flood. The file device on 223 still holds every line. Raising the limit for
  `vault.service` and reporting journald's "Suppressed" line are follow-ups.
- A line that reaches Loki more than an hour late is not read. The `silence` finding reports
  a gap that long.
- When a flood keeps every run from finishing, `vault-audit-watch-stale` pages and the cursor
  stays put. To move on: stop `vault-audit-watch.timer`, remove
  `/var/lib/vault-audit-watch/state.json`, start the timer. The watch then reads the last
  15 minutes. Read the skipped stretch in Grafana, or on 223 in the file audit log.
- More than 2,000 lines with one timestamp cannot all be read (fewer while a page of very
  large lines has made the watch read in small pages). The watch reports that second as
  an `overflow` and moves on, so a crowd of fake lines is loud and cannot pass unseen.
- The watch shares metrics-240 with Loki. When that host is down, nothing watches. The
  `metric-alerts` coverage rule and `lab-watchdog` report the host.
- A response does not exist for a request Vault dropped before it answered.
- A syslog message has a size limit. An audit line larger than the socket accepts reaches only
  the file device on 223, so the watch never judges it. Nobody has measured that size on 223.
  The first host step measures it, and a watch that reads the file device is the follow-up.
- A finding that Discord or Loki refuses keeps the cursor in place and fails the unit, so the
  same lines are judged again on the next run. A unit that stays failed means nothing new is
  being paged: read `journalctl -u vault-audit-watch` on metrics-240.
- A line the shipper's redaction broke is not JSON. The watch reads every `"path"` and
  `"operation"` text in it. When one path is privileged and one operation is a write, it
  reports a privileged write by caller `unreadable-line`, which no allowed row matches. That
  can report a broken line that was harmless. It cannot be told which path was the request's.
- The watch says nothing when it is killed or cannot finish. It writes
  `vault_audit_watch_last_ok_run_timestamp_seconds` after each run that read its window and
  delivered what it found. `metric-alerts` pages when that is 20 minutes old
  (`vault-audit-watch-stale`) or absent (`vault-audit-watch-unread`), in `observe` mode too.
- One run holds 512 MB at most (`MemoryMax`), and reads one answer from Loki up to 24 MB. A
  page of very large lines is read again in smaller pages.
- Nobody has checked on 223 that Vault audits `sys/generate-root`, `sys/rekey`, `sys/seal` and
  `sys/step-down`. Those rows cost nothing if it does not. The day of `observe` reads answers it.
- A line with a field of the wrong type counts as `unparsed`. The watch reports the count and
  judges the lines around it.
