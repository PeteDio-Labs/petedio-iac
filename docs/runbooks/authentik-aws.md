# Authentik on AWS, with LXC 119 as the standby

AWS serves `auth.pdlab.dev`, and LXC 119 holds a restored copy that is at most a day old. This
runbook covers the four moves between the two: the cutover to AWS, the emergency rollback, the
rollback drill, and the planned return to the lab. Pedro chose this shape on 2026-12-06 over an
automatic switch, because two live copies would fork the data.

The diagram is at <https://claude.ai/artifact/KCPSDfd1ncRj67j5R1tb9X>.

## The parts

| Part | Where | What it does |
|---|---|---|
| AWS host | `environments/authentik` | Runs Authentik. Dumps to `backups/` at 07:30 UTC and writes `backups/LATEST`. |
| Switch | `var.authentik_side` in `environments/homelab/cloudflare-authentik-aws.tf` | Points `auth.pdlab.dev` at the `lab` or the `aws` tunnel. A merge moves it. |
| Standby | `ansible/roles/authentik-standby`, inside LXC 119 | Restores what `LATEST` names four times a day, while 119 is armed and its server and worker are stopped. |
| Standby key | `scripts/seed-authentik-standby.sh` | A read-only AWS key for `backups/`, in Vault and in 119. |
| LDAP outpost | LXC 119, service `ldap` | Stays in the lab. The standby role sets its `AUTHENTIK_HOST` to `https://auth.pdlab.dev`, so it follows the copy that serves. `--final` refuses while it asks the local server. |
| Alerts | `ansible/roles/metric-alerts`, rules `authentik-standby-*` | Fire when the standby is unread, not valid, stale, idle (stopped and not armed), running while armed, or not running. |

Every OIDC client names `auth.pdlab.dev`, and both copies hold the same database contents and the same secret key.
So the Vault sign-in, the Cloudflare Access login and each app need no change in any move here.

## What each move costs

| Move | Sign-in pause | Data lost | Needs AWS up |
|---|---|---|---|
| Cutover to AWS | About 20 minutes | None | Yes |
| Emergency rollback | Until the merge applies, about 5 minutes | Changes since the last nightly backup | No |
| Rollback drill | None | None | Yes |
| Planned return to the lab | About 20 minutes | None | Yes |

People who are already signed in to an app keep working during a pause. A pause stops only a
sign-in that has to reach Authentik.

## Cutover to AWS

Do the first four steps on any day. Steps 5 to 9 are the cutover, and they need Pedro at a
computer for two approvals.

1. **Build the host.** Dispatch `aws-apply.yml` with `root=authentik` and `apply=true`, and
   approve the `lab-write` job. The plan lists what it creates. On a root whose state holds no
   resource, also set `first_apply=true`, or the run refuses the empty state. Leave it off on
   every later apply.
2. **Rehearse the copy.** Pedro runs `./scripts/seed-authentik-aws.sh --profile <profile> --copy-data`.
   119 keeps serving. Open `https://auth-aws.pdlab.dev` and sign in to check the copy.
3. **Install the standby.** Pedro runs `./scripts/seed-authentik-standby.sh --profile <profile>`.
   Then dispatch `lab-action.yml` with `playbook_apply` and
   `services/configure-authentik-standby.yml`. Until the cutover arms it, each run reports
   `serving` or `disarmed` and restores nothing, even when 119 is stopped for maintenance.
4. **Check the versions.** `authentik_version` in `environments/authentik/variables.tf` and in
   `ansible/roles/authentik/defaults/main.yml` must be equal, and 119's Postgres must be 16 or
   later. The standby does not restore a backup from another version or into an older Postgres.
5. **Final copy.** Pedro runs `./scripts/seed-authentik-aws.sh --profile <profile> --final`. It
   stops 119's server and worker, copies, waits for the AWS host to restore that exact copy, and
   compares five row counts. When anything fails it starts 119 again and exits non-zero. When it
   passes it prints `FINAL COPY PROVEN`. It then arms the standby with that copy's stamp. An armed
   standby restores only a backup of that copy or a later one, so a backup of a rehearsal copy
   never replaces the cutover database.
6. **Move the name.** Merge the cutover change, which sets `authentik_side = "aws"` in
   `environments/homelab` and `accept_restore = false` in `environments/authentik`. The apply on
   merge moves the record, with no approval.
7. **Close the restore.** Dispatch `aws-apply.yml` with `root=authentik` and `apply=true` at once,
   and approve it. The host then refuses any later copy. One change carries both settings, so
   the pause is one merge long. In the minutes between steps 6 and 7 the host would still accept
   a copy, but `--copy-data` and `--final` refuse to make one: 119 is stopped and armed.
8. **Check each client.** Sign in to Vault (`vault login -method=oidc`), to one Access app such
   as Plane, and to the dashboard. Run one LDAP bind against 119. When one fails, roll back.
9. **Deploy the checks.** Deploy `metric-alerts` from `main`, so the `authentik-standby-*`
   rules take effect. Uptime Kuma's `authentik` monitor and `lab-verify.sh` read
   `https://auth.pdlab.dev/-/health/live/`, so they follow the serving side with no change.

To abandon the cutover between steps 5 and 7, run `./scripts/seed-authentik-aws.sh --start-lab`.
Every start of 119 from these scripts disarms the standby, so a 119 that has served is never
restored over, even when it is stopped later. The drill start is the one exception.

## The markers on 119

119 is in one of three states, and `authentik-standby.sh status` names it.

| State | Means | Who puts it there |
|---|---|---|
| `serving` | Its server or worker runs. Nothing restores over it. | Any start. |
| `standby`, with `armed=<copy>` | Stopped, and restores each AWS backup. | `--final` after a proven copy, or `--rearm`. |
| `disarmed`, with `armed=no` | Stopped, and nothing restores. Its copy ages. | A start removed `armed`, and someone stopped 119 later. |

Every start that disarms also writes `served-at`, the record that 119 ran as a live copy.
`status` prints it as `served_at=`. `--final` clears it, because that copy carries 119's data to AWS.

`disarmed` is right only for a short stop while the lab serves. The `authentik-standby-idle`
alert fires on it after about 15 minutes. What to do depends on which copy serves:

- **The lab serves** (after a return or a rollback). Start 119 again with
  `./scripts/seed-authentik-aws.sh --start-lab --force`. Do not re-arm it: the lab
  holds the newer data, and a restore would replace it. `accept_restore` is still `false` then,
  so that setting does not tell the two cases apart.
- **AWS serves**, and `auth.pdlab.dev` never pointed at the lab since 119 was last armed. This is
  a drill started without `--drill`, or a return abandoned before the name moved. Run
  `./scripts/seed-authentik-aws.sh --profile <profile> --rearm --discard-lab-writes`.

`--rearm` refuses a 119 that carries `served-at` unless you pass `--discard-lab-writes`. The
standby also refuses any backup taken before `served-at`, armed or not. The first restore after
an arming keeps the database 119 held as `pre-standby-*.dump`, and the standby keeps the two
newest of those.

`--start-lab` refuses a `disarmed` 119, because nothing kept that database current. Pass
`--force` to serve it anyway.

A 119 that runs while it is armed is the drill. `authentik-standby-armed-but-running` fires
when that lasts two hours, because no restore runs in that state. Never use `--drill` for a real
rollback. When 119 runs armed while `auth.pdlab.dev` points at the lab, do not stop it: run
`pct exec 119 -- rm /var/lib/authentik-standby/armed` first, so no restore replaces the lab's data.

`--copy-data` and `--final` copy only from a 119 that serves and is not armed. So a second
`--final` after the cutover cannot replace the AWS database with the older lab one.

## Emergency rollback

Use it when the AWS copy is down or wrong and cannot give a fresh backup.

1. When SSM reaches the AWS host, hold it first, so two copies never take writes. Through SSM,
   run these on the host, in this order. When SSM does not reach it, go on, and do this step as
   soon as it does.

   ```bash
   echo "rollback to the lab" > /opt/authentik/state/HOLD
   systemctl stop authentik-sync.timer
   while [ "$(systemctl show -p ActiveState --value authentik-sync.service)" = activating ]; do sleep 2; done
   cd /opt/authentik && docker compose stop server worker
   ```
2. Run `./scripts/seed-authentik-aws.sh --start-lab`. It prints what 119 holds, refuses a
   half-done restore and a `disarmed` 119, starts 119's server and worker, and disarms the standby.
3. Merge `authentik_side = "lab"` in `environments/homelab`. The apply on merge moves the record.
   The apply needs the lab runner, Vault and GitHub, and none of them signs in through Authentik.

119 holds only the newest backup. When the AWS data itself is wrong, 119 may hold the same fault
within six hours. The bucket keeps each day under `backups/<day>/`; restoring a named older day
is a hand step with `pg_restore`, and a script for it is a follow-up.

Until AWS writes its first backup after the cutover, 119 holds the database from the cutover
itself, and the standby keeps it. After that, 119 serves the last backup it restored. `pct exec 119 -- /usr/local/sbin/authentik-standby.sh status`
names that backup's day. A password or an account changed on AWS after that day is not on 119.

### When a restore is half done and AWS is down

`--start-lab` refuses while `RESTORING` is present, because that database is incomplete. The
standby keeps the last dump it restored on 119's own disk, so no route to AWS is needed:

1. Run `pct exec 119 -- /usr/local/sbin/authentik-standby.sh restore-local`. It runs only while
   `RESTORING` is present, checks the kept dump against its digest, restores it and clears
   `RESTORING`. Each arming removes the kept dump, so it is never older than the cutover.
2. Run `--start-lab` again.

When no kept dump exists, `restore-local` says so. Then restore
`/var/lib/authentik-standby/pre-standby-*.dump` by hand with `pg_restore`, as the standby script
does, and remove `RESTORING`. That dump is the database 119 held when it was last armed, so it
is older.

## Rollback drill

Run it once after the cutover and after any change to the standby. It proves the copy on 119
signs you in, and it never moves `auth.pdlab.dev`.

1. Read `authentik-standby.sh status` in 119. It must say `state=standby` and name a backup day.
2. Stop the timer: `pct exec 119 -- systemctl stop authentik-standby.timer`. Start 119's server and worker with
   `./scripts/seed-authentik-aws.sh --start-lab --drill`, which keeps the standby armed.
3. From the LAN, open `http://192.168.50.119:9000` and sign in with your password and second
   factor. Open the admin interface and check that the user and application counts look right.
4. Stop the server and worker (`docker compose stop server worker` in `/opt/authentik`, inside
   119). Then, with `pct exec 119 --`, run `systemctl start authentik-standby.timer` and
   `systemctl start authentik-standby.service`. The drill wrote to the
   database, so `--drill` marked the copy as changed, and this run restores the backup again.

When you start 119 without `--drill` by mistake, the standby is disarmed. Stop 119 and run
`--rearm --discard-lab-writes`.

Run the drill after the first backup that follows the cutover, when `status` names a backup day.
Before that, 119 holds the cutover database itself and there is nothing to restore after a drill.

Record the date and the result on the PET item. A drill that was never run is not a tested rollback.

## Changing the Authentik version

Authentik refuses to skip a release line and cannot downgrade. The AWS host walks the lines by
itself, and 119 follows after the AWS side is proven.

1. **Name the path.** In `environments/authentik`, set `authentik_version` to the target and
   `authentik_upgrade_path` to the newest patch of each release line between the version that
   runs and the target, ending in the target. Read the release notes of each line first. Apply it
   through `aws-apply.yml`.
2. **The host takes one hop per sync run.** Each hop pulls the image while the old version still
   serves, stops the server and worker, dumps the database to `state/upgrade-pre-<version>.dump`
   and to `backups/upgrade/` in the bucket, and starts the next version, which migrates the
   database. Sign-in is down from the stop until the new version reports healthy.
   `backups/status.json` shows `phase` `upgrading` and the `version` that runs.
3. **A hop that fails or is cut off is put back.** The host restores the dump from before that
   hop, starts the version that wrote it, and reports `error`. `state/upgrade-blocked` exists
   from the stop until the hop succeeds, so no failure repeats the downtime: the host does not
   try that hop again until someone removes the file. A reboot in the middle of a hop leaves
   `state/upgrade-inflight`, and the next run puts the old database back before anything opens
   it. The journal of `authentik-sync` holds the last server lines.
4. **119 stays on the old version until the walk ends.** It is the way back: an emergency
   rollback serves the copy from before the upgrade. Each standby run fails with `skew` during
   that time, and `authentik-standby-not-running` fires after 13 hours. The LDAP outpost on 119
   runs the old version against the new server until step 5.
5. **Move 119.** After the AWS host reports the target in `backups/status.json`, set
   `authentik_standby_version` in `roles/authentik-standby` and `authentik_version` in
   `roles/authentik` to it, and apply `services/configure-authentik-standby.yml`. The role sets
   the tag on the server, worker and ldap image lines in `/opt/authentik/docker-compose.yml`,
   adds a `/data/media` mount beside each `/media` mount, pulls both images, and recreates only
   `ldap`. The server and worker stay stopped. The role keeps a copy of the compose file as
   `docker-compose.yml.pre-version-<time>`.
6. **Wait for one restore.** From step 5 until the next standby run restores an AWS backup of
   the target version, 119 holds new images over the old database, and the old way back is gone.
   Do not start 119 in that time. The AWS host dumps at 07:30 UTC, and `authentik-standby.sh
   status` reports `state=standby` with that day's backup when the two sides agree.

### What the lines from 2024.12 to 2026.11 change

Read from the release notes in the Authentik repository on 2026-12-08, and checked against the
host's own reads that day (no duplicate group name, one tenant, no RAC provider).

| Line | What it changes here |
|---|---|
| 2025.4 | Sessions move from the cache to the database. Expect everyone to sign in again. |
| 2025.8 | The worker gets a different task engine. A quiet instance upgrades while stopped. |
| 2025.10 | Redis is no longer used. The compose file dropped the service and the `/media` mount after the walk ended on 2026-12-08, so it starts 2025.12 and later only. Postgres takes about half again as many connections (9 of 100 were in use). The default `email` scope now sends `email_verified: false`. Nothing in this repository reads that claim; an app that needs it true gets a custom scope mapping. |
| 2025.12 | Group names must be unique, or the migration fails. Files move from `/media` to `/data/media`: the compose file mounts `./media` at both. |
| 2026.5 | The server listens on `[::]` by default. |
| 2026.8 | Forwarded headers count only from trusted proxy networks. The default covers `172.16.0.0/12`, which holds the compose network that `cloudflared` and the server share. |
| 2026.11 | RAC endpoints become devices, and the upgrade stops on extra tenant schemas. Neither exists here. |

The compose file on the AWS host is written by `authentik-sync.sh` from `config/compose.yml.tmpl`
with the tag of the version that runs, so a hand-run `docker compose` there never jumps the
database ahead.

## Planned return to the lab

Use it to leave AWS with no data lost, for example before the credits end on 2027-04-20.

1. Pedro runs `./scripts/authentik-return-to-lab.sh --profile <profile>`. It runs only while
   `accept_restore` is `false` and 119 is the armed standby, and it never arms 119 itself. It
   holds the AWS host, takes a last backup, restores it on 119, compares the row counts and
   starts 119. When anything fails it stops 119, leaves it the armed standby, releases the AWS
   host and exits non-zero. When it passes it prints `RETURN PROVEN`.
2. Merge `authentik_side = "lab"` in `environments/homelab`.
3. Check each client, as in the cutover.
4. Keep the AWS host held for a week as the way back. It still writes a nightly backup of its
   stopped database, which nothing restores: the start in step 1 disarmed 119. Then remove
   `environments/authentik` in its own change. A destroy waits for Pedro's approval.

To abandon a proven return before the name moves, run the three commands the script prints:
stop 119, `--rearm --discard-lab-writes`, then `--release-aws`. `--release-aws` refuses while 119 runs or is
disarmed, so the AWS copy never serves beside a second live copy or without a standby.

After a return, 119 serves and the standby timer reports `serving`, or `disarmed` while 119 is
stopped for maintenance. The AWS host stays held with its sync timer stopped, so it reads no
setting. To move to AWS again:

1. Merge `accept_restore = true` in `environments/authentik` and apply it.
2. Run `./scripts/authentik-return-to-lab.sh --profile <profile> --release-aws`. With
   `accept_restore` true it releases the hold while 119 serves. The AWS host starts its old copy
   on `auth-aws.pdlab.dev` only, as in a rehearsal.
3. Run the cutover from step 5. `--final` replaces that old copy.

## What to read when something is off

| Question | Read |
|---|---|
| What does the AWS host think | `s3://petedio-authentik-<account>/backups/status.json`, or `journalctl -u authentik-sync` through SSM |
| Did last night's backup run | `backups/LATEST`, line 1 names the day |
| What does the standby hold | `pct exec 119 -- /usr/local/sbin/authentik-standby.sh status` |
| Why did a restore fail | `pct exec 119 -- journalctl -u authentik-standby -n 50` |
| Which side serves | `terraform output authentik_side`, or the comment on the `auth.pdlab.dev` DNS record |
