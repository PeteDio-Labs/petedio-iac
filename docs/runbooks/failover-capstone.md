# Failover capstone

This page records how each failover service picks a DNS provider, how to add one, and how to
measure the switch. It covers `PET-938`, `PET-939`, `PET-937` and `PET-933` (`CHG-0018`).

## Choose Route 53 or Cloudflare for a name

Cloudflare keeps `pdlab.dev`. Route 53 holds only the delegated `failover.pdlab.dev` zone
(`environments/dashboard/dns.tf`, delegation in `environments/homelab/cloudflare-failover.tf`).
Use the table to place a new name.

| If the service | Use | Why |
|---|---|---|
| Is reached through a Cloudflare tunnel and flips by moving a CNAME | Cloudflare | One record moves. Authentik does this with `authentik_side` in `environments/homelab/cloudflare-authentik-aws.tf`. |
| Has an AWS front door (CloudFront) that must answer when the lab is off | Route 53 | A health check drives a PRIMARY alias, and CloudFront falls back to the lab through an origin group. The dashboard does this. |

Route 53 carries no SECONDARY record. The lab has no inbound port, so the lab side is reached
through the CloudFront origin group (`environments/dashboard/README.md`, "Lab fallback: where TLS
ends").

## Add a failover service

To stand up a Route 53 PRIMARY record with a health check, call `modules/failover-record` from
the service's AWS root:

```hcl
module "failover" {
  source        = "../../modules/failover-record"
  name          = "petedio-svc"
  zone_id       = aws_route53_zone.failover.zone_id
  hostname      = "svc.failover.pdlab.dev"
  target_fqdn   = aws_cloudfront_distribution.site.domain_name
  alias_name    = aws_cloudfront_distribution.site.domain_name
  alias_zone_id = aws_cloudfront_distribution.site.hosted_zone_id
  health_path   = "/api/health"
}
```

The health path must answer 200 only when the service's dependencies work. The module's
`worst_case_switch_seconds` output is the check interval times the failure threshold. A resolver
that cached the answer adds the record's TTL.

`environments/dashboard` declares the same resources by hand. It does not call the module, so
moving it onto the module needs `moved` blocks and a reviewed plan. Do that in its own change.

## One workflow and role per AWS root

`aws-apply.yml` already runs one root per dispatch (`dashboard`, `portfolio` or `authentik`). Each
root has its own plan and apply IAM user, and Vault releases the apply key only after the
`lab-write` tap. The account's service control policy blocks an IAM OIDC provider (`PET-816`), so
a job cannot assume a role, and a separate workflow file per role would add no isolation the
per-root users do not already give. `docs/workflows/aws-apply.md` has the gates.

## Measure the switch

`scripts/failover-drill.ts` polls a URL while you take one side down. It reports the time from the
first failed or changed answer to the first stable answer from the other side:

```bash
DRILL_BEARER=<viewer JWT> bun scripts/failover-drill.ts \
  --url https://dash.failover.pdlab.dev/api/dashboard \
  --side-field source --expect-before lab --expect-after aws --duration 300
```

It exits 1 when it read no answers, never saw the before side, or never reached a stable after
side. The dashboard API names the serving side in the `source` field: `lab`, `aws`, or `pete-bot`
when CloudFront falls back to 237. `/api/health` is answered by AWS only, so it cannot show a
switch. The route needs a signed-in viewer's token, which you pass in `DRILL_BEARER` and never on
the command line. The drill does not cause the outage and does not write to the dashboard.
Run it from a host that reaches the public name, and post the printed line on the PET
item.

## The lab-dark drill

This drill takes the lab away from the outside for 25 minutes and leaves it running inside. It
stops two things. It deletes nothing and changes no config. A host session runs it after Pedro
says go (`PET-933`).

It proves what survives a lab outage. It does not prove a dashboard switch, because the deployed
dashboard has no lab path: see "What this drill cannot prove".

### What goes off, and what should happen

| Off | Command | Expected from outside |
|---|---|---|
| The lab's Cloudflare connector on LXC 112 | On pve03: `pct exec 112 -- docker stop cloudflared` | Lab names, such as `reports.pdlab.dev`, `plane.pdlab.dev` and `mcp-lab.pdlab.dev`, stop answering. |
| The off-site heartbeat on 247 | On 247: `sudo systemctl stop lab-watchdog.timer` | The AWS watchdog posts a DOWN message to Discord, and the `lab-dark` alarm emails. |

Login (`auth.pdlab.dev`, on EC2), the dashboard (`dash.failover.pdlab.dev`) and the portfolio
(`pdlab.dev`) should keep answering.

While the drill runs, the PD Lab connector and Plane are unreachable from the cloud, so Claude
threads lose lab tools. The second alert path on 247 is off too. Lab services keep running, and
the LAN and the tailnet still reach them.

### Before you start

Stop if any line fails.

1. `curl -s -o /dev/null -w '%{http_code}\n'` on each of these, from a device off the home
   network. Write the four codes down.
   - `https://auth.pdlab.dev/-/health/live/`: 200
   - `https://dash.failover.pdlab.dev/api/health`: 200
   - `https://pdlab.dev/`: 200
   - `https://reports.pdlab.dev/`: 302 to the Access sign-in
2. On 247, `systemctl status lab-watchdog.service` shows a recent run with no
   `heartbeat to AWS failed` line. Without a good heartbeat, silence proves nothing.
3. On pve03, `pct exec 112 -- docker ps` lists `cloudflared`.

### Run it

1. Arm the automatic rollback first. Each command starts its service again after 25 minutes,
   even if your session drops.

   ```bash
   # on pve03
   systemd-run --on-active=25m --unit=drill-undo pct exec 112 -- docker start cloudflared
   # on 247
   sudo systemd-run --on-active=25m --unit=drill-undo systemctl start lab-watchdog.timer
   ```

2. Note the time, then run the two commands in the table.
3. After 2 minutes, repeat the four `curl` checks. `reports.pdlab.dev` answers 530. The other
   three answer as before. If `reports.pdlab.dev` still answers 302, another connector serves
   the tunnel: record that, because the drill did not cut the lab off.
4. Sign in to the dashboard on a phone on cellular data. It loads, and login works.
5. Between 11 and 16 minutes, the DOWN message arrives. Record its time.

### Roll back

The timers do it. To end early, run `pct exec 112 -- docker start cloudflared` on pve03 and
`sudo systemctl start lab-watchdog.timer` on 247. Then confirm `reports.pdlab.dev` answers 302
again and the `lab-dark` alarm returns to OK. Post the times and the codes on `PET-933`.

### What this drill cannot prove

`PET-933` asks for a measured switch time between sides. The dashboard cannot switch today:

- The Lambda reads the lab only when `LAB_URL`, `LAB_ACCESS_ID` and `LAB_ACCESS_SECRET` are set.
  `environments/dashboard` sets `TABLE_NAME` alone.
- The CloudFront lab origin needs `lab_access_client_id`, `lab_access_client_secret` and
  `lab_verifies_viewer_jwt`. `aws-apply.yml` passes none of them.

A plan of the dashboard root with `attach_domain=true` on 2026-12-23 read 40 resources and found
0 changes, so the live stack matches this: the AWS copy always answers. `failover-drill.ts` with
`--expect-before lab` fails until the lab path is wired. Wiring it needs an Access service token
for the Lambda, which is a credential and its own change.

