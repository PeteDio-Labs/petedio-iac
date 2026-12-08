# Media log shipping and names

Media logs reach Loki with `stack="media"` and one `app` label per service. `{stack="media"}` reads the whole group, and `{stack="media", app="sonarr"}` reads one app.

## Names

The lab runs two Plex servers. Name each by its role, in labels, monitors, dashboards and docs:

| Role name | Guest | What it is | Where the name appears |
|---|---|---|---|
| `plex-home` | VM 236, pve02 | The home server. Quick Sync GPU. One NIC on the .86 mesh. | Loki `app="plex-home"`, Kuma `plex-home` |
| `plex-remote` | CT 244, pve03 | The server for remote viewers. Isolated bridge `vmbr244`. | Loki `app="plex-remote"`, Kuma `plex-remote` |

`plex-gpu` is the old name for 236. It stays in the Ansible inventory, the Terraform module and the Vault host note until the guest itself is renamed. That rename is a separate change: it touches the guest hostname, the SSH key pins and tracerr's host table. Say that 236 has the GPU in prose, and do not use `plex-gpu` as a new name.

## Labels

| Label | Values |
|---|---|
| `stack` | `media` |
| `app` | `sonarr`, `radarr`, `prowlarr`, `bazarr`, `seerr`, `qbittorrent`, `plex-home`, `plex-remote`, `tracerr` |
| `level` | `debug` (dropped), `info`, `warning`, `error` |
| `event` | `audit` on tracerr `WRITE` lines |

## Query

The lab MCP tool `query_logs` takes `stack`, `app` and `event`. In Grafana, use `{stack="media"}`.
