#!/bin/sh
# villain-strike: the one step of a Lab Villains strike that changes anything, run on the node.
#
#   villain-strike [--check] <run-id> <deadman-minutes> <universe> <vmid:fault>...
#
# <universe> is the comma-separated VMIDs of the villain's whole group. Each <vmid:fault> is a
# victim, and its fault is stop, restart, kill-service, leave-down, broken-apt, slow-apt, hold-lock,
# cpu-burn, mem-squeeze, mem-exhaust or disk-fill.
#
# Under one kernel lock (flock on /run/lab-villains.lock), it proves every decoy in the universe
# is a decoy (hostname and every NIC on vmbr66), runs, and has sshd active, proves no dead-man
# timer is armed, arms a dead-man per victim, strikes, and logs. villain-undo takes the same lock,
# so an undo never interleaves with a check, an arm or a strike. The kernel drops the lock when
# this process exits, however it exits, so no lock is ever left behind.
#
# --check runs the same reads under the lock and changes nothing. Every refusal exits 1 or 2.
set -eu
LOCK=/run/lab-villains.lock
LOG=/var/log/villain.log
UNDO=/usr/local/sbin/villain-undo
# disk-fill writes into the decoy's own disk image, which lives on the node's root disk. The image
# caps the fill at its size; this floor keeps the node itself well clear of full (Pedro picked the
# cap over moving the decoys, 2026-12-15).
STORE=/var/lib/vz
FLOOR_GB=20
MAX_DISK_GB=2

refuse() { echo "villain-strike: REFUSED: $*" >&2; exit 2; }
digits() { case "$1" in ''|*[!0-9]*) return 1 ;; esac; }

check=0
if [ "${1:-}" = "--check" ]; then check=1; shift; fi
[ $# -ge 4 ] || refuse "usage: villain-strike [--check] <run-id> <deadman-minutes> <universe> <vmid:fault>..."
run_id=$1; deadman=$2; universe=$3; shift 3
case "$run_id" in *[!A-Za-z0-9_-]*|'') refuse "run id must be letters, digits, - or _" ;; esac
digits "$deadman" || refuse "deadman minutes must be digits"

fence() {
  conf=$(pct config "$1") || refuse "pct config $1 failed"
  printf '%s\n' "$conf" | grep -Eq "^hostname: decoy-(dc|marvel)-$1\$" || refuse "$1 is not a decoy"
  printf '%s\n' "$conf" | grep -Eq '^net[0-9]+:' || refuse "$1 has no NIC"
  if printf '%s\n' "$conf" | grep -E '^net[0-9]+:' | grep -Evq 'bridge=vmbr66(,|$)'; then
    refuse "$1 has a NIC off vmbr66"
  fi
}

exec 9>"$LOCK"
flock -w 10 9 || refuse "another strike or undo holds $LOCK"

# Every decoy in the universe: a decoy, running, sshd active. So Thanos' cap of half holds across
# runs, and Joker never hits a decoy that is already down.
oldifs=$IFS; IFS=,
for v in $universe; do
  IFS=$oldifs
  digits "$v" || refuse "universe member $v is not digits"
  fence "$v"
  pct status "$v" | grep -q 'status: running' || refuse "decoy $v is not running; run the undo first"
  pct exec "$v" -- systemctl is-active --quiet ssh || refuse "decoy $v has sshd inactive; run the undo first"
done
IFS=$oldifs

# A failed read is a refusal, never "no timer armed".
timers=$(systemctl list-units --all --plain --no-legend 'villain-deadman-*.timer') \
  || refuse "could not read the dead-man timers"
if printf '%s\n' "$timers" | grep -q ' active '; then
  refuse "a dead-man timer is armed, so a strike is in flight"
fi

for pair in "$@"; do
  v=${pair%%:*}; f=${pair#*:}
  digits "$v" || refuse "victim $v is not digits"
  case ",$universe," in *",$v,"*) ;; *) refuse "victim $v is not in the universe" ;; esac
  case "$f" in
    stop|restart|kill-service|leave-down|broken-apt|slow-apt|hold-lock|cpu-burn|mem-squeeze|mem-exhaust|disk-fill) ;;
    *) refuse "fault $f is unknown" ;;
  esac
  if [ "$f" = disk-fill ]; then
    # The cap: the victim's root disk is one image of at most MAX_DISK_GB, and it has no other mount.
    conf=$(pct config "$v") || refuse "pct config $v failed"
    size=$(printf '%s\n' "$conf" | sed -n "s/^rootfs: local:$v\/vm-$v-disk-[0-9]*\.raw,.*size=\([0-9]*\)G.*/\1/p")
    digits "$size" || refuse "decoy $v's root disk is not a raw image on local with a size in G"
    [ "$size" -le "$MAX_DISK_GB" ] || refuse "decoy $v's root disk is ${size}G, over the ${MAX_DISK_GB}G cap"
    if printf '%s\n' "$conf" | grep -Eq '^mp[0-9]+:'; then refuse "decoy $v has a mount point; disk-fill would reach it"; fi
    # Bytes, not -BG: df rounds a fraction of a GiB up, which would pass a node just short of the floor.
    free=$(df --output=avail -B1 "$STORE" | tail -1 | tr -dc '0-9')
    digits "$free" || refuse "could not read free space on $STORE"
    need=$(( (FLOOR_GB + size) * 1073741824 ))
    [ "$free" -ge "$need" ] || refuse "$STORE has $((free / 1073741824))G free (rounded down); disk-fill needs $((FLOOR_GB + size))G"
  fi
done

if [ "$check" = 1 ]; then
  echo "villain-strike: check ok: universe $universe up, no dead-man armed, victims $*; nothing changed"
  exit 0
fi

# The play undoes the victims only when it sees this line, so a refusal above never undoes a decoy
# that another strike holds down.
echo "villain-strike: arming $*"
for pair in "$@"; do
  v=${pair%%:*}
  systemctl reset-failed "villain-deadman-$v.service" "villain-deadman-$v.timer" 2>/dev/null || true
  systemd-run --collect --unit="villain-deadman-$v" --on-active="${deadman}m" \
    --description="Lab Villains dead-man: undo decoy $v" "$UNDO" "$v" >/dev/null
done

now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
for pair in "$@"; do
  v=${pair%%:*}; f=${pair#*:}
  case "$f" in
    stop|leave-down) pct stop "$v" ;;
    broken-apt)
      pct exec "$v" -- sh -c 'printf "%s\n" "APT::Update::Pre-Invoke { \"false\"; };" "DPkg::Pre-Invoke { \"false\"; };" > /etc/apt/apt.conf.d/99villain' ;;
    slow-apt)
      pct exec "$v" -- sh -c 'printf "%s\n" "Acquire::http::Proxy \"http://192.0.2.1:3128\";" "Acquire::https::Proxy \"http://192.0.2.1:3128\";" "Acquire::http::Timeout \"600\";" > /etc/apt/apt.conf.d/99villain' ;;
    hold-lock)
      # apt and dpkg lock with fcntl record locks, which a flock lock never blocks. perl takes the
      # same kind of lock, writes its pid once it holds it, and sleeps. The step fails when the
      # pid file never appears, so a strike never reports a lock it does not hold.
      pct exec "$v" -- sh -c 'rm -f "$2"; nohup perl -e "$0" "$1" "$2" >/dev/null 2>&1 & i=0; while [ "$i" -lt 10 ]; do [ -s "$2" ] && exit 0; i=$((i+1)); sleep 1; done; exit 1' \
        'use Fcntl; open(my $fh, ">>", $ARGV[0]) or die "open: $!"; my $s = pack("s s x4 q q l x4", F_WRLCK, 0, 0, 0, 0); fcntl($fh, F_SETLK, $s) or die "lock: $!"; open(my $p, ">", $ARGV[1]) or die; print $p $$; close $p; sleep 1200;' \
        /var/lib/dpkg/lock-frontend /run/villain-hold.pid ;;
    restart) pct reboot "$v" ;;
    # Bane and Ultron (round 2). Each load runs as one process group named villain-load, so the
    # undo can find it by name and end it. The container's limits cap the harm: 1 core and 256 MiB,
    # no swap. The step fails when the load is not running a second later. Each body ends in `:` so no
    # shell tail-execs its last command and the leader keeps the villain-load name. The perl sizes
    # are computed at run time: a constant `x` expression folds at compile time and the copy doubles
    # it. mem-exhaust waits 20 s between OOM kills, so the node's kernel log gets about 15 cgroup
    # OOM reports per 5-minute hold, not 100.
    cpu-burn|mem-squeeze|mem-exhaust)
      case "$f" in
        cpu-burn) body='while :; do :; done; :' ;;
        mem-squeeze) body='perl -e "\$n = 200*1024*1024; \$x = q(x) x \$n; sleep 1200"; :' ;;
        mem-exhaust) body='while :; do perl -e "\$n = 400*1024*1024; \$x = q(x) x \$n; sleep 1200"; sleep 20; done; :' ;;
      esac
      pct exec "$v" -- sh -c 'rm -f /run/villain-load.pid; setsid sh -c "$0" villain-load </dev/null >/dev/null 2>&1 & echo $! > /run/villain-load.pid; sleep 1; p=$(cat /run/villain-load.pid); kill -0 "$p"' "$body" ;;
    disk-fill)
      pct exec "$v" -- sh -c 'a=$(df --output=avail -B1 / | tail -1); fallocate -l "$a" /var/villain-fill 2>/dev/null || dd if=/dev/zero of=/var/villain-fill bs=1M 2>/dev/null; [ -s /var/villain-fill ]' ;;
    # The decoys' Debian template socket-activates sshd: stopping ssh.service alone leaves
    # ssh.socket on port 22, and the next connection starts sshd again, so Kuma never sees it
    # (first Joker strike, 2026-12-15). Stop the socket first, then the service.
    kill-service) pct exec "$v" -- systemctl stop ssh.socket ssh ;;
  esac
  echo "$now $run_id $v $f" >> "$LOG"
done
echo "villain-strike: struck at $now: $*"
