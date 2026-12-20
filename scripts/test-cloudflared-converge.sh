#!/usr/bin/env bash
# Test for ansible/playbooks/files/cloudflared-converge.sh (PET-718). A fake `docker` and `wget` on
# PATH record each call and model the two facts that broke earlier drafts: Docker refuses a second
# container on a published host port, and a stopped container keeps its image and command.
# The test fails unless:
#   - the token reaches the env file and never a command line or the output,
#   - the candidate runs, is ready, and only then does the old connector stop,
#   - an upgrade works while the old connector holds the stable port,
#   - a candidate that never gets ready leaves the old connector running,
#   - a final connector that never gets ready restores the old one, and the candidate stays until the restore is ready,
#   - a converged and ready host changes nothing, and a stopped or unready one is not reported as converged,
#   - a missing token fails.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
script="$here/ansible/playbooks/files/cloudflared-converge.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/bin"
cat > "$tmp/bin/docker" <<'D'
#!/bin/sh
echo "docker $*" >> "$T/calls"
case "$1" in
  inspect)
    case "$4" in
      cloudflared-new|cloudflared-up) [ -e "$T/c_$4" ] || exit 1 ;;
    esac
    case "$3" in
      *Config.Image*)      case "$4" in cloudflared-new|cloudflared-up) cut -d' ' -f1 "$T/c_$4" ;; *) cat "$T/image" ;; esac ;;
      *State.Status*)      cat "$T/status" ;;
      *NetworkSettings*)   case "$4" in *-new) echo 172.17.0.9 ;; *-up) echo 172.17.0.7 ;; *) echo 172.17.0.8 ;; esac ;;
      *PortBindings*)      cat "$T/ports.json" ;;
      *json*)              cat "$T/cmd.json" ;;
      *range*)             case "$4" in cloudflared-new|cloudflared-up) printf 'tunnel\n--metrics\n0.0.0.0:%s\nrun\n' "$(cut -d' ' -f2 "$T/c_$4")" ;; *) cat "$T/cmd.lines" ;; esac ;;
    esac ;;
  rm) for a in "$@"; do case "$a" in cloudflared-new|cloudflared-up) rm -f "$T/c_$a" ;; esac; done ;;
  run)
    pub=""; nm=""; im=""; mp=""; prev=""
    for a in "$@"; do case "$a" in cloudflare/cloudflared:*) im=$a ;; esac; [ "$prev" = --metrics ] && mp=${a##*:}; prev=$a; done
    while [ $# -gt 0 ]; do [ "$1" = -p ] && pub=$2; [ "$1" = --name ] && nm=$2; shift; done
    case "$nm" in cloudflared-new|cloudflared-up) echo "$im $mp" > "$T/c_$nm" ;; esac
    if [ -n "$pub" ] && [ "$pub" = "$(cat "$T/held")" ]; then echo "port is already allocated" >&2; exit 125; fi
    [ -z "$pub" ] || echo "$pub" > "$T/final_pub" ;;
  stop) echo none > "$T/held"; echo exited > "$T/status" ;;
  start) echo running > "$T/status" ;;
esac
exit 0
D
cat > "$tmp/bin/wget" <<'D'  # lint-ok: a stub that downloads nothing
#!/bin/sh
case "$*" in
  *172.17.0.9*|*172.17.0.7*)
    [ "${READY_CAND:-1}" = 1 ] || exit 1
    # A candidate answers only on the metrics port it was started with.
    case "$*" in *172.17.0.9*) f="$T/c_cloudflared-new" ;; *) f="$T/c_cloudflared-up" ;; esac
    [ -e "$f" ] || exit 1
    case "$*" in *":$(cut -d' ' -f2 "$f")/ready"*) ;; *) exit 1 ;; esac ;;
  *172.17.0.8*) [ "${READY_RESTORED:-1}" = 1 ] || exit 1 ;;
  *)            [ "${READY_FINAL:-1}" = 1 ] || exit 1 ;;
esac
echo '{"status":200,"readyConnections":4}'
D
chmod +x "$tmp/bin/docker" "$tmp/bin/wget"  # lint-ok: marks the stub executable, downloads nothing
export T="$tmp" PATH="$tmp/bin:$PATH" READY_SLEEP=0 READY_TRIES=2
envfile="$tmp/etc/tunnel.env"
img=cloudflare/cloudflared:2026.10.4
bind=192.168.50.112
run_script() { sh "$script" "${1:-$img}" cloudflared "$bind" "${PORT:-20241}" "$envfile"; }
fail() { echo "FAIL: $*"; cat "$T/calls"; exit 1; }
line() { grep -n "$1" "$T/calls" | head -1 | cut -d: -f1; }

# old <image> <status> <held-port> <token: yes|no>: the running connector as audit-cloudflared-112 found it.
old() {
  : > "$T/calls"; rm -rf "${T:?}/etc" "${T:?}/final_pub"; echo '{}' > "$T/ports.json"
  [ "${KEEP_CAND:-0}" = 1 ] || rm -f "$T"/c_*
  echo "$1" > "$T/image"; echo "$2" > "$T/status"; echo "$3" > "$T/held"
  if [ "$4" = yes ]; then
    printf '%s\n' tunnel --no-autoupdate --edge-ip-version 4 --protocol quic run --token SECRETTOKENVALUE > "$T/cmd.lines"
    echo '["tunnel","--no-autoupdate","--edge-ip-version","4","--protocol","quic","run","--token","SECRETTOKENVALUE"]' > "$T/cmd.json"
  else
    : > "$T/cmd.lines"; echo '["tunnel"]' > "$T/cmd.json"
  fi
}
managed() { # a connector already on the managed configuration
  echo '["tunnel","--no-autoupdate","--metrics","0.0.0.0:20241","run"]' > "$T/cmd.json"
  echo '{"20241/tcp":[{"HostIp":"192.168.50.112","HostPort":"20241"}]}' > "$T/ports.json"
  mkdir -p "$T/etc"; echo "TUNNEL_TOKEN=x" > "$envfile"
}

# 1. first apply: the old connector publishes nothing.
old cloudflare/cloudflared:2026.10.4 running none yes
out=$(run_script)
grep -q 'SECRETTOKENVALUE' <<<"$out" && fail "token printed"
grep -q 'SECRETTOKENVALUE' "$T/calls" && fail "token on a docker command line"
[ "$(cat "$envfile")" = "TUNNEL_TOKEN=SECRETTOKENVALUE" ] || fail "env file wrong"
[ "$(stat -c %a "$envfile")" = 600 ] || fail "env file mode"
grep -- '^docker run' "$T/calls" | grep -q -- '--token' && fail "token flag still passed"
grep -- '^docker run' "$T/calls" | grep -q -- '--edge-ip-version 4 --protocol quic' || fail "old flags lost"
grep -- '^docker run.*--name cloudflared-new' "$T/calls" | grep -q -- ' -p ' && fail "candidate published a port"
[ "$(cat "$T/final_pub")" = "$bind:20241:20241" ] || fail "final connector missing the stable port"
[ "$(line 'docker run -d --name cloudflared-new')" -lt "$(line 'docker stop cloudflared$')" ] || fail "old stopped before the candidate ran"
[ "$(line 'docker stop cloudflared$')" -lt "$(line 'docker run -d --name cloudflared --restart')" ] || fail "final started before the old stopped"
grep -q '^docker rm -f cloudflared-new$' "$T/calls" || fail "candidate left running"

# 2. upgrade: the old connector already holds the stable port. A draft that published it on the candidate fails here.
old cloudflare/cloudflared:2026.9.0 running "$bind:20241:20241" yes
run_script >/dev/null || fail "upgrade failed while the old connector held the port"

# 3. the candidate never gets ready: the old connector must keep running.
old "$img" running none yes
if READY_CAND=0 run_script >/dev/null 2>&1; then fail "not-ready candidate exited zero"; fi
grep -q '^docker stop cloudflared$' "$T/calls" && fail "old connector stopped despite a not-ready candidate"
grep -q '^docker rm -f cloudflared-new$' "$T/calls" || fail "candidate not removed"

# 4. the final connector never gets ready: restore the old one.
old "$img" running none yes
if READY_FINAL=0 run_script >/dev/null 2>&1; then fail "not-ready final exited zero"; fi
grep -q '^docker rename cloudflared-prev cloudflared$' "$T/calls" || fail "old connector not restored"
grep -q '^docker start cloudflared$' "$T/calls" || fail "old connector not restarted"
sed -n '/^docker start cloudflared$/,$p' "$T/calls" | grep -q '^docker rm -f cloudflared-new$' || fail "candidate not removed after a verified restore"

# 4b. the restored connector never reconnects: the candidate must keep running.
old "$img" running none yes
if READY_FINAL=0 READY_RESTORED=0 run_script >/dev/null 2>&1; then fail "unverified restore exited zero"; fi
sed -n '/^docker start cloudflared$/,$p' "$T/calls" | grep -q '^docker rm -f cloudflared-new$' && fail "candidate removed while the restored connector was not ready"

# 4c. a retry after 4b: the retained candidate is the only ready connector, so it is never removed first.
# Another image: the new candidate starts beside it, and the old one goes only after the new one is ready.
KEEP_CAND=1 old "$img" running none yes
READY_FINAL=1 run_script cloudflare/cloudflared:2026.11.0 >/dev/null || fail "retry with a retained candidate failed"
first_rm=$(grep -n '^docker rm -f cloudflared-new$' "$T/calls" | head -1 | cut -d: -f1)
up_run=$(grep -n -- '^docker run.*--name cloudflared-up' "$T/calls" | head -1 | cut -d: -f1)
[ -n "$up_run" ] && [ -n "$first_rm" ] && [ "$up_run" -lt "$first_rm" ] || fail "retained candidate removed before its replacement ran"
# Same image: reuse it, with no second candidate.
READY_FINAL=0 READY_RESTORED=0 run_script >/dev/null 2>&1 || true
KEEP_CAND=1 old "$img" running none yes
run_script >/dev/null || fail "retry with a same-image retained candidate failed"
grep -q -- '^docker run.*--name cloudflared-new' "$T/calls" && fail "ready same-image candidate was replaced, not reused"

# 4d. the retry changes the metrics port: the retained candidate is probed on its own port and is kept
# until the replacement is ready.
old "$img" running none yes
READY_FINAL=0 READY_RESTORED=0 run_script >/dev/null 2>&1 || true
[ -e "$T/c_cloudflared-new" ] || fail "setup: no retained candidate"
KEEP_CAND=1 old "$img" running none yes
PORT=20242 run_script >/dev/null || fail "retry with a changed metrics port failed"
first_rm=$(grep -n '^docker rm -f cloudflared-new$' "$T/calls" | head -1 | cut -d: -f1)
up_run=$(grep -n -- '^docker run.*--name cloudflared-up' "$T/calls" | head -1 | cut -d: -f1)
[ -n "$up_run" ] && [ -n "$first_rm" ] && [ "$up_run" -lt "$first_rm" ] || fail "retained candidate removed before the changed-port replacement ran"

# 4e. a retained <name>-up from a failed upgrade is reconciled on the next apply.
old "$img" running none yes
READY_FINAL=0 READY_RESTORED=0 run_script >/dev/null 2>&1 || true
KEEP_CAND=1 old "$img" running none yes
READY_FINAL=0 READY_RESTORED=0 run_script cloudflare/cloudflared:2026.11.0 >/dev/null 2>&1 || true
[ -e "$T/c_cloudflared-up" ] || fail "setup: no retained upgrade candidate"
KEEP_CAND=1 old "$img" running none yes
run_script cloudflare/cloudflared:2026.12.0 >/dev/null || fail "retry past a retained upgrade candidate failed"
new_run=$(grep -n -- '^docker run.*--name cloudflared-new' "$T/calls" | head -1 | cut -d: -f1)
up_rm=$(grep -n '^docker rm -f cloudflared-up$' "$T/calls" | head -1 | cut -d: -f1)
[ -n "$new_run" ] && [ -n "$up_rm" ] && [ "$new_run" -lt "$up_rm" ] || fail "retained upgrade candidate removed before its replacement ran"
[ ! -e "$T/c_cloudflared-up" ] || fail "obsolete upgrade candidate left running"

# 5. converged, running and ready: change nothing.
old "$img" running none no; managed
out=$(run_script)
grep -q 'already converged' <<<"$out" || fail "did not detect convergence"
grep -q '^docker run' "$T/calls" && fail "ran a container on a converged host"

# 5b. a managed connector that answers removes a candidate retained by an earlier failed run.
echo "$img 20241" > "$T/c_cloudflared-new"; echo "$img 20241" > "$T/c_cloudflared-up"
KEEP_CAND=1 old "$img" running none no; managed
run_script >/dev/null || fail "managed no-op with retained candidates failed"
[ ! -e "$T/c_cloudflared-new" ] && [ ! -e "$T/c_cloudflared-up" ] || fail "retained candidates left beside a ready managed connector"

# 6. same configuration but stopped: start it, and say recovered, never converged.
old "$img" exited none no; managed
out=$(run_script)
grep -q 'recovered' <<<"$out" || fail "stopped connector not reported as recovered"
grep -q 'already converged' <<<"$out" && fail "a stopped connector reported as converged"
grep -q '^docker start cloudflared$' "$T/calls" || fail "stopped connector not started"

# 7. same configuration but not ready after the start: exit non-zero.
old "$img" exited none no; managed
if READY_FINAL=0 run_script >/dev/null 2>&1; then fail "a connector with no ready connection exited zero"; fi

# 7b. a changed metrics port or bind is not converged: the connector is replaced, not probed.
old "$img" running none no; managed
echo '["tunnel","--no-autoupdate","--metrics","0.0.0.0:9999","run"]' > "$T/cmd.json"
out=$(run_script) || fail "changed metrics port did not converge"
grep -q 'already converged' <<<"$out" && fail "a changed metrics port reported as converged"
grep -q '^docker run' "$T/calls" || fail "changed metrics port left the old connector"
old "$img" running none no; managed
echo '{"20241/tcp":[{"HostIp":"192.168.50.99","HostPort":"20241"}]}' > "$T/ports.json"
out=$(run_script) || fail "changed bind did not converge"
grep -q 'already converged' <<<"$out" && fail "a changed bind reported as converged"
grep -q '^docker run' "$T/calls" || fail "changed bind left the old connector"

# 8. no token anywhere.
old "$img" running none no
if run_script >/dev/null 2>&1; then fail "ran without a token"; fi
echo "ok: candidate first, upgrade past a held port, failed candidate or final keeps a connector, stopped is not converged"
