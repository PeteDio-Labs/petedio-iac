#!/usr/bin/env bash
# test-seed-authentik-standby.sh — drive scripts/seed-authentik-standby.sh against fake aws, vault
# and ssh commands. It proves the gates: an existing or unreadable Vault path stops the run before
# IAM changes, a key that reaches past backups/ is refused, the write uses check-and-set, and a
# rotation leaves one key. Each case prints what it checked. Any failure exits 1.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
SEED="$PWD/scripts/seed-authentik-standby.sh"
[ -f "$SEED" ] || { echo "FAIL: $SEED is missing"; exit 1; }
ROOT="$(mktemp -d)"; trap 'rm -rf "$ROOT"' EXIT
FAKE="$ROOT/bin"; mkdir -p "$FAKE"
PASS=0; FAIL=0
ok()  { PASS=$((PASS + 1)); echo "  ok: $*"; }
bad() { FAIL=$((FAIL + 1)); echo "  FAIL: $*"; }

# aws: IAM state lives in $C. A call with AWS_ACCESS_KEY_ID in the environment is the new key.
cat > "$FAKE/aws" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
if [ -n "${AWS_ACCESS_KEY_ID:-}" ]; then
  echo "KEY $*" >> "$C/aws.log"
  case "$*" in
    *"list-objects-v2"*"--prefix backups/"*) echo 2 ;;
    *"get-object"*backups/status.json*) [ "${NO_READ:-0}" = 1 ] && { echo "An error occurred (AccessDenied)" >&2; exit 254; }; echo '{"phase":"ok"}' > "${!#}" ;;
    *"get-object"*config/settings.env*) [ "${WIDE:-0}" = 1 ] && exit 0; echo "An error occurred (AccessDenied)" >&2; exit 254 ;;
    *) echo "An error occurred (AccessDenied)" >&2; exit 254 ;;
  esac
  exit 0
fi
echo "ADMIN $*" >> "$C/aws.log"
shift 5
case "$1 $2" in
  "sts get-caller-identity") echo 847547470418 ;;
  "s3api head-bucket") ;;
  "iam get-user") [ -f "$C/user" ] || { echo "An error occurred (NoSuchEntity)" >&2; exit 254; } ;;
  "iam create-user") touch "$C/user" ;;
  "iam put-user-policy") for a in "$@"; do case "$a" in file://*) cp "${a#file://}" "$C/policy" ;; esac; done ;;
  "iam get-user-policy") cat "$C/policy" ;;
  "iam list-user-policies") echo 1 ;;
  "iam list-attached-user-policies") echo "${MANAGED:-0}" ;;
  "iam list-groups-for-user") echo 0 ;;
  "iam list-access-keys") case "$*" in *AccessKeyId*) jq -R . "$C/keys" | jq -s . ;; *) grep -c . "$C/keys" || true ;; esac ;;
  "iam create-access-key") id="AKIANEW$RANDOM"; echo "$id" >> "$C/keys"; printf '{"AccessKey":{"AccessKeyId":"%s","SecretAccessKey":"leakcanary"}}\n' "$id" ;;
  "iam delete-access-key") a="$*"; k="${a##*--access-key-id }"; grep -v "^$k$" "$C/keys" > "$C/keys.n" || true; mv "$C/keys.n" "$C/keys" ;;
  *) echo "fake aws: unhandled $*" >&2; exit 2 ;;
esac
SH
# vault: $C/vault.json is the path's data, $C/vault.version its version. VAULT_MODE=denied hides the data.
cat > "$FAKE/vault" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
echo "$*" >> "$C/vault.log"
case "$1 $2" in
  "token lookup") ;;
  "kv get")
    [ "${VAULT_MODE:-}" = denied ] && { echo "permission denied" >&2; exit 2; }
    [ -f "$C/vault.json" ] || { echo "No value found at kv/data/services/authentik-standby" >&2; exit 2; }
    jq -n --slurpfile d "$C/vault.json" --argjson v "$(cat "$C/vault.version")" '{data: {data: $d[0], metadata: {version: $v}}}' ;;
  "kv metadata")
    [ "${VAULT_MODE:-}" = denied ] && exit 0
    [ -f "$C/vault.json" ] || { echo "No value found at kv/metadata/services/authentik-standby" >&2; exit 2; } ;;
  "kv put")
    cas="${3#-cas=}"; [ "$cas" = "$(cat "$C/vault.version")" ] || { echo "check-and-set parameter did not match" >&2; exit 2; }
    cat > "$C/vault.json"; echo $((cas + 1)) > "$C/vault.version" ;;
  *) echo "fake vault: unhandled $*" >&2; exit 2 ;;
esac
SH
cat > "$FAKE/ssh" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
case "${!#}" in
  *"cat > /etc/authentik-standby/aws.env.new"*) cat > "$C/guest-aws.env" ;;
  *sha256sum*) printf '%s  /etc/authentik-standby/aws.env\n600\n' "$(sha256sum "$C/guest-aws.env" | cut -d' ' -f1)" ;;
  *) echo "fake ssh: unhandled" >&2; exit 2 ;;
esac
SH
printf '#!/usr/bin/env bash\nexit 0\n' > "$FAKE/sleep"
chmod +x "$FAKE"/*

fresh() { export C="$ROOT/case$((PASS + FAIL))-$RANDOM"; mkdir -p "$C"; : > "$C/keys"; : > "$C/aws.log"; : > "$C/vault.log"; echo 0 > "$C/vault.version"; }
run() { set +e; env -u AWS_ACCESS_KEY_ID -u AWS_SECRET_ACCESS_KEY -u AWS_SESSION_TOKEN PATH="$FAKE:$PATH" VAULT_TOKEN=fake "$@" > "$C/out" 2>&1; echo $?; set -e; }
says() { grep -q -- "$1" "$C/out"; }
keys() { grep -c . "$C/keys" || true; }
iam_changed() { grep -Eq 'ADMIN .*iam (create|put|delete)' "$C/aws.log"; }

echo "case 1: a first seed"
fresh; rc="$(run bash "$SEED" --profile p)"
[ "$rc" = 0 ] && [ "$(keys)" = 1 ] && [ "$(cat "$C/vault.version")" = 1 ] && grep -q '^AWS_SECRET_ACCESS_KEY=' "$C/guest-aws.env" && grep -q -- '-cas=0' "$C/vault.log" \
  && ok "exit 0, 1 key, Vault written with cas=0, file placed in the guest" || bad "rc=$rc keys=$(keys); $(tail -n 3 "$C/out")"
! grep -q 'leakcanary' "$C/out" "$C/aws.log" "$C/vault.log" && ok "the secret appears in no output and no argv" || bad "the secret leaked into output or argv"
[ "$(jq -c '[.Statement[].Action]' "$C/policy")" = '["s3:GetObject","s3:ListBucket"]' ] && ok "the policy grants GetObject and ListBucket only" || bad "policy: $(jq -c . "$C/policy")"

echo "case 2: the path already holds a key"
fresh; echo '{"aws_access_key_id":"old","aws_secret_access_key":"old"}' > "$C/vault.json"; echo 3 > "$C/vault.version"
rc="$(run bash "$SEED" --profile p)"
[ "$rc" = 1 ] && says "already holds a key" && ! iam_changed && ok "exit 1 before any IAM change" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 3: a token that sees the path but cannot read it"
fresh; rc="$(run env VAULT_MODE=denied bash "$SEED" --profile p)"
[ "$rc" = 1 ] && says "cannot read it" && ! iam_changed && ok "exit 1 before any IAM change" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 4: a key that reads past backups/"
fresh; rc="$(run env WIDE=1 bash "$SEED" --profile p)"
[ "$rc" = 1 ] && says "wider than read-only" && [ "$(cat "$C/vault.version")" = 0 ] && [ ! -f "$C/guest-aws.env" ] && ok "exit 1, Vault and the guest untouched" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 5: a user with an extra managed policy"
fresh; rc="$(run env MANAGED=1 bash "$SEED" --profile p)"
[ "$rc" = 1 ] && says "1 managed policies" && [ "$(keys)" = 0 ] && ok "exit 1, no key created" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "case 6: a rotation"
fresh; rc="$(run bash "$SEED" --profile p)"; first="$(cat "$C/keys")"
rc="$(run bash "$SEED" --profile p --rotate)"
[ "$rc" = 0 ] && [ "$(keys)" = 1 ] && [ "$(cat "$C/keys")" != "$first" ] && [ "$(cat "$C/vault.version")" = 2 ] && says "deleted 1 of 1" && ok "exit 0, one new key, the old one deleted, Vault at version 2" || bad "rc=$rc keys=$(keys); $(tail -n 3 "$C/out")"

echo "case 7: a key that cannot read a backup object"
fresh; rc="$(run env NO_READ=1 bash "$SEED" --profile p)"
[ "$rc" = 1 ] && says "cannot read backups/status.json" && [ "$(cat "$C/vault.version")" = 0 ] && [ ! -f "$C/guest-aws.env" ] && ok "exit 1, Vault and the guest untouched" || bad "rc=$rc; $(tail -n 2 "$C/out")"

echo "test-seed-authentik-standby: $PASS passed, $FAIL failed, across 7 cases."
[ "$FAIL" -eq 0 ] && [ "$PASS" -eq 9 ] || { echo "FAIL: expected 9 checks to pass."; exit 1; }
