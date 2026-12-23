# The lab-read principal

`lab-read` lets the read actions of `lab-action.yml` reach the Proxmox nodes without root (`PET-1258`,
CHG-0030). Before it, every read action signed the `lab-runner` certificate, which is root on all three
nodes, with no tap.

## How it works

| Layer | What it holds |
|---|---|
| Vault, `vault-config/ssh.tf` | The `lab-read` signer: user `lab-read`, the two runners' addresses, 30 minutes, and `force-command=/usr/local/sbin/lab-read-ssh` in every certificate. |
| Node principals file | The `lab-read` account accepts the principal only with the same forced command, no pty and no forwarding (`ssh_ca_extra_users` in the node group_vars). |
| `lab-read-ssh` | Splits the request into words with no shell and refuses any character outside letters, digits and `:@._!-`. Then it runs `sudo -n /usr/local/sbin/lab-read <words>`. |
| sudoers | The account may run `/usr/local/sbin/lab-read` as root, and nothing else. |
| `lab-read` | Five verbs, each one fixed `pvesh get`: `cluster-resources`, `cluster-backup`, `node-tasks <node> vzdump <1-3>`, `node-tasks <node> vmid <id> <1-20>` and `task-log <node> <upid>`. |

`task-log` reads the log of any well-formed task id on the named node, not only vzdump or guest tasks.
A task log can name guests and paths, so the probe that calls it prints only failure lines.

Root can run `lab-read` too, so a script sends the same command under either certificate.
`scripts/test-lab-read.sh` runs both scripts against stubs: 5 allowed requests and 18 refused ones, each refused with exit 2.

## Roll it out

1. Merge the PR. Nothing changes on a node yet.
2. Apply `vault-config` from the Mac with `scripts/apply-vault-config.sh`. Both guards refuse an SSH role
   that is not `deploy-<name>`, and a policy that signs, so this stays a Mac step, as `lab-runner` does.
   Expect one role created, `lab-read`, and one policy updated, `lab-action-read`.
3. Dispatch `lab-action.yml` with `playbook_check access/configure-lab-read.yml`, then `playbook_apply`
   after Pedro's `lab-write` tap. The play installs the scripts first and the principals file second.
4. Before the tap, read the `playbook_check` output: the role's `apt` task refreshes the package lists on
   each node, which no live read has checked.
5. A later PR moves the probes that read only through `pvesh` (`guests`, `backup_jobs`, `vzdump_log` and
   `node_tasks`) to `lab-read`. `lab-runner` stays for the rest until each one has a verb.

## Add a verb

Add the case to `ansible/roles/lab-read/files/lab-read` with a fixed command and a pattern for every
argument. Add an allowed and a refused case to `scripts/test-lab-read.sh`. Never run caller text through a
shell, and never accept a path.
