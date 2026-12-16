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
| `docs/runbooks/<name>.md` | The operator steps, with `TODO` where you add facts |

## What it refuses

- A VMID that a tracked file, the vault host notes or (with `--check-prs`) an open PR already names.
- A file it would overwrite, or an edit anchor that moved. It writes nothing then.

The script reserves nothing. Run it from fresh `main` with `--check-prs`, and read the plan before you
merge. It does not seed credentials, write a deploy script or edit the vault: use the `vault-seed`
skill and the vault's host note for those. `scripts/test-new-service.py` drives it against a copy of
the real files in CI (`keys-check`).
