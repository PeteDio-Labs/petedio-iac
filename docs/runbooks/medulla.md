# medulla (PET-1203)

Medulla copies lab logs from Loki into Kafka and creates the ClickHouse tables. It runs on the warehouse
host, `warehouse-254` (LXC 254, `192.168.50.254`, pve03), next to Kafka and ClickHouse. The code is in
`PeteDio-Labs/medulla`. The change is `CHG-0013`.

## How the pieces connect

| Piece | What it does | Where it is declared |
|---|---|---|
| LXC 254, Kafka, ClickHouse | The warehouse. Kafka and ClickHouse listen on `127.0.0.1` and on `.254`. | `roles/warehouse`, `services/configure-warehouse.yml` |
| Tap | Reads Loki on `192.168.50.240:3100`, writes the `lab.logs` topic. Copies 5 minute Prometheus rollups to `lab.metrics`. Runs `medulla migrate` first. | `roles/medulla`, `services/configure-medulla.yml` |
| Tables | ClickHouse reads the topic through a Kafka engine table. The SQL ships inside the binary. | `sql/` in the medulla repo |
| Health check | Requires `ok`, `loki`, `kafka`, `passing`, `flowing` and `metrics` to be true on `127.0.0.1:8531/health`. | last tasks of `roles/medulla/tasks/main.yml` |

## First deploy: operator steps

The container exists, so no Terraform runs. Pedro does the two taps.

1. Dispatch `lab-action` with `playbook_check`, then `playbook_apply`, on `access/ssh-ca-medulla-254.yml`.
   Pedro taps `lab-write`. The guest then trusts the Vault SSH CA for the `deploy-medulla` principal.
2. Run the protected apply of `vault-config`. It adds the `deploy-medulla` policy, JWT role and SSH role.
3. Commit this `deploy.json` to `PeteDio-Labs/medulla`. Its `deploy.yml` then mints the role, signs a
   certificate and runs `services/configure-medulla.yml`. The service has no secret, so no seed runs.

```json
{
  "service": "medulla",
  "playbook": "services/configure-medulla.yml",
  "binary": "dist/medulla",
  "secrets": []
}
```

## Prove it

- Ask ClickHouse for `SELECT count() FROM raw.lab_logs`. The count rises between two reads a minute apart.
- `SELECT count() FROM raw.dead_letter` stays near zero.
- The play ends on the health check. A flag that is false or missing fails the play.

## Operate

- To restart, run `systemctl restart medulla` on the host. The unit runs `medulla migrate` first.
- To upgrade or roll back, merge or revert in the medulla repo. The deploy replaces the binary.
- To read a long history once, run `/opt/medulla/medulla backfill <hours>` as the `medulla` user with the unit's environment.
