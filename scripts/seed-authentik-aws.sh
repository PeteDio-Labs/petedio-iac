#!/usr/bin/env bash
# seed-authentik-aws.sh — give the AWS Authentik host its secrets and a copy of the lab's data
# (PET-932). Pedro runs it from the Mac, which reaches pve03, Vault and the AWS account.
#
# WHY A SCRIPT. These values are credentials (PET-511), and Terraform would keep them in state:
#   /petedio-authentik/env              LXC 119's /opt/authentik/.env, whole (secret key, PG_PASS, email)
#   /petedio-authentik/tunnel_token     the authentik-aws tunnel token, read from the Cloudflare API
#   /petedio-authentik/tailscale_authkey   only with --tailscale; you paste a key, hidden
# With --copy-data it also copies the database and media folder to s3://<bucket>/migrate/, then
# writes migrate/READY last. The host restores within two minutes and starts the stack. The copy
# runs while the lab copy keeps serving, so nothing goes down. Anything written on the lab after
# the copy (a session, an event, a setting) stays on the lab, so run --copy-data again just before
# the switch. The host refuses a copy once environments/authentik sets accept_restore = false.
#
# --final is the cutover copy. It stops the server and worker on LXC 119 first, so nothing writes
# while the copy travels, and sign-in pauses until auth.pdlab.dev moves. It reads row counts on
# 119, waits for the host to restore this exact copy, and compares the host's counts with them.
# When the copy fails, or any count differs, it starts 119 again and exits non-zero, so a failed
# cutover ends with the lab serving. When it passes, 119 stays stopped and the script prints the
# two merges that finish the move. --start-lab starts 119's server and worker and does nothing
# else: it is the lab half of the rollback (docs/runbooks/authentik-aws.md). It also disarms the
# standby, so a 119 that has served is never restored over. --start-lab --drill keeps it armed,
# and marks the copy as written to, so the next standby run restores the backup again.
# --start-lab refuses a stopped 119 that is not armed, because nothing kept that database
# current; --force starts it anyway. Every start that disarms also writes `served-at`, the
# record that 119 ran as a live copy. --rearm makes a stopped, disarmed 119 the standby of the
# AWS copy again. It runs only while accept_restore is false, and it refuses a 119 that carries
# `served-at` unless you pass --discard-lab-writes, because the restore that follows replaces
# everything 119 wrote while it served.
#
# Values travel from ssh, Vault and the Cloudflare API into a 0700 temporary directory, then into
# SSM or S3. None reaches argv or the screen. Every failure stops the script with a reason.
#
#   AWS:   a profile for account 847547470418 that can write SSM parameters and the bucket.
#   Vault: $VAULT_TOKEN, else the macOS Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM. Reads kv/iac/cloudflare.
#   pve03: ssh as root (default root@192.168.50.10), which runs `pct exec 119`. The key is
#          $PVE_SSH_KEY (default ~/.ssh/id_ed25519_proxmox_pedro).
#
# Usage:
#   ./scripts/seed-authentik-aws.sh --profile <profile>                   # secrets only
#   ./scripts/seed-authentik-aws.sh --profile <profile> --copy-data       # secrets, then the data
#   ./scripts/seed-authentik-aws.sh --profile <profile> --tailscale       # also join the tailnet
#   ./scripts/seed-authentik-aws.sh --profile <profile> --final           # the cutover copy
#   ./scripts/seed-authentik-aws.sh --start-lab                           # rollback: start 119 again
#   ./scripts/seed-authentik-aws.sh --start-lab --drill                   # the rollback drill
#   ./scripts/seed-authentik-aws.sh --profile <profile> --rearm [--discard-lab-writes]
set -euo pipefail
umask 077

PROFILE=""; COPY=0; TS=0; FINAL=0; START_LAB=0; DRILL=0; FORCE=0; REARM=0; DISCARD=0; PVE="${PVE_HOST:-root@192.168.50.10}"; VMID=119
while [ $# -gt 0 ]; do
  case "$1" in
    --profile) PROFILE="${2:?--profile needs a name}"; shift 2 ;;
    --copy-data) COPY=1; shift ;;
    --tailscale) TS=1; shift ;;
    --final) FINAL=1; COPY=1; shift ;;
    --start-lab) START_LAB=1; shift ;;
    --drill) DRILL=1; shift ;;
    --force) FORCE=1; shift ;;
    --rearm) REARM=1; shift ;;
    --discard-lab-writes) DISCARD=1; shift ;;
    --pve-host) PVE="${2:?--pve-host needs user@host}"; shift 2 ;;
    -h|--help) sed -n '2,42p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done
[ "$START_LAB" -eq 1 ] || [ -n "$PROFILE" ] || { echo "ABORT: pass --profile <aws profile>." >&2; exit 2; }
# One mode per run. A flag that belongs to another mode stops the run, so a mistyped command
# never falls through to the secrets path.
bad_combo(){ echo "ABORT: $1" >&2; exit 2; }
[ "$START_LAB" -eq 0 ] || [ $((COPY + TS + REARM + DISCARD)) -eq 0 ] || bad_combo "--start-lab goes only with --drill or --force."
[ "$START_LAB" -eq 1 ] || [ $((DRILL + FORCE)) -eq 0 ] || bad_combo "--drill and --force go only with --start-lab."
[ $((DRILL + FORCE)) -lt 2 ] || bad_combo "--drill and --force do not go together."
[ "$REARM" -eq 0 ] || [ $((COPY + TS)) -eq 0 ] || bad_combo "--rearm goes only with --profile and --discard-lab-writes."
[ "$REARM" -eq 1 ] || [ "$DISCARD" -eq 0 ] || bad_combo "--discard-lab-writes goes only with --rearm."

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
ACCT="847547470418"; REGION="us-east-2"
BUCKET="petedio-authentik-$ACCT"; PFX="/petedio-authentik"
TUNNEL_NAME="authentik-aws"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }

# LXC 119's server and worker. `docker compose ps` names what runs, so each check prints what it read.
# root@pve03 accepts the Proxmox key, which is not an ssh default identity. When the key file is
# absent, ssh falls back to its own identities and agent.
PVE_SSH_KEY="${PVE_SSH_KEY:-$HOME/.ssh/id_ed25519_proxmox_pedro}"
pve_ssh(){ if [ -f "$PVE_SSH_KEY" ]; then ssh -o BatchMode=yes -o IdentitiesOnly=yes -i "$PVE_SSH_KEY" "$@"; else ssh -o BatchMode=yes "$@"; fi; }
lab(){ pve_ssh "$PVE" "pct exec $VMID -- $1"; }
# Prints which of server and worker run. A failed read returns 1, so it never reads as "none".
lab_running(){ local o; o="$(lab "sh -c 'cd /opt/authentik && docker compose ps --status running --services'")" || return 1; printf '%s\n' "$o" | grep -E '^(server|worker)$' | tr '\n' ' ' || true; }
# Every command that stops or starts 119 runs under the standby's lock inside the guest, so it
# never overlaps a standby restore (roles/authentik-standby). flock waits up to 15 minutes.
locked(){ lab "flock -w 900 /run/authentik-standby.lock sh -c '$1'"; }
# Start 119, unless the standby says a restore is half done. The check, the start and the
# disarm hold the lock together. Removing `armed` matters: a 119 that has served is no longer
# a restore target, even when it is stopped later. --drill keeps `armed`, for the rollback drill.
# The start is `up -d`, not `start`: it recreates a stopped container whose image tag changed in
# the compose file, so the server that opens the database is the version the standby checked.
START_CMD="if [ -x /usr/local/sbin/authentik-standby.sh ]; then /usr/local/sbin/authentik-standby.sh status; fi && cd /opt/authentik && docker compose up -d --no-deps server worker"
DISARM_CMD=" && rm -f /var/lib/authentik-standby/armed && if [ -d /var/lib/authentik-standby ]; then date -u +%s > /var/lib/authentik-standby/served-at; fi"
# Ask the standby for one run, so its state file and metrics follow a change made here at once
# and not at the next timer run. Best effort: a guest with no standby installed has no such unit.
refresh(){ lab "systemctl start --no-block authentik-standby.service" >/dev/null 2>&1 || true; }
lab_start(){
  locked "$START_CMD$DISARM_CMD" >/dev/null || { echo "  LXC $VMID was NOT started: the standby reports a half-done restore, or the start failed. Read: pct exec $VMID -- /usr/local/sbin/authentik-standby.sh status" >&2; return 1; }
  local up; up="$(lab_running)" || { echo "  could not read LXC $VMID's stack after the start" >&2; return 1; }
  refresh
  case "$up" in *server*worker*|*worker*server*) echo "  LXC $VMID: server and worker are running (read: $up)";; *) echo "  LXC $VMID: expected server and worker running, read '${up:-nothing}'" >&2; return 1;; esac
}
if [ "$START_LAB" -eq 1 ]; then
  command -v ssh >/dev/null || die "ssh not in PATH."
  # A drill writes to the copy, so it no longer equals the backup. Removing `restored` makes
  # the next standby run restore the backup again once the drill stops 119.
  [ "$DRILL" -eq 0 ] || DISARM_CMD=" && rm -f /var/lib/authentik-standby/restored"
  step "What LXC $VMID holds"
  UP="$(lab_running)" || die "could not read LXC $VMID's stack."
  ST="$(lab "sh -c 'if [ -x /usr/local/sbin/authentik-standby.sh ]; then /usr/local/sbin/authentik-standby.sh status || true; else echo standby=not-installed; fi'")" || die "could not read the standby's status on LXC $VMID."
  printf '%s\n' "$ST" | sed 's/^/  /'
  if [ -z "$UP" ] && printf '%s\n' "$ST" | grep -q '^armed=no$' && [ "$FORCE" -eq 0 ]; then
    die "LXC $VMID is stopped and is not an armed standby, so no restore kept its database current. It may be far behind the serving copy. When the lab is the copy that serves and you stopped it yourself, pass --force. When AWS serves, read \"The markers on 119\" in docs/runbooks/authentik-aws.md."
  fi
  step "Start Authentik on LXC $VMID"
  lab_start || die "LXC $VMID is not serving. Fix what the line above names, then run this again."
  echo "Done. The lab copy serves on http://192.168.50.119:9000. auth.pdlab.dev reaches it only while authentik_side is lab."
  exit 0
fi

for t in aws vault jq curl ssh shasum; do command -v "$t" >/dev/null || die "$t not in PATH."; done
aws_(){ aws --profile "$PROFILE" --region "$REGION" --no-cli-pager "$@"; }
sha(){ shasum -a 256 "$1" | cut -d' ' -f1; }
TMP="$(mktemp -d)"
# A final copy stops 119. Any exit before the copy is proven starts it again, so a failed
# cutover ends with the lab serving, not with sign-in down.
LAB_STOPPED=0; PROVEN=0
finish(){
  rc=$?
  rm -rf "$TMP"
  if [ "$LAB_STOPPED" -eq 1 ] && [ "$PROVEN" -eq 0 ]; then
    printf '\n\033[1;33m== The final copy did not finish. Starting LXC %s again ==\033[0m\n' "$VMID"
    lab_start || printf '\033[1;31mLXC %s did NOT start, and it holds the newest copy. Run: %s --start-lab --force\033[0m\n' "$VMID" "$0" >&2
  fi
  exit "$rc"
}
trap finish EXIT
# Must equal COUNT_SQL in environments/authentik/files/authentik-sync.sh.
COUNT_SQL="select 'users=' || (select count(*) from authentik_core_user) || ' groups=' || (select count(*) from authentik_core_group) || ' apps=' || (select count(*) from authentik_core_application) || ' providers=' || (select count(*) from authentik_core_provider) || ' events=' || (select count(*) from authentik_events_event);"

put_param(){ # $1 name under $PFX, $2 file holding the value
  jq -n --arg n "$PFX/$1" --rawfile v "$2" '{Name: $n, Value: ($v | rtrimstr("\n")), Type: "SecureString", Overwrite: true, Tier: "Standard"}' > "$TMP/param.json"
  aws_ ssm put-parameter --cli-input-json "file://$TMP/param.json" >/dev/null || die "could not write $PFX/$1."
  rm -f "$TMP/param.json"
  # Read back by digest only, so the value never reaches the screen.
  aws_ ssm get-parameter --with-decryption --name "$PFX/$1" --query Parameter.Value --output text > "$TMP/back"
  [ "$(printf '%s' "$(cat "$2")" | shasum -a 256 | cut -d' ' -f1)" = "$(printf '%s' "$(cat "$TMP/back")" | shasum -a 256 | cut -d' ' -f1)" ] \
    || die "the read-back of $PFX/$1 does not match what was written."
  rm -f "$TMP/back"
  echo "  $PFX/$1 written and read back ($(wc -c < "$2" | tr -d ' ') bytes, value not shown)"
}

step "AWS"
GOT="$(aws_ sts get-caller-identity --query Account --output text 2>/dev/null || true)"
[ "$GOT" = "$ACCT" ] || die "profile '$PROFILE' is account '${GOT:-unreadable}', not $ACCT."
aws_ s3api head-bucket --bucket "$BUCKET" 2>/dev/null || die "s3://$BUCKET does not exist. Run aws-apply.yml for root authentik first."
aws_ s3 cp "s3://$BUCKET/config/settings.env" "$TMP/settings.env" --only-show-errors || die "s3://$BUCKET/config/settings.env is missing. Run aws-apply.yml for root authentik first."
ACCEPT="$(sed -n 's/^ACCEPT_RESTORE=//p' "$TMP/settings.env")"
echo "  account $ACCT, bucket $BUCKET, accept_restore=$ACCEPT"
[ "$COPY" -eq 0 ] || [ "$ACCEPT" = "true" ] || die "accept_restore is $ACCEPT: the AWS copy is live, and a copy from the lab would be refused. Nothing was copied."

if [ "$REARM" -eq 1 ]; then
  step "Re-arm LXC $VMID as the standby of the AWS copy"
  # accept_restore = false is the repo's statement that the AWS copy is the one that serves.
  [ "$ACCEPT" = "false" ] || die "accept_restore is '$ACCEPT', so the AWS copy is not declared the serving copy, and 119 must not restore from it. Nothing was armed."
  UP="$(lab_running)" || die "could not read LXC $VMID's stack."
  [ -z "$UP" ] || die "LXC $VMID runs: $UP. A 119 that serves is never a restore target. Nothing was armed."
  ST="$(lab "/usr/local/sbin/authentik-standby.sh status")" || die "the standby on LXC $VMID is missing, or holds a half-done restore. Read: pct exec $VMID -- /usr/local/sbin/authentik-standby.sh status"
  if ! printf '%s\n' "$ST" | grep -q '^armed=no$'; then
    echo "  LXC $VMID is already armed ($(printf '%s\n' "$ST" | grep '^armed=')). Nothing was changed."
    exit 0
  fi
  # `served-at` means a start made 119 a live copy after it was last armed. accept_restore stays
  # false after a return or a rollback to the lab, so it cannot tell those from a drill started
  # without --drill. Only the operator knows whether auth.pdlab.dev pointed at the lab since.
  SERVED="$(printf '%s\n' "$ST" | sed -n 's/^served_at=//p' | head -n 1)"
  if [ -n "$SERVED" ] && [ "$DISCARD" -eq 0 ]; then
    die "LXC $VMID served as a live copy (served_at=$SERVED) after it was last armed. Re-arming replaces its database with the AWS backup, so every sign-in change made on the lab since then is lost. When auth.pdlab.dev pointed at the lab at any time since, do NOT re-arm: the lab holds the newer data. When it never did (a drill started without --drill, or a return abandoned before the name moved), run this again with --discard-lab-writes. Nothing was armed."
  fi
  # Arm with the copy the AWS host serves, which its own status names. backups/LATEST can still
  # name an earlier copy, between a cutover and the first backup after it. Armed with this stamp,
  # the standby waits for a backup of this copy and restores no earlier one.
  aws_ s3 cp "s3://$BUCKET/backups/status.json" "$TMP/status.json" --only-show-errors || die "could not read backups/status.json."
  CSTAMP="$(jq -r '.restored_stamp // empty' "$TMP/status.json")"
  printf '%s' "$CSTAMP" | grep -Eq '^[0-9]{8}T[0-9]{6}Z$' || die "backups/status.json names no restored_stamp, so the copy the AWS host serves is unknown. Nothing was armed."
  [ "$(jq -r '.accept_restore // empty' "$TMP/status.json")" = "false" ] || die "the AWS host itself reports accept_restore '$(jq -r '.accept_restore // empty' "$TMP/status.json")', so it has not taken the accept_restore = false change. Nothing was armed."
  # The stopped check runs again inside the lock, so a start between the read above and this line is seen.
  # The read is its own command: a failed `docker compose ps` stops the line and arms nothing.
  locked "cd /opt/authentik && r=\$(docker compose ps --status running --services) && ! echo \"\$r\" | grep -Eq \"^(server|worker)\\$\" && install -d -m 0700 /var/lib/authentik-standby && echo \"$CSTAMP \$(date -u +%s)\" > /var/lib/authentik-standby/armed && rm -f /var/lib/authentik-standby/restored /var/lib/authentik-standby/served-at /var/lib/authentik-standby/last.dump /var/lib/authentik-standby/last-media.tar.gz /var/lib/authentik-standby/last.line" || die "could not arm the standby on LXC $VMID: its server or worker runs, or the write failed. Nothing was armed."
  refresh
  echo "  LXC $VMID is armed as the standby of copy $CSTAMP, the copy the AWS host serves."
  echo "  The standby run that follows replaces 119's database with that backup. It first keeps the"
  echo "  database 119 holds as /var/lib/authentik-standby/pre-standby-*.dump."
  exit 0
fi

step "Vault"
if [ -z "${VAULT_TOKEN:-}" ] && command -v security >/dev/null; then
  if [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
    VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
  else
    echo "PET-1060: scripts no longer read the saved root token from the Keychain by default. Set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh, or set VAULT_ALLOW_KEYCHAIN_ROOT=1 for this run." >&2
  fi
fi
[ -n "${VAULT_TOKEN:-}" ] || die "no VAULT_TOKEN and no Keychain item '$VAULT_TOKEN_KEYCHAIN_ITEM'."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "the Vault token is invalid, or Vault is sealed. Run scripts/pet-secrets doctor."
CF_ACCT="$(vault kv get -field=account_id kv/iac/cloudflare)" || die "could not read account_id from kv/iac/cloudflare."
CF_TOK="$(vault kv get -field=api_token kv/iac/cloudflare)" || die "could not read api_token from kv/iac/cloudflare."
[ -n "$CF_TOK" ] || die "kv/iac/cloudflare holds an empty api_token."
printf 'Authorization: Bearer %s\n' "$CF_TOK" > "$TMP/cf-header"
unset CF_TOK
echo "  read the Cloudflare token (not shown)"

step "Tunnel token for $TUNNEL_NAME"
cf(){ curl -fsS -H "@$TMP/cf-header" "https://api.cloudflare.com/client/v4/accounts/$CF_ACCT/$1"; }
cf "cfd_tunnel?name=$TUNNEL_NAME&is_deleted=false" > "$TMP/tunnels.json" || die "the Cloudflare tunnel list failed."
N="$(jq '.result | length' "$TMP/tunnels.json")"
[ "$N" = 1 ] || die "Cloudflare lists $N live tunnels named $TUNNEL_NAME, not 1. Merge the PET-932 homelab change first."
TID="$(jq -r '.result[0].id' "$TMP/tunnels.json")"
cf "cfd_tunnel/$TID/token" | jq -r '.result // empty' > "$TMP/tunnel-token" || die "the tunnel token read failed."
[ -s "$TMP/tunnel-token" ] || die "Cloudflare returned an empty token for tunnel $TID."
put_param tunnel_token "$TMP/tunnel-token"

step "Authentik .env from LXC $VMID on $PVE"
pve_ssh "$PVE" "pct exec $VMID -- cat /opt/authentik/.env" > "$TMP/env" || die "could not read /opt/authentik/.env from LXC $VMID."
grep -q '^AUTHENTIK_SECRET_KEY=.' "$TMP/env" || die "the .env holds no AUTHENTIK_SECRET_KEY."
grep -q '^PG_PASS=.' "$TMP/env" || die "the .env holds no PG_PASS."
echo "  read $(grep -c '=' "$TMP/env") settings (names only: $(sed -n 's/=.*//p' "$TMP/env" | tr '\n' ' '))"
put_param env "$TMP/env"

if [ "$TS" -eq 1 ]; then
  step "Tailscale"
  echo "  Make a one-off, pre-approved auth key in the Tailscale admin console (tag it if your ACLs use tags)."
  read -rsp "  Paste the auth key (hidden): " k; echo
  [ -n "$k" ] || die "no key pasted."
  printf '%s' "$k" > "$TMP/ts"; unset k
  put_param tailscale_authkey "$TMP/ts"
fi

if [ "$COPY" -eq 1 ]; then
  step "Is LXC $VMID the copy that serves"
  # The copy replaces the AWS database. So 119 must be the live copy: serving, and not the armed
  # standby of a cutover that already happened. accept_restore alone does not prove that when
  # the name moved before the accept_restore = false change was applied.
  UP="$(lab_running)" || die "could not read LXC $VMID's stack."
  case "$UP" in *server*) : ;; *) die "LXC $VMID's server is not running (read: '${UP:-nothing}'), so it is not the copy that serves and its database must not replace the AWS one. Nothing was copied." ;; esac
  ST="$(lab "sh -c 'if [ -x /usr/local/sbin/authentik-standby.sh ]; then /usr/local/sbin/authentik-standby.sh status || true; else echo standby=not-installed; fi'")" || die "could not read the standby's status on LXC $VMID."
  if printf '%s\n' "$ST" | grep -Eq '^armed=[0-9]'; then die "LXC $VMID is the armed standby of a cutover ($(printf '%s\n' "$ST" | grep '^armed=')), so the AWS copy is the newer one. Nothing was copied."; fi
  echo "  LXC $VMID serves (read: $UP) and is not armed"
  step "Data copy from LXC $VMID (it keeps serving)"
  PG="$(pve_ssh "$PVE" "pct exec $VMID -- docker ps --format '{{.Names}}'" | grep -E 'postgres' | head -n 1 || true)"
  [ -n "$PG" ] || die "no running Postgres container on LXC $VMID."
  VER="$(pve_ssh "$PVE" "pct exec $VMID -- docker exec $PG sh -c 'psql -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" -tAc \"show server_version_num\"'" | tr -d '[:space:]')"
  case "$VER" in ''|*[!0-9]*) die "could not read the Postgres version from $PG." ;; esac
  [ "$VER" -lt 170000 ] || die "LXC $VMID runs Postgres $VER. The AWS host runs 16, which cannot restore a newer dump. Raise the image in environments/authentik first."
  if [ "$FINAL" -eq 1 ]; then
    step "Where does the LDAP outpost on LXC $VMID ask"
    # The outpost stays on 119 after the cutover. One that asks the local server (http://server:9000)
    # loses it when the server stops, and every LDAP bind fails (2026-12-07). It must ask the public
    # name, which follows the copy that serves. The standby role sets it.
    OUTPOST="$(lab "grep -E '^[[:space:]]*AUTHENTIK_HOST:' /opt/authentik/docker-compose.yml" | tr -d ' "\r' || true)"
    [ "$(printf '%s\n' "$OUTPOST" | grep -c .)" -eq 1 ] || die "read $(printf '%s\n' "$OUTPOST" | grep -c .) AUTHENTIK_HOST lines in LXC $VMID's compose file, and expected 1 (the ldap outpost). Nothing was stopped."
    [ "$OUTPOST" = "AUTHENTIK_HOST:https://auth.pdlab.dev" ] || die "the LDAP outpost on LXC $VMID asks '${OUTPOST#AUTHENTIK_HOST:}', not https://auth.pdlab.dev, so LDAP would fail once 119's server stops. Apply services/configure-authentik-standby.yml first. Nothing was stopped."
    echo "  the outpost asks https://auth.pdlab.dev"
    step "Final copy: stop the server and worker on LXC $VMID (sign-in pauses here)"
    LAB_STOPPED=1
    # 119 is not armed yet, so a standby timer run during the copy restores nothing.
    locked "rm -f /var/lib/authentik-standby/armed && cd /opt/authentik && docker compose stop server worker" >/dev/null || die "could not stop the server and worker on LXC $VMID."
    UP="$(lab_running)" || die "could not read LXC $VMID's stack after the stop."
    [ -z "$UP" ] || die "after the stop, LXC $VMID still runs: $UP. Nothing was copied."
    echo "  stopped; read 0 of server and worker running"
  fi
  SRC_COUNTS="$(printf '%s\n' "$COUNT_SQL" | pve_ssh "$PVE" "pct exec $VMID -- docker exec -i $PG sh -c 'psql -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" -tA'" | tr -d '\r\n')" || die "could not read the row counts on LXC $VMID."
  printf '%s' "$SRC_COUNTS" | grep -Eq '^users=[0-9]+ groups=[0-9]+ apps=[0-9]+ providers=[0-9]+ events=[0-9]+$' || die "the row counts on LXC $VMID read as '$(printf '%s' "$SRC_COUNTS" | cut -c1-80)'."
  echo "  LXC $VMID holds: $SRC_COUNTS"
  pve_ssh "$PVE" "pct exec $VMID -- docker exec $PG sh -c 'pg_dump -Fc -U \"\$POSTGRES_USER\" \"\$POSTGRES_DB\"'" > "$TMP/authentik.dump" \
    || die "pg_dump on LXC $VMID failed."
  DS="$(wc -c < "$TMP/authentik.dump" | tr -d ' ')"
  [ "$DS" -gt 100000 ] || die "the dump is $DS bytes, too small for an Authentik database."
  # 119 keeps media in a named Docker volume, mounted at /media in the server container. A bind
  # mount at /opt/authentik/media is the other layout, so read the server's own /media mount.
  MEDIA_SRC="$(lab "sh -c 'cd /opt/authentik && docker inspect \$(docker compose ps -aq server)'" | jq -r '.[0].Mounts[] | select(.Destination == "/media") | .Source')" || die "could not read where LXC $VMID keeps its media."
  case "$MEDIA_SRC" in /*) ;; *) die "LXC $VMID's server has no /media mount (read '$MEDIA_SRC')." ;; esac
  pve_ssh "$PVE" "pct exec $VMID -- tar -czf - -C $MEDIA_SRC ." > "$TMP/media.tar.gz" || die "could not read $MEDIA_SRC on LXC $VMID."
  STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
  aws_ s3 cp "$TMP/authentik.dump" "s3://$BUCKET/migrate/authentik.dump" --only-show-errors
  aws_ s3 cp "$TMP/media.tar.gz" "s3://$BUCKET/migrate/media.tar.gz" --only-show-errors
  # READY goes last, so the host never restores half a copy.
  printf '%s %s %s\n' "$STAMP" "$(sha "$TMP/authentik.dump")" "$(sha "$TMP/media.tar.gz")" > "$TMP/READY"
  aws_ s3 cp "$TMP/READY" "s3://$BUCKET/migrate/READY" --only-show-errors
  echo "  copy $STAMP: Postgres $VER, database $DS bytes, media $(wc -c < "$TMP/media.tar.gz" | tr -d ' ') bytes"

  # Wait for the host to report this exact copy. A 2xx from the login page would also come from
  # an earlier copy, so the page is not proof. The host writes backups/status.json on every sync.
  step "Waiting for the host to restore copy $STAMP (up to 10 minutes)"
  RESTORED=0; phase=""; got=""
  for i in $(seq 1 40); do
    if aws_ s3 cp "s3://$BUCKET/backups/status.json" "$TMP/status.json" --only-show-errors 2>/dev/null; then
      phase="$(jq -r '.phase // empty' "$TMP/status.json")"
      got="$(jq -r '.restored_stamp // empty' "$TMP/status.json")"
      detail="$(jq -r '.detail // empty' "$TMP/status.json")"
      case "$phase" in
        ok) [ "$got" != "$STAMP" ] || { RESTORED=1; break; } ;;
        # An error that names an earlier copy is not about this one: the host syncs every two
        # minutes, so it gets twelve polls (three minutes) to pick this copy up, then the run
        # stops. An error that names this copy may clear on the next sync, so it polls on to the
        # ten-minute limit below.
        error) [ "$got" = "$STAMP" ] || [ "$i" -le 12 ] || die "the host reports an error: $detail. On the host: aws ssm start-session, then journalctl -u authentik-sync." ;;
        waiting|restoring) : ;;
        held) die "the host is held for a return to the lab (state/HOLD). Release it first: ./scripts/authentik-return-to-lab.sh --profile $PROFILE --release-aws" ;;
        *) die "the host's status.json has an unknown phase '$phase'." ;;
      esac
    fi
    sleep 15
  done
  [ "$RESTORED" -eq 1 ] || die "after 10 minutes the host reports phase '${phase:-none}' with copy '${got:-none}', not $STAMP. On the host: aws ssm start-session, then journalctl -u authentik-sync."
  echo "  the host serves copy $STAMP and reports healthy ($(jq -r .checked_at "$TMP/status.json"))"
  DST_COUNTS="$(jq -r '.restored_counts // empty' "$TMP/status.json")"
  echo "  the host restored: ${DST_COUNTS:-no counts reported}"
  if [ "$FINAL" -eq 1 ]; then
    # 119 was stopped before the counts and the dump, so the two sides must agree exactly.
    [ -n "$DST_COUNTS" ] || die "the host reported no row counts, so the copy is unproven. Apply environments/authentik from main first (aws-apply.yml), then run --final again."
    [ "$DST_COUNTS" = "$SRC_COUNTS" ] || die "the counts differ. LXC $VMID: $SRC_COUNTS. AWS: $DST_COUNTS. The cutover stops here."
    # Arm the standby with this copy's stamp. From here 119 restores AWS backups, but only
    # backups of this copy or a later one, never a backup of an earlier rehearsal copy.
    locked "install -d -m 0700 /var/lib/authentik-standby && echo \"$STAMP \$(date -u +%s)\" > /var/lib/authentik-standby/armed && rm -f /var/lib/authentik-standby/restored /var/lib/authentik-standby/served-at /var/lib/authentik-standby/last.dump /var/lib/authentik-standby/last-media.tar.gz /var/lib/authentik-standby/last.line" || die "could not arm the standby on LXC $VMID, so the cutover stops here."
    PROVEN=1
    refresh
    echo "  LXC $VMID is armed as the standby of copy $STAMP"
    echo
    echo "FINAL COPY PROVEN: copy $STAMP, both sides hold $SRC_COUNTS."
    echo "LXC $VMID's server and worker stay stopped. Sign-in is paused until auth.pdlab.dev moves."
    echo "Next, in this order:"
    echo "  1. Merge the cutover change (authentik_side = \"aws\", accept_restore = false). The apply on merge moves auth.pdlab.dev."
    echo "  2. Apply accept_restore = false at once (aws-apply.yml, root authentik, apply)."
    echo "To abandon the cutover instead: $0 --start-lab"
    exit 0
  fi
  # Without --final the lab keeps writing, so a difference in events is expected, not a fault.
  [ "$DST_COUNTS" = "$SRC_COUNTS" ] || echo "  note: the lab kept serving during this copy, so the counts may differ. --final stops it and requires a match."
  exit 0
fi
echo
echo "Done. The host picks the secrets up within two minutes. Run again with --copy-data to start it."
