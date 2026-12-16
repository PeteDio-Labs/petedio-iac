# Scaffold a new lab service

To start a new service, run `scripts/new-service.py`. It writes the files that the `new-service`
skill lists, so you edit the parts that differ instead of copying a recent service.

```
scripts/new-service.py code-ide --vmid 251 --route code.pdlab.dev --port 8443 \
  --health-flag ok --health-flag ollama --check-prs --description "Browser IDE"
```

## What it writes

| File | Content |
|---|---|
| `environments/homelab/<name>.tf` | The `proxmox-lxc` module with the node's datastore and template |
| `environments/homelab/pool.tf` | The pool member (edit) |
| `ansible/roles/lxc-features/defaults/main.yml` | `nesting=1` for the VMID (edit) |
| `environments/homelab/cloudflare-routes.tf` | An Access route behind Authentik, only with `--route` (edit) |
| `ansible/inventory/<name>.yml` | Its own inventory source |
| `ansible/roles/<name>/` and `playbooks/services/configure-<name>.yml` | A role whose last tasks require every `--health-flag` to be true |
| `secrets/register.yml` and `scripts/deploy-<name>.sh` | Only with `--secret kv/<path>` (repeat per path): a register entry, and a deploy script that reads each path with your Vault token, passes it as an extra var in a 0700 temp directory and stops on a missing value |
| `docs/runbooks/<name>.md` | The operator steps, with `TODO` where you add facts |

## What it refuses

- A VMID that a tracked file, the vault host notes or (with `--check-prs`) an open PR already names.
- A file it would overwrite, or an edit anchor that moved. It writes nothing then.

The script reserves nothing. Run it from fresh `main` with `--check-prs`, and read the plan before you
merge. It does not seed credentials, write a deploy script or edit the vault: use the `vault-seed`
skill and the vault's host note for those. `scripts/test-new-service.py` drives it against a copy of
the real files in CI (`keys-check`).

## Spin a service down

To remove a scaffolded service, run `scripts/new-service.py <name> --teardown`. It deletes the
module, inventory, role, playbook and deploy script, and removes the pool, features and route entries. It keeps the
runbook as history. The merge then plans a destroy of the container. The destroy gate holds that
plan for a tap, and the Proxmox backup is the only copy of the data. In the vault, mark the host note
`status: destroyed` with a dated banner.

## Spin-up and spin-down without a Mac step

Spin-up and spin-down need no Mac step only when CI can create and remove containers and set their
features. Today `roles/lxc-features` converges features as `root@pam`, and the first start needs an
operator restart. The IDE build (PET-1056) owns that privilege change. When it lands, update the
`First deploy` steps that `scripts/new-service.py` writes into each runbook.
