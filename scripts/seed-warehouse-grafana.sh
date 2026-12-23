#!/usr/bin/env bash
# seed-warehouse-grafana.sh: give Grafana on metrics-240 its read-only login on the warehouse (CHG-0013,
# PET-1206). Pedro runs it on the Mac.
#
# WHAT IT WRITES
#   kv/services/warehouse-grafana   password   generated here, never shown
#   warehouse-254   /etc/clickhouse-server/users.d/grafana.xml   the user `grafana`: SELECT on analytics.* only,
#                   from 192.168.50.240 only, with the password as a SHA-256
#   metrics-240     /etc/grafana/clickhouse.env                  the password, root and grafana only
#
# THE ORDER
#   1. playbook_apply of services/configure-warehouse.yml: opens the LAN address behind its two locks.
#   2. deploy-metrics: installs the plugin, the datasource and the dashboards.
#   3. this script. It ends with Grafana's own health check of the datasource.
# It refuses to run out of order. A rerun reuses the stored password, so it repairs a rebuilt host.
# --rotate makes a new password.
#
#   Vault token: $VAULT_TOKEN (scripts/mint-root-change-token.sh). The path is new, so the write needs root.
#   SSH: $PVE_SSH_KEY (default ~/.ssh/id_ed25519_proxmox_pedro), then `pct exec` on pve03 and pve02.
#
# Usage: ./scripts/seed-warehouse-grafana.sh [--rotate]
set -euo pipefail
umask 077

ROTATE=0
for arg in "$@"; do
  case "$arg" in
    --rotate) ROTATE=1 ;;
    -h|--help) sed -n '2,23p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$arg" >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
KV="kv/services/warehouse-grafana"
PVE_SSH_KEY="${PVE_SSH_KEY:-$HOME/.ssh/id_ed25519_proxmox_pedro}"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }
node(){ local ip="$1"; shift; ssh -o ConnectTimeout=8 -o IdentitiesOnly=yes -i "$PVE_SSH_KEY" "root@$ip" "$@"; }
on254(){ node 192.168.50.10 "$@"; }
on240(){ node 192.168.50.11 "$@"; }

for t in vault python3 ssh; do command -v "$t" >/dev/null || die "$t not in PATH."; done
[ -f "$PVE_SSH_KEY" ] || die "No SSH key at $PVE_SSH_KEY. Set PVE_SSH_KEY to the key the nodes accept."

step "Vault"
[ -n "${VAULT_TOKEN:-}" ] || die "no VAULT_TOKEN. Mint one with scripts/mint-root-change-token.sh, then run this again."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "the Vault token is invalid, or Vault is sealed. Run scripts/pet-secrets doctor."

step "The hosts"
on254 "pct exec 254 -- nft list table inet warehouse_clickhouse" </dev/null >/dev/null \
  || die "warehouse-254 has no ClickHouse firewall. Apply services/configure-warehouse.yml first."
on240 "pct exec 240 -- test -f /etc/grafana/provisioning/datasources/warehouse.yml" </dev/null \
  || die "metrics-240 has no warehouse datasource. Run deploy-metrics first."
echo "  warehouse firewall and Grafana datasource: present"

step "The password"
ERR="$(mktemp)"; trap 'rm -f "$ERR"' EXIT
PW=""
# "No value found" is the only failure that means absent. Any other failed read stops here, so it never rotates.
if STORED="$(vault kv get -field=password "$KV" 2>"$ERR")"; then
  [ "$ROTATE" = 1 ] || PW="$STORED"
elif ! grep -q 'No value found' "$ERR"; then
  die "cannot read $KV: $(head -c 200 "$ERR")"
fi
if [ -z "$PW" ]; then
  PW="$(python3 -c 'import secrets, string; print("".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(40)))')"
  # The JSON goes to put on stdin, so the value never reaches argv.
  PW="$PW" python3 -c 'import json, os; print(json.dumps({"password": os.environ["PW"]}))' \
    | vault kv put "$KV" - >/dev/null || die "vault kv put failed for $KV."
  [ "$(vault kv get -field=password "$KV")" = "$PW" ] || die "the read-back of $KV does not match the write."
  echo "  generated, written and read back (${#PW} characters)"
else
  echo "  reusing the stored one (${#PW} characters)"
fi
unset STORED

step "The ClickHouse user"
HASH="$(PW="$PW" python3 -c 'import hashlib, os; print(hashlib.sha256(os.environ["PW"].encode()).hexdigest())')"
# readonly=2 lets the plugin set query settings and still refuses every write.
cat <<XML | on254 "pct exec 254 -- bash -c 'umask 077; f=/etc/clickhouse-server/users.d/grafana.xml; cat >\$f && chown root:clickhouse \$f && chmod 0640 \$f'" || die "could not write the user on 254."
<!-- Written by scripts/seed-warehouse-grafana.sh. -->
<clickhouse>
  <profiles>
    <grafana_ro>
      <readonly>2</readonly>
      <max_execution_time>60</max_execution_time>
      <max_memory_usage>1000000000</max_memory_usage>
      <constraints>
        <max_execution_time><max>60</max><min>1</min></max_execution_time>
        <max_memory_usage><max>1000000000</max><min>1</min></max_memory_usage>
      </constraints>
    </grafana_ro>
  </profiles>
  <users>
    <grafana>
      <password_sha256_hex>$HASH</password_sha256_hex>
      <networks><ip>192.168.50.240</ip></networks>
      <profile>grafana_ro</profile>
      <quota>default</quota>
      <grants><query>GRANT SELECT ON analytics.*</query></grants>
    </grafana>
  </users>
</clickhouse>
XML
unset HASH
# ClickHouse rereads users.d by itself.
SEEN=""
for _ in 1 2 3 4 5 6; do
  SEEN="$(on254 "pct exec 254 -- clickhouse-client -q \"SELECT count() FROM system.users WHERE name = 'grafana'\"" </dev/null)" || SEEN=""
  [ "$SEEN" = 1 ] && break
  sleep 3
done
[ "$SEEN" = 1 ] || die "ClickHouse does not list the user grafana. Read its log on 254."
echo "  grafana: present"

step "Grafana"
printf 'CLICKHOUSE_GRAFANA_PASSWORD=%s\n' "$PW" \
  | on240 "pct exec 240 -- bash -c 'umask 077; f=/etc/grafana/clickhouse.env; cat >\$f && chown root:grafana \$f && chmod 0640 \$f && systemctl restart grafana-server'" \
  || die "could not write the password on 240."
unset PW
# The admin password stays on 240: curl reads it from stdin there, never from argv.
HEALTH="$(on240 "pct exec 240 -- bash -c 'for i in 1 2 3 4 5 6 7 8 9 10 11 12; do curl -sf -m 5 http://127.0.0.1:3000/api/health >/dev/null && break; sleep 3; done; printf \"user = \\\"admin:%s\\\"\\n\" \"\$(cat /etc/grafana/admin-password)\" | curl -sS -m 30 -K - http://127.0.0.1:3000/api/datasources/uid/medulla-clickhouse/health'" </dev/null)" \
  || die "Grafana did not answer the datasource health check."
printf '  %s\n' "${HEALTH:0:300}"
case "$HEALTH" in
  *'"status":"OK"'*) ;;
  *) die "the datasource is not healthy. The answer is above." ;;
esac
# The health check only connects. A query on a mart proves the grant and that dbt built it.
QUERY='{"queries":[{"refId":"A","datasource":{"uid":"medulla-clickhouse"},"editorType":"sql","queryType":"table","format":1,"rawSql":"SELECT count() AS n FROM analytics.errors_per_host_week"}],"from":"now-1h","to":"now"}'
ANSWER="$(printf '%s' "$QUERY" | on240 "pct exec 240 -- bash -c 'f=\$(mktemp); trap \"rm -f \$f\" EXIT; cat >\$f; printf \"user = \\\"admin:%s\\\"\\n\" \"\$(cat /etc/grafana/admin-password)\" | curl -sS -m 60 -K - -H \"Content-Type: application/json\" --data-binary @\$f http://127.0.0.1:3000/api/ds/query'")" \
  || die "Grafana did not answer the mart query."
case "$ANSWER" in
  *'"error"'*) die "the mart query failed: ${ANSWER:0:300}" ;;
  *'"frames"'*) echo "  a mart query returned data frames" ;;
  *) die "the mart query gave an unexpected answer: ${ANSWER:0:300}" ;;
esac

step "Done"
echo "  The Warehouse folder in Grafana on 192.168.50.240:3000 holds the two dashboards."
