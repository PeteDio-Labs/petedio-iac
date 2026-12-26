# Coding-interview IDE (PET-1056)

A browser IDE on `code-ide-251` (LXC 251, `192.168.50.251`) for practicing coding-interview problems from a phone. It serves `PeteDio-Labs/coding-interview` through code-server at `https://code.pdlab.dev`. A local Qwen model tutors. No Claude quota is used.

## How the pieces connect

| Piece | What it does | Where it is declared |
|---|---|---|
| LXC 251 | Debian 13, 2 cores, 3 GiB, pve03 | `environments/homelab/code-ide.tf`, `pool.tf`, `roles/lxc-features` |
| code-server | The IDE, port 8443, no password. Its config is root-owned at `/etc/coding-ide/code-server.yaml` | `roles/code-ide` |
| Route | `code.pdlab.dev` through the tunnel, Access with the Authentik login | `cloudflare-routes.tf` |
| Phone profile | User settings for a phone: Default Dark Modern theme, 18 px type, word wrap, no minimap, breadcrumbs or status bar, one tab, the activity bar at the bottom within thumb reach, layout buttons at the top right of the title bar (Explorer, panel, right side bar), autosave. VS Code has no setting for a slide-over side bar or its width, so a tap on the Explorer button shows or hides it and the editor resizes. They are user settings, so the repo's `.vscode` settings win. A deploy replaces edits made in the browser | `roles/code-ide/templates/code-server-settings.json.j2` |
| Home screen | code-server serves its own web manifest with `display: fullscreen`, so Add to Home Screen opens it full screen as "Practice". Cloudflare Access can block the manifest fetch before login, in which case the icon falls back to a browser shortcut | `app-name` in `config.yaml.j2` |
| Origin firewall | nftables on 251 admits only LXC 112 on 8443 | `roles/code-ide/templates/nftables.conf.j2` |
| Tutor | The Continue extension chats with `qwen3:8b` on Ollama 246 | `roles/code-ide/templates/continue-config.yaml.j2` |
| Rules for the tutor | The repo's `.continue/rules/tutor.md` | the `coding-interview` repo |
| Commits | `coding-ide-sync.timer` commits and pushes every 10 minutes | `roles/code-ide` |
| Git access | A deploy key with write access to `coding-interview` only, in `/etc/coding-ide-key/deploy-key` (root, 0600) | Vault `kv/coding-interview/deploy-key` |

The tutor is a chat model with no autocomplete. Continue's Agent mode can still offer it editor tools, so the box limits the damage: the deploy key sits in a root-only file. Root alone talks to GitHub, through a root-owned bare mirror at `/var/lib/coding-ide/mirror.git`. The IDE user clones from the mirror, and the timer moves its commits to the mirror as a bundle, so a hook or config the IDE user writes never runs as root. The tutor can edit practice files and cannot push. The timer makes every commit and push.

## The tutor does not use llm-gateway yet

`llm-gateway` on 237 port 3100 admits only the addresses in its allowlist, and 251 is not one. The tutor calls Ollama on 246 directly. To route it through the gateway, add 251 to the allowlist and give it a bearer token for this caller, then change `code_ide_ollama_url` and the model block in `continue-config.yaml.j2`. Until then the tutor does not queue with Pulse and Kuma triage.

## First deploy: operator steps

1. Merge the PR. The extensions are pinned in `defaults/main.yml`. To upgrade them, rerun `./scripts/pin-code-ide-extensions.sh` from a machine that reaches Open VSX and review the diff.
2. Wait for the apply on merge. The apply on merge creates LXC 251 and the route.
3. From the Mac or 247, run `ansible-playbook -i inventory/ playbooks/proxmox/configure-lxc-features.yml`. It sets `nesting=1` on 251. `lab-action` does not list this playbook.
4. Restart 251: `pct reboot 251` on pve03. Check the running flag: `grep allow_nesting /var/lib/lxc/251/config`.
5. From a machine with Vault access, run `./scripts/deploy-code-ide-251.sh`. It reads the deploy key with your token. Run it a second time and read `changed=0`.
6. On a phone, open `https://code.pdlab.dev`. Authentik asks for the login, then the practice repo opens.

## Prove it

- Code Runner passes the 003 brute-force tests.
- The Continue panel answers from Qwen and refuses to write a solution.
- A change on the phone shows as a commit on GitHub within 10 minutes. `git pull` on the Mac gets it.
- The deploy key cannot push elsewhere: from 251, as root, `GIT_SSH_COMMAND='ssh -i /etc/coding-ide-key/deploy-key -o IdentitiesOnly=yes' git ls-remote git@github.com:PeteDio-Labs/petedio-vault.git` is refused. As `coder`, `test -r /etc/coding-ide-key/deploy-key` fails.

## Operate

- Force a sync: `systemctl start coding-ide-sync.service`. A failed unit means a conflict or a refused push. Read `journalctl -u coding-ide-sync`.
- Upgrade code-server: change `code_ide_code_server_version` and `code_ide_code_server_sha256` together in `roles/code-ide/defaults/main.yml` (download the `.deb` and run `sha256sum` on it), then run the deploy script.
- Rotate the deploy key: seed a new key in Vault and on the repo, then run the deploy script.
- The health check at the end of the play requires code-server up, the tutor model present on Ollama, the deploy key reading the repo and no conflicted files.
