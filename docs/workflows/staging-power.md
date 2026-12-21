# staging-power

Source: `.github/workflows/staging-power.yml`

| | |
|---|---|
| **Trigger** | `schedule` every 5 minutes, `workflow_dispatch` with `mode` (`start`, `stop`, `status`, `auto`). |
| **Runner** | Self-hosted runner on the LAN (LXC 232 or 233, label `[self-hosted, linux, x64, homelab]`) |
| **Touches** | Starts or stops CT 249 (portfolio staging) on pve03 through a certificate fixed to one script. |
| **Vault** | Roles `staging-power-<event>` (`vault-config/staging-power.tf`). |
| **Secrets** | None. |
| **Gates** | <br>• `auto` starts CT 249 when pending UI work has a push newer than the last shutdown, tears it down after promotion to `main`, and shuts it down 24 hours after it started.<br>• `main` only; schedule or dispatch only; no `pull_request`.<br>• The dispatch input is never passed to a shell; `scripts/staging-power.py` reads it from a closed list.<br>• A run that cannot read GitHub or the node fails and stops nothing. |
| **Run it** | `gh workflow run staging-power.yml --ref main -f mode=start`. |



## The node timer

`staging-reap.timer` runs on pve03 every 2 minutes. It calls the node command's `reap` word, which stops CT 249 when no site's clock has time left. It reads only the clock markers in `/var/lib/staging-power`, so it needs no credential and no network, and it does not wait for a GitHub schedule run. GitHub delays scheduled runs by hours, which let the box run past its limit.

- A site's clock has time left while its marker is under 24 hours old. A missing or unreadable marker counts as no time.
- A box started in the last 10 minutes is kept, because `staging-power` writes the marker just after it starts the box.
- A forced `start` (`mode=start`) switches every site on and writes a clock marker for each, so `reap` treats it like any other start. With no pending work on a site's branch, the next `auto` run resets that site, as it does for any served site. A repeat `mode=start` on a running box runs it again, so a start whose site wake failed can finish. `auto` starts the box and switches on only the sites it chose.
- A running box with no readable start time is kept and `reap` exits 5.
- Each run prints how many clocks it examined. Read the journal with `journalctl -u staging-reap` on pve03.

To install the timer, apply `services/configure-staging-power.yml` through `lab-action` (`playbook_apply`, `lab-write` tap).
