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

## Deploy from the service's own repo

To make a service deploy by CI from its own repository, add `--cd`. The service's repository is
`PeteDio-Labs/<name>` unless you pass `--cd-repo`. The flag adds the pieces that each earlier build
had to learn, so the first deploy needs two taps and one seed, and no host session.

| File | Content |
|---|---|
| `ansible/playbooks/access/ssh-ca-<name>-<vmid>.yml` | Installs sshd in the guest through its node and trusts the Vault SSH CA for the `deploy-<name>` principal |
| `scripts/lab-playbooks.txt` | The allowlist entry for that play (edit), so `lab-action` accepts it |
| `environments/homelab/vault-config/deploy-<name>.tf` | The `deploy-<name>` policy, JWT role and SSH signing role, pinned to the repo's `deploy.yml` on `main` |
| `scripts/vault-config-guard.py` | The `KV_READS`, `ROLE_PINS` and `SSH_SIGNERS_OWN` rows for `deploy-<name>` (edit), so the protected apply accepts the role |
| `ansible/inventory/host_vars/<name>-<vmid>.yml` | The principal, so a later `access/configure-ssh-ca.yml` run keeps it |

With `--cd` the scaffold declares `nesting: "0"` in `lxc-features` (the role fails a node on an undeclared container), drops the sandbox lines that need `nesting=1`
from the unit, and makes root own the binary. That removes the features run and the container
restart. The role copies the binary when the deploy workflow passes `<name>_binary_src`.

It refuses a name whose play name reaches 32 characters, because `scripts/lab-action.sh` masks every
word of that length in its log and the run then fails with "without its summary line" (PET-1152,
[petedio-iac#955](https://github.com/PeteDio-Labs/petedio-iac/pull/955)). It refuses a `--secret` outside
`kv/services` and `kv/db`, which the protected apply guard cannot call safe.

The repository's own `deploy.yml` comes from `petedio-bun-template`. The `new-repo.yml` workflow in
`petedio-workspace` creates the repository from that template inside `PeteDio-Labs`.

## What it refuses

- A VMID that a tracked file, the vault host notes or (with `--check-prs`) an open PR already names.
- A file it would overwrite, or an edit anchor that moved. It writes nothing then.

The script reserves nothing. Run it from fresh `main` with `--check-prs`, and read the plan before you
merge. It does not seed credentials or edit the vault. It writes a deploy script only with `--secret`. For the rest, use the `vault-seed`
skill and the vault's host note for those. `scripts/test-new-service.py` drives it against a copy of
the real files in CI (`keys-check`).

## Spin a service down

To remove a scaffolded service, run `scripts/new-service.py <name> --teardown`. It deletes the
module, inventory, role, playbook and deploy script, and removes the pool, features and route entries. It keeps the
runbook as history. The merge then plans a destroy of the container. The destroy gate holds that
plan for a tap, and the Proxmox backup is the only copy of the data. In the vault, mark the host note
`status: destroyed` with a dated banner.

A `--cd` service also leaves its Vault objects behind. Removing the declarations deletes nothing, because the
protected apply guard refuses a delete. Until an operator runs `scripts/apply-vault-config.sh --allow-destroy` (a Mac step for
Pedro, with a typed confirmation), the app repository can still mint `deploy-<name>` tokens and read its secrets. Prove each is gone:
`vault read auth/jwt-github/role/deploy-<name>`, `vault read ssh-client-signer/roles/deploy-<name>` and
`vault policy read deploy-<name>` must each find nothing. The teardown output prints the same steps.

## Spin-up and spin-down without a Mac step

Spin-up and spin-down need no Mac step only when CI can create and remove containers and set their
features. Today `roles/lxc-features` converges features as `root@pam`, and the first start needs an
operator restart. The IDE build (PET-1056) owns that privilege change. When it lands, update the
`First deploy` steps that `scripts/new-service.py` writes into each runbook.
