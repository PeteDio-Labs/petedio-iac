#!/usr/bin/env bash
# Offline test of move-minio-221-secret.sh with a fake `vault` (PET-918). No network, no real secret.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
mkdir "$T/bin"
cat > "$T/bin/vault" <<'FAKE'
#!/usr/bin/env bash
S="$FAKE_STORE"
case "$1 $2" in
  "token lookup") exit 0 ;;
  "kv get")
    [ -f "$S" ] || exit 2
    case "$3" in
      -field=root_user) sed -n 1p "$S" ;;
      -field=root_password) sed -n 2p "$S" ;;
    esac ;;
  "kv metadata") echo "No value found at kv/metadata/iac/minio-root" >&2; exit 2 ;;
  "kv put") python3 -I -c 'import json,sys;d=json.load(sys.stdin);print(d["root_user"]);print(d["root_password"])' > "$S" ;;
esac
FAKE
chmod +x "$T/bin/vault"
fail=0; n=0
run() { PATH="$T/bin:$PATH" FAKE_STORE="$T/store" VAULT_TOKEN=x MINIO_CREDS_FILE="$T/c" "$HERE/move-minio-221-secret.sh" "$@" > "$T/out" 2>&1; }
check() { n=$((n+1)); if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; cat "$T/out"; fail=1; fi; }
file() { printf 'ROOT_USER=alice\nROOT_PASSWORD=s3cr3t-pw\n' > "$T/c"; }

file; rm -f "$T/store"; run
check "dry run keeps file and writes nothing" '[ -f "$T/c" ] && [ ! -f "$T/store" ]'
run --apply
check "apply writes, then deletes" '[ ! -f "$T/c" ] && [ "$(sed -n 2p "$T/store")" = s3cr3t-pw ]'
check "no value printed" '! grep -q s3cr3t "$T/out"'
file; printf 'alice\nother\n' > "$T/store"; run --apply
check "mismatch keeps file" '[ -f "$T/c" ] && grep -q differs "$T/out"'
file; echo 'CI_MINIO_ROOT_USER=zed' >> "$T/c"; printf 'alice\ns3cr3t-pw\n' > "$T/store"; run --apply
check "other lines keep file" '[ -f "$T/c" ] && grep -q "numbers: 3" "$T/out" && ! grep -q zed "$T/out"'
run --apply --discard-other-lines
check "discard flag deletes" '[ ! -f "$T/c" ]'
run --apply
check "absent file is a no-op" 'grep -q "nothing to do" "$T/out"'
file; echo 'MINIO_ROOT_PASSWORD=second-pw' >> "$T/c"; printf 'alice\ns3cr3t-pw\n' > "$T/store"; run --apply --discard-other-lines
check "duplicate key keeps file" '[ -f "$T/c" ] && grep -q "for one key" "$T/out" && ! grep -q second-pw "$T/out"'
echo "ran $n checks"; exit $fail
