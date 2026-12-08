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

## Logs from plex-remote

`plex-remote` (CT 244) has no route to the lab, on purpose: its firewall drops every new connection from the guest to a private address. Its logs leave by a relay:

1. Alloy on the guest pushes to `10.244.0.1:3500`, which is pve03's own address on the isolated bridge `vmbr244`.
2. One nftables accept in `petedio-media-iac` (`roles/plex-remote-net`, the `input` chain) admits exactly that source, address and port. The `forward` chain does not change, so the guest still cannot reach the lab.
3. Alloy on pve03 listens only on that address. It redacts keys and tokens, keeps only a short list of labels, forces `host="plex-remote"` and `stack="media"`, and forwards to Loki.

Apply order: the firewall rule (`configure-plex-remote-net.yml`), then log shipping with `--limit pve03`, then `--limit plex-remote`.

A compromised guest can send lines to the relay and nothing else. Loki accepts pushes without authentication, so a flood of lines is the remaining risk. Watch the `plex-remote` line count.
