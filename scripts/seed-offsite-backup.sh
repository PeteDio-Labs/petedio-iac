#!/usr/bin/env bash
# seed-offsite-backup.sh — place the offsite-backup writer's key on the backup hosts.
# Pedro runs it from the Mac (PET-511). It needs environments/offsite-backup applied first.
#
# WHAT IT DOES. Makes one access key for the IAM user petedio-offsite-backup-writer (Terraform made the
# user, with a PutObject-only policy), proves what the key can and cannot do, then writes
# /etc/offsite-backup/aws.env (mode 0600) in LXC 231, 245, 221 and 223, and on the node pve01, which holds
# the vzdump archives (PET-1259). It stores nothing in Vault: the
# offsite copy has to survive Vault, which lives in the lab it protects. The key can only write, so a
# copy on a lab host leaks nothing readable. No value reaches argv or the screen.
#
# Without --rotate it stops if the user already holds a key. With --rotate it makes a second key,
# proves and places it, then deletes the older key.
#
#   ./scripts/seed-offsite-backup.sh --profile <aws profile for account 847547470418>
#   ./scripts/seed-offsite-backup.sh --profile <profile> --rotate
set -euo pipefail
umask 077

PROFILE=""; ROTATE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --profile) PROFILE="${2:?--profile needs a name}"; shift 2 ;;
    --rotate) ROTATE=1; shift ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done
[ -n "$PROFILE" ] || { echo "ABORT: pass --profile <aws profile>." >&2; exit 2; }

ACCT="847547470418"; REGION="us-east-2"
BUCKET="petedio-offsite-backup-$ACCT"; USER_NAME="petedio-offsite-backup-writer"
PVE03="${PVE03_HOST:-root@192.168.50.10}"   # runs `pct exec` for 231, 245, 221 and 223
PVE_SSH_KEY="${PVE_SSH_KEY:-$HOME/.ssh/id_ed25519_proxmox_pedro}"
# vmid:state. Edit only if a guest moves; the script checks each one answers.
TARGETS="231 245 221 223"
# Nodes that run the job on the host itself, by address. pve01 holds the backup store (PET-1259).
PVE01="${PVE01_HOST:-root@192.168.50.12}"
NODE_TARGETS="$PVE01"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }
pve_ssh(){ if [ -f "$PVE_SSH_KEY" ]; then ssh -o BatchMode=yes -o IdentitiesOnly=yes -i "$PVE_SSH_KEY" "$@"; else ssh -o BatchMode=yes "$@"; fi; }
for t in aws jq ssh shasum; do command -v "$t" >/dev/null || die "$t not in PATH."; done
aws_(){ aws --profile "$PROFILE" --region "$REGION" --no-cli-pager "$@"; }
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

step "AWS"
GOT="$(aws_ sts get-caller-identity --query Account --output text 2>/dev/null || true)"
[ "$GOT" = "$ACCT" ] || die "profile '$PROFILE' is account '${GOT:-unreadable}', not $ACCT."
aws_ s3api head-bucket --bucket "$BUCKET" 2>/dev/null || die "s3://$BUCKET does not exist. Apply environments/offsite-backup first."
aws_ iam get-user --user-name "$USER_NAME" >/dev/null 2>&1 || die "IAM user $USER_NAME does not exist. Apply environments/offsite-backup first."
INLINE="$(aws_ iam list-user-policies --user-name "$USER_NAME" --query 'length(PolicyNames)' --output text)"
MANAGED="$(aws_ iam list-attached-user-policies --user-name "$USER_NAME" --query 'length(AttachedPolicies)' --output text)"
GROUPS_N="$(aws_ iam list-groups-for-user --user-name "$USER_NAME" --query 'length(Groups)' --output text)"
[ "$INLINE" = 1 ] && [ "$MANAGED" = 0 ] && [ "$GROUPS_N" = 0 ] || die "the user holds $INLINE inline, $MANAGED managed policies and $GROUPS_N groups. Expected 1, 0 and 0."
echo "  account $ACCT, bucket $BUCKET, user $USER_NAME with 1 inline policy, 0 managed, 0 groups"

step "Each host answers"
for id in $TARGETS; do
  pve_ssh "$PVE03" "pct exec $id -- test -d /etc/offsite-backup" || die "LXC $id has no /etc/offsite-backup. Run playbooks/backup/configure-offsite-backup.yml first."
  echo "  LXC $id: ready"
done
for n in $NODE_TARGETS; do
  pve_ssh "$n" "test -d /etc/offsite-backup" || die "$n has no /etc/offsite-backup. Run playbooks/backup/configure-offsite-backup.yml first."
  echo "  node $n: ready"
done

step "Make and prove the key"
aws_ iam list-access-keys --user-name "$USER_NAME" --query 'AccessKeyMetadata[].AccessKeyId' --output json > "$TMP/old.json"
OLD_N="$(jq length "$TMP/old.json")"
[ "$ROTATE" -eq 1 ] || [ "$OLD_N" -eq 0 ] || die "the user already holds $OLD_N key(s). Pass --rotate to replace it."
[ "$OLD_N" -lt 2 ] || die "the user holds 2 keys, the IAM limit. Delete the unused one in IAM."
aws_ iam create-access-key --user-name "$USER_NAME" --output json > "$TMP/key.json" || die "could not create a key."
NEW_ID="$(jq -r .AccessKey.AccessKeyId "$TMP/key.json")"
jq -r '"AWS_ACCESS_KEY_ID=" + .AccessKey.AccessKeyId, "AWS_SECRET_ACCESS_KEY=" + .AccessKey.SecretAccessKey' "$TMP/key.json" > "$TMP/aws.env"
rm -f "$TMP/key.json"
as_key(){ ( set -a; . "$TMP/aws.env"; set +a; unset AWS_PROFILE AWS_SESSION_TOKEN; aws --region "$REGION" --no-cli-pager "$@" ); }
printf 'probe' > "$TMP/probe"
OK=0
for _ in 1 2 3 4 5 6 7 8; do
  if as_key s3api put-object --bucket "$BUCKET" --key status/seed-probe --body "$TMP/probe" > /dev/null 2> "$TMP/put.err"; then OK=1; break; fi
  sleep 5
done
[ "$OK" -eq 1 ] || die "the new key cannot write status/: $(head -c 200 "$TMP/put.err"). Delete key $NEW_ID in IAM."
echo "  writes under status/: yes"
refused(){ local label="$1"; shift
  if as_key "$@" > /dev/null 2> "$TMP/deny.err"; then die "the key can $label. That is wider than write-only. Delete key $NEW_ID in IAM."; fi
  grep -Eq 'AccessDenied|not authorized|Forbidden|403' "$TMP/deny.err" || die "the $label probe failed for another reason: $(head -c 200 "$TMP/deny.err")"
  echo "  $label: refused"; }
refused "read an object" s3api get-object --bucket "$BUCKET" --key status/seed-probe "$TMP/out"
refused "list the bucket" s3api list-objects-v2 --bucket "$BUCKET" --max-keys 1
refused "delete an object" s3api delete-object --bucket "$BUCKET" --key status/seed-probe
refused "write outside the named prefixes" s3api put-object --bucket "$BUCKET" --key other/probe --body "$TMP/probe"

step "Place the key"
WANT="$(shasum -a 256 "$TMP/aws.env" | cut -d' ' -f1)"
for id in $TARGETS; do
  pve_ssh "$PVE03" "pct exec $id -- sh -c 'umask 077; cat > /etc/offsite-backup/aws.env.new && mv /etc/offsite-backup/aws.env.new /etc/offsite-backup/aws.env'" < "$TMP/aws.env" \
    || die "could not write the key in LXC $id. Key $NEW_ID exists in IAM. Fix the ssh, then run again with --rotate."
  HAVE="$(pve_ssh "$PVE03" "pct exec $id -- sh -c 'sha256sum /etc/offsite-backup/aws.env; stat -c %a /etc/offsite-backup/aws.env'" | tr '\n' ' ')"
  case "$HAVE" in "$WANT "*" 600 ") echo "  LXC $id: written, digest matches, mode 600" ;; *) die "LXC $id holds a file that does not match (digest or mode)." ;; esac
done
for n in $NODE_TARGETS; do
  pve_ssh "$n" "sh -c 'umask 077; cat > /etc/offsite-backup/aws.env.new && mv /etc/offsite-backup/aws.env.new /etc/offsite-backup/aws.env'" < "$TMP/aws.env" \
    || die "could not write the key on $n. Key $NEW_ID exists in IAM. Fix the ssh, then run again with --rotate."
  HAVE="$(pve_ssh "$n" "sh -c 'sha256sum /etc/offsite-backup/aws.env; stat -c %a /etc/offsite-backup/aws.env'" | tr '\n' ' ')"
  case "$HAVE" in "$WANT "*" 600 ") echo "  node $n: written, digest matches, mode 600" ;; *) die "$n holds a file that does not match (digest or mode)." ;; esac
done

if [ "$OLD_N" -gt 0 ]; then
  step "Delete the older key"
  for k in $(jq -r '.[]' "$TMP/old.json"); do aws_ iam delete-access-key --user-name "$USER_NAME" --access-key-id "$k" || die "could not delete an older key."; done
fi
LEFT="$(aws_ iam list-access-keys --user-name "$USER_NAME" --query 'length(AccessKeyMetadata)' --output text)"
[ "$LEFT" = 1 ] || die "the user holds $LEFT keys, not 1."
echo
echo "Done. $USER_NAME holds 1 key, write-only, placed on LXC $TARGETS and on $NODE_TARGETS."
echo "First run: ssh $PVE03 pct exec <id> -- systemctl start offsite-backup.service, for each id."
echo "On pve01: systemctl start offsite-backup-vzdump-<vmid>.service, after the size check in the runbook. Then scripts/offsite-restore-test.sh."
