#!/bin/sh
# cloudflared-converge.sh — replace the cloudflared connector on this host with one that reads its
# token from an env file and serves metrics (PET-718, PET-768). configure-cloudflared-112.yml pipes
# it into `pct exec 112 -- sh -s -- <image> <name> <bind> <port> <envfile>`.
#
# The tunnel is token-managed, so a second connector on the same tunnel is safe: Cloudflare spreads
# traffic over both. The script therefore starts the new connector FIRST, waits until it reports
# ready connections, and only then stops the old one. No public hostname loses its origin.
#
#   1. The env file: when it is missing, copy the token out of the running container's `--token`
#      argument into <envfile> (mode 0600). The token never leaves this host and is never printed.
#   2. Already converged: the image matches, the command has no `--token` and has `--metrics`, the
#      env file exists, the container runs, and /ready answers. Then change nothing. When the
#      configuration matches but the container is stopped or not ready, start it and wait for /ready.
#      It exits 1 when /ready still does not answer, so a dead tunnel never reports success.
#   3. Start the candidate <name>-new with `--env-file` and `--metrics`, keeping the old
#      `--edge-ip-version` and `--protocol` values. It publishes no host port, so it cannot collide
#      with the old connector, which may already hold <bind>:<port>. Probe its /ready by container IP.
#      When it never answers, remove it and exit 1. The old connector is untouched.
#   4. The candidate now carries the tunnel. Stop the old connector, keep it as <name>-prev, and start
#      the final <name> with <bind>:<port> published. Wait for /ready there. When it never answers,
#      remove it, restart <name>-prev, and exit 1. The candidate kept the tunnel up throughout.
#   5. Remove the candidate. At every step at least one connector is connected.
#
# Rollback after a good run: `docker rm -f <name>; docker rename <name>-prev <name>; docker start <name>`.
set -eu
image=$1
name=$2
bind=$3
port=$4
envfile=$5
tries=${READY_TRIES:-30}
nap=${READY_SLEEP:-2}
new="$name-new"
prev="$name-prev"

say() { echo "CONVERGE $*"; }

# Wait until http://<host>:<port>/ready answers 200. Returns 1 when it never does.
wait_ready() {
  i=0
  while [ "$i" -lt "$tries" ]; do
    # No pipe: this runs under a guest `sh` that may lack `pipefail`. A failed wget leaves body empty.
    body=$(wget -q -O - "http://$1:$port/ready" 2>/dev/null) || body=
    case $body in *'"status":200'*) return 0 ;; esac
    i=$((i + 1))
    sleep "$nap"
  done
  return 1
}

cur_image=$(docker inspect --format '{{.Config.Image}}' "$name")
cur_cmd=$(docker inspect --format '{{json .Config.Cmd}}' "$name")
cur_state=$(docker inspect --format '{{.State.Status}}' "$name")
cur_ports=$(docker inspect --format '{{json .HostConfig.PortBindings}}' "$name")

# The managed configuration: no --token, the requested --metrics address, and the requested
# published binding. A changed port or bind is not converged, so it replaces the connector.
managed=no
if [ "$cur_image" = "$image" ] && [ -s "$envfile" ]; then
  case $cur_cmd in *'"--token"'*) ;; *'"--metrics","0.0.0.0:'"$port"'"'*)
    case $cur_ports in *'"HostIp":"'"$bind"'","HostPort":"'"$port"'"'*) managed=yes ;; esac ;;
  esac
fi

if [ "$managed" = yes ]; then
  if [ "$cur_state" != running ]; then
    docker start "$name" >/dev/null
    say "started $name, it was $cur_state"
  fi
  if wait_ready "$bind"; then
    [ "$cur_state" = running ] && say "already converged image=$cur_image" || say "recovered image=$cur_image"
    exit 0
  fi
  say "ERROR $name matches the managed configuration but /ready does not answer on $bind:$port"
  exit 1
fi

# Value that follows a flag in the old command line. Empty when the flag is absent.
flag_value() {
  cmd_lines=$(docker inspect --format '{{range .Config.Cmd}}{{println .}}{{end}}' "$name")
  awk -v f="$1" 'p { print; exit } $0 == f { p = 1 }' <<EOF
$cmd_lines
EOF
}

if [ ! -s "$envfile" ]; then
  token=$(flag_value --token)
  if [ -z "$token" ]; then
    say "ERROR no token in $envfile and none in the running command"
    exit 1
  fi
  mkdir -p "$(dirname "$envfile")"
  (umask 077 && printf 'TUNNEL_TOKEN=%s\n' "$token" > "$envfile")
  chmod 600 "$envfile"
  say "wrote $envfile (mode 0600, token not printed)"
fi
[ -s "$envfile" ] || { say "ERROR $envfile is empty"; exit 1; }

edge=$(flag_value --edge-ip-version)
proto=$(flag_value --protocol)
set -- tunnel --no-autoupdate --metrics "0.0.0.0:$port"
[ -z "$edge" ] || set -- "$@" --edge-ip-version "$edge"
[ -z "$proto" ] || set -- "$@" --protocol "$proto"
set -- "$@" run

# Candidate: no published port, probed by its bridge address. A candidate retained by an earlier failed
# run may be the only ready connector, so it is never removed before another connector is ready:
#   - same image and ready: reuse it;
#   - not ready: nothing to protect, replace it;
#   - ready on another image: start the new one beside it as <name>-up and remove the old candidate after.
cand=$new
if docker inspect --format '{{.Config.Image}}' "$new" >/dev/null 2>&1; then
  keep_ip=$(docker inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$new")
  keep_image=$(docker inspect --format '{{.Config.Image}}' "$new")
  if [ -n "$keep_ip" ] && wait_ready "$keep_ip"; then
    if [ "$keep_image" = "$image" ]; then
      reuse=yes
    else
      cand="$name-up"
      docker rm -f "$cand" >/dev/null 2>&1 || true
    fi
  else
    docker rm -f "$new" >/dev/null 2>&1 || true
  fi
fi
if [ "${reuse:-no}" = yes ]; then
  say "reusing the retained ready candidate $new image=$image"
else
  docker run -d --name "$cand" --restart unless-stopped --env-file "$envfile" "$image" "$@" >/dev/null
  say "started $cand image=$image edge=${edge:-default} protocol=${proto:-default}"
fi
cand_ip=$(docker inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$cand")
if [ -z "$cand_ip" ] || ! wait_ready "$cand_ip"; then
  docker rm -f "$cand" >/dev/null 2>&1 || true
  say "ERROR $cand reported no ready connection after $tries tries; old connector left running"
  exit 1
fi
say "$cand ready"
# The new candidate is ready, so a retained one on another image is no longer needed.
[ "$cand" = "$new" ] || docker rm -f "$new" >/dev/null 2>&1 || true

# Hand over: the candidate carries the tunnel while the final connector takes the stable port.
docker stop "$name" >/dev/null
docker rm -f "$prev" >/dev/null 2>&1 || true
docker rename "$name" "$prev"
if ! docker run -d --name "$name" --restart unless-stopped --env-file "$envfile" -p "$bind:$port:$port" "$image" "$@" >/dev/null ||
  ! wait_ready "$bind"; then
  docker rm -f "$name" >/dev/null 2>&1 || true
  docker rename "$prev" "$name"
  docker start "$name" >/dev/null
  # `docker start` does not wait for the edge connection. Keep the candidate, the only connector
  # confirmed ready, until the restored one answers /ready on its own address.
  restored_ip=$(docker inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$name")
  if [ -n "$restored_ip" ] && wait_ready "$restored_ip"; then
    docker rm -f "$cand" >/dev/null 2>&1 || true
    say "ERROR the final connector did not become ready on $bind:$port; restored the old connector"
  else
    say "ERROR the final connector did not become ready and the restored connector is not ready; $cand left running"
  fi
  exit 1
fi
docker rm -f "$cand" >/dev/null
say "done image=$image old=$prev metrics=$bind:$port"
