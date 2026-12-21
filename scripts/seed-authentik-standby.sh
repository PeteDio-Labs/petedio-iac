#!/usr/bin/env bash
# seed-authentik-standby.sh — give LXC 119 a read-only key for the AWS Authentik's backups.
# Pedro runs it from the Mac, which reaches the AWS account, Vault and pve03 (PET-511).
#
# WHY. 119 is the standby: roles/authentik-standby restores the AWS host's nightly dump into
# 119's own Postgres. The dump sits in s3://petedio-authentik-<account>/backups/, and the AWS
# host accepts no inbound traffic, so 119 pulls it with a key of its own.
#
# WHAT IT MAKES.
#   IAM user petedio-authentik-standby, with one inline policy: s3:GetObject on backups/*, and
#   s3:ListBucket on that prefix. Nothing else: no config/, no migrate/, no Parameter Store.
#   One access key, stored at kv/services/authentik-standby (aws_access_key_id,
#   aws_secret_access_key) and written to /etc/authentik-standby/aws.env inside LXC 119, mode 0600.
# The dumps hold Authentik's whole database, so treat this key as you treat kv/services/authentik.
#
# ORDER. Run it after environments/authentik is applied and the host has run once (the bucket
# and backups/status.json exist). It does not need the
# standby playbook first. Then apply services/configure-authentik-standby.yml through lab-action.
#
# Without --rotate it stops when the Vault path already holds a key. With --rotate it makes a
# second key, proves and places it, then deletes every older key of the user.
# No value reaches argv or the screen: the script prints lengths, names and digests only.
#
#   AWS:   a profile for account 847547470418 that can manage IAM users.
#   Vault: $VAULT_TOKEN, else the macOS Keychain item $VAULT_TOKEN_KEYCHAIN_ITEM.
#   pve03: ssh as root (default root@192.168.50.10), which runs `pct exec 119`. The key is
#          $PVE_SSH_KEY (default ~/.ssh/id_ed25519_proxmox_pedro).
#
# Usage:
#   ./scripts/seed-authentik-standby.sh --profile <profile>
#   ./scripts/seed-authentik-standby.sh --profile <profile> --rotate
set -euo pipefail
umask 077

PROFILE=""; ROTATE=0; PVE="${PVE_HOST:-root@192.168.50.10}"; VMID=119
while [ $# -gt 0 ]; do
  case "$1" in
    --profile) PROFILE="${2:?--profile needs a name}"; shift 2 ;;
    --rotate) ROTATE=1; shift ;;
    --pve-host) PVE="${2:?--pve-host needs user@host}"; shift 2 ;;
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done
[ -n "$PROFILE" ] || { echo "ABORT: pass --profile <aws profile>." >&2; exit 2; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
ACCT="847547470418"; REGION="us-east-2"
BUCKET="petedio-authentik-$ACCT"
USER_NAME="petedio-authentik-standby"; POLICY_NAME="read-backups"
VPATH="kv/services/authentik-standby"
VAULT_TOKEN_KEYCHAIN_ITEM="${VAULT_TOKEN_KEYCHAIN_ITEM:-vault-root-token}"
export VAULT_ADDR="${VAULT_ADDR:-https://192.168.50.223:8200}"
export VAULT_CACERT="${VAULT_CACERT:-$REPO_ROOT/environments/homelab/vault-ca.crt}"

step(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[1;31mABORT: %s\033[0m\n' "$*" >&2; exit 1; }
# root@pve03 accepts the Proxmox key, which is not an ssh default identity. When the key file is
# absent, ssh falls back to its own identities and agent.
PVE_SSH_KEY="${PVE_SSH_KEY:-$HOME/.ssh/id_ed25519_proxmox_pedro}"
pve_ssh(){ if [ -f "$PVE_SSH_KEY" ]; then ssh -o BatchMode=yes -o IdentitiesOnly=yes -i "$PVE_SSH_KEY" "$@"; else ssh -o BatchMode=yes "$@"; fi; }
for t in aws vault jq ssh shasum; do command -v "$t" >/dev/null || die "$t not in PATH."; done
aws_(){ aws --profile "$PROFILE" --region "$REGION" --no-cli-pager "$@"; }
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

step "AWS"
GOT="$(aws_ sts get-caller-identity --query Account --output text 2>/dev/null || true)"
[ "$GOT" = "$ACCT" ] || die "profile '$PROFILE' is account '${GOT:-unreadable}', not $ACCT."
aws_ s3api head-bucket --bucket "$BUCKET" 2>/dev/null || die "s3://$BUCKET does not exist. Run aws-apply.yml for root authentik first."
echo "  account $ACCT, bucket $BUCKET"

step "Vault: is $VPATH absent"
if [ -z "${VAULT_TOKEN:-}" ] && command -v security >/dev/null; then
  if [ "${VAULT_ALLOW_KEYCHAIN_ROOT:-}" = 1 ]; then
    VAULT_TOKEN="$(security find-generic-password -s "$VAULT_TOKEN_KEYCHAIN_ITEM" -w 2>/dev/null || true)"
  else
    echo "PET-1060: scripts no longer read the saved root token from the Keychain by default. Set VAULT_TOKEN to a tagged token from scripts/mint-root-change-token.sh, or set VAULT_ALLOW_KEYCHAIN_ROOT=1 for this run." >&2
  fi
fi
[ -n "${VAULT_TOKEN:-}" ] || die "no VAULT_TOKEN and no Keychain item '$VAULT_TOKEN_KEYCHAIN_ITEM'. Export VAULT_TOKEN."
export VAULT_TOKEN
vault token lookup >/dev/null 2>&1 || die "the Vault token is invalid, or Vault is sealed. Run scripts/pet-secrets doctor."
# An exit code cannot tell an absent path from a refused read, so read the metadata as well.
VERSION=0
if vault kv get -format=json "$VPATH" > "$TMP/cur.json" 2> "$TMP/cur.err"; then
  [ "$(jq -r '.data.data | type' "$TMP/cur.json")" = object ] || die "$VPATH exists but its current version is deleted. Undelete or destroy it by hand first."
  VERSION="$(jq -r '.data.metadata.version' "$TMP/cur.json")"
  echo "  $VPATH exists at version $VERSION, fields: $(jq -r '.data.data | keys | join(", ")' "$TMP/cur.json")"
  [ "$ROTATE" -eq 1 ] || die "$VPATH already holds a key. Nothing was changed. Pass --rotate to replace it."
elif vault kv metadata get "$VPATH" >/dev/null 2> "$TMP/meta.err"; then
  die "this token sees $VPATH but cannot read it. Use a token whose policy reads kv/data/services/authentik-standby."
elif grep -q '^No value found at ' "$TMP/meta.err"; then
  echo "  $VPATH is absent (version 0)"
  [ "$ROTATE" -eq 0 ] || die "--rotate needs an existing key at $VPATH, and the path is absent. Run without --rotate."
else
  die "could not tell whether $VPATH exists: $(head -c 200 "$TMP/meta.err")"
fi
rm -f "$TMP/cur.json"

step "IAM user $USER_NAME"
jq -n --arg b "arn:aws:s3:::$BUCKET" '{Version: "2012-10-17", Statement: [
  {Sid: "ReadBackups", Effect: "Allow", Action: "s3:GetObject", Resource: ($b + "/backups/*")},
  {Sid: "ListBackups", Effect: "Allow", Action: "s3:ListBucket", Resource: $b, Condition: {StringLike: {"s3:prefix": "backups/*"}}}
]}' > "$TMP/policy.json"
if aws_ iam get-user --user-name "$USER_NAME" >/dev/null 2> "$TMP/user.err"; then
  echo "  the user exists"
elif grep -q NoSuchEntity "$TMP/user.err"; then
  aws_ iam create-user --user-name "$USER_NAME" --tags Key=project,Value=petedio-authentik >/dev/null || die "could not create the user."
  echo "  created the user"
else
  die "could not read the user: $(head -c 200 "$TMP/user.err")"
fi
aws_ iam put-user-policy --user-name "$USER_NAME" --policy-name "$POLICY_NAME" --policy-document "file://$TMP/policy.json" || die "could not write the inline policy."
# Read the user's whole grant back. Anything beyond the one inline policy is wider than this script made.
aws_ iam get-user-policy --user-name "$USER_NAME" --policy-name "$POLICY_NAME" --query PolicyDocument --output json > "$TMP/policy.back"
[ "$(jq -S -c . "$TMP/policy.json")" = "$(jq -S -c . "$TMP/policy.back")" ] || die "the stored inline policy differs from the one written."
INLINE="$(aws_ iam list-user-policies --user-name "$USER_NAME" --query 'length(PolicyNames)' --output text)"
MANAGED="$(aws_ iam list-attached-user-policies --user-name "$USER_NAME" --query 'length(AttachedPolicies)' --output text)"
GROUPS_N="$(aws_ iam list-groups-for-user --user-name "$USER_NAME" --query 'length(Groups)' --output text)"
[ "$INLINE" = 1 ] && [ "$MANAGED" = 0 ] && [ "$GROUPS_N" = 0 ] \
  || die "the user holds $INLINE inline policies, $MANAGED managed policies and $GROUPS_N groups. Expected 1, 0 and 0. Remove the extras, then run again."
echo "  policy read back: 1 inline ($POLICY_NAME), 0 managed, 0 groups"

aws_ iam list-access-keys --user-name "$USER_NAME" --query 'AccessKeyMetadata[].AccessKeyId' --output json > "$TMP/old-keys.json"
OLD_N="$(jq 'length' "$TMP/old-keys.json")"
echo "  the user holds $OLD_N access key(s) before this run"
[ "$ROTATE" -eq 1 ] || [ "$OLD_N" -eq 0 ] || die "the user already has $OLD_N key(s), but $VPATH is absent, so nobody holds their secret. Pass --rotate after seeding, or delete the stray key in IAM."
[ "$OLD_N" -lt 2 ] || die "the user has 2 keys, the IAM limit. Delete the unused one in IAM, then run again."
aws_ iam create-access-key --user-name "$USER_NAME" --output json > "$TMP/key.json" || die "could not create an access key."
NEW_ID="$(jq -r '.AccessKey.AccessKeyId' "$TMP/key.json")"
jq -r '"AWS_ACCESS_KEY_ID=" + .AccessKey.AccessKeyId, "AWS_SECRET_ACCESS_KEY=" + .AccessKey.SecretAccessKey' "$TMP/key.json" > "$TMP/aws.env"
jq '{aws_access_key_id: .AccessKey.AccessKeyId, aws_secret_access_key: .AccessKey.SecretAccessKey}' "$TMP/key.json" > "$TMP/vault.json"
rm -f "$TMP/key.json"
echo "  created a key (id ${#NEW_ID} characters, secret not shown)"

step "Prove the key's scope"
# The key reaches the CLI through the environment of one subshell, never argv.
as_key(){ ( set -a; . "$TMP/aws.env"; set +a; unset AWS_PROFILE AWS_SESSION_TOKEN; aws --region "$REGION" --no-cli-pager "$@" ); }
LISTED=0
for i in 1 2 3 4 5 6 7 8; do   # a new key takes a few seconds to work
  if as_key s3api list-objects-v2 --bucket "$BUCKET" --prefix backups/ --max-keys 5 --query 'length(Contents || `[]`)' --output text > "$TMP/list.out" 2> "$TMP/list.err"; then LISTED=1; break; fi
  sleep 5
done
[ "$LISTED" -eq 1 ] || die "the new key cannot list backups/ after 40 seconds: $(head -c 200 "$TMP/list.err"). The key $NEW_ID exists in IAM and is stored nowhere: delete it there."
echo "  lists backups/: yes (read $(cat "$TMP/list.out") object(s))"
# Reading an object is the one call the standby makes, so prove it. The AWS host writes
# backups/status.json on every sync, so the object exists once the host has run.
as_key s3api get-object --bucket "$BUCKET" --key backups/status.json "$TMP/probe-read" > /dev/null 2> "$TMP/read.err" \
  || die "the new key cannot read backups/status.json: $(head -c 200 "$TMP/read.err"). Nothing was stored. Delete key $NEW_ID in IAM, build the AWS host first (aws-apply.yml), then run this again."
[ -s "$TMP/probe-read" ] || die "backups/status.json read as empty, so the read proves nothing. Delete key $NEW_ID in IAM."
echo "  reads backups/status.json: yes ($(wc -c < "$TMP/probe-read" | tr -d ' ') bytes)"
rm -f "$TMP/probe-read"
refused(){ # $1 label; the rest is a command that must fail with AccessDenied
  local label="$1"; shift
  if as_key "$@" > /dev/null 2> "$TMP/deny.err"; then die "the key can $label. That is wider than read-only on backups/. Delete key $NEW_ID in IAM."; fi
  grep -Eq 'AccessDenied|not authorized|Forbidden|403' "$TMP/deny.err" || die "the $label probe failed for another reason, so it proves nothing: $(head -c 200 "$TMP/deny.err")"
  echo "  $label: refused"
}
refused "read config/settings.env" s3api get-object --bucket "$BUCKET" --key config/settings.env "$TMP/probe"
refused "list the whole bucket" s3api list-objects-v2 --bucket "$BUCKET" --max-keys 1
refused "write to backups/" s3api put-object --bucket "$BUCKET" --key backups/standby-probe --body "$TMP/policy.json"
refused "read Parameter Store" ssm get-parameter --name /petedio-authentik/env --with-decryption
rm -f "$TMP/probe"

step "Vault: write $VPATH"
vault kv put -cas="$VERSION" "$VPATH" - < "$TMP/vault.json" >/dev/null || die "the write to $VPATH failed (check-and-set at version $VERSION). The key $NEW_ID exists in IAM and is stored nowhere: delete it there."
vault kv get -format=json "$VPATH" > "$TMP/back.json" || die "could not read $VPATH back."
[ "$(jq -S -c '.data.data' "$TMP/back.json")" = "$(jq -S -c . "$TMP/vault.json")" ] || die "the read-back of $VPATH does not match the write."
echo "  $VPATH version $(jq -r '.data.metadata.version' "$TMP/back.json"): aws_access_key_id ($(jq -r '.data.data.aws_access_key_id | length' "$TMP/back.json") characters), aws_secret_access_key ($(jq -r '.data.data.aws_secret_access_key | length' "$TMP/back.json") characters), matches the write"
rm -f "$TMP/back.json" "$TMP/vault.json"

step "Place the key inside LXC $VMID"
pve_ssh "$PVE" "pct exec $VMID -- sh -c 'umask 077; install -d -m 0700 /etc/authentik-standby; cat > /etc/authentik-standby/aws.env.new; mv /etc/authentik-standby/aws.env.new /etc/authentik-standby/aws.env'" < "$TMP/aws.env" \
  || die "could not write /etc/authentik-standby/aws.env in LXC $VMID. Vault holds the new key $NEW_ID, and 119 does not. Fix the ssh, delete any older key of $USER_NAME in IAM so that one key remains, then run again with --rotate."
WANT="$(shasum -a 256 "$TMP/aws.env" | cut -d' ' -f1)"
HAVE="$(pve_ssh "$PVE" "pct exec $VMID -- sh -c 'sha256sum /etc/authentik-standby/aws.env; stat -c %a /etc/authentik-standby/aws.env'" | tr '\n' ' ')"
case "$HAVE" in "$WANT "*" 600 ") echo "  /etc/authentik-standby/aws.env written, digest matches, mode 600" ;; *) die "the file in LXC $VMID does not match what was written (digest or mode)." ;; esac

if [ "$OLD_N" -gt 0 ]; then
  step "Delete the older key(s)"
  DEL=0
  for k in $(jq -r '.[]' "$TMP/old-keys.json"); do
    aws_ iam delete-access-key --user-name "$USER_NAME" --access-key-id "$k" || die "could not delete an older key. Deleted $DEL of $OLD_N."
    DEL=$((DEL + 1))
  done
  echo "  deleted $DEL of $OLD_N older key(s)"
fi
LEFT="$(aws_ iam list-access-keys --user-name "$USER_NAME" --query 'length(AccessKeyMetadata)' --output text)"
[ "$LEFT" = 1 ] || die "the user holds $LEFT keys after this run, not 1."
echo
echo "Done. $USER_NAME holds 1 key, read-only on s3://$BUCKET/backups/."
echo "Next: dispatch lab-action.yml playbook_apply services/configure-authentik-standby.yml, if the standby is not installed yet."
echo "The restore runs on its timer, or now: ssh $PVE pct exec $VMID -- systemctl start authentik-standby.service"
