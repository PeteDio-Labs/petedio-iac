#!/bin/sh
# staging-site — read or change one staging site's page, inside staging-249.
#
#   staging-site list         the site names, one per line
#   staging-site shown NAME   `served` while NAME's current link points at a build, else `idle`
#   staging-site off NAME     point NAME's current link at its placeholder page
#   staging-site on NAME      forget the live build when NAME shows its placeholder, so the next sync
#                             rebuilds it. It changes nothing for a site that serves a build.
#
# /etc/staging/sites.tsv is the site list (name, tab, base directory), written by
# configure-staging.yml from ansible/playbooks/files/staging-sites.json. The node's staging-power
# command runs this with `pct exec`. A name that is not in the list is refused.
set -eu
LIST=/etc/staging/sites.tsv
cmd="${1:-}"
name="${2:-}"

base_of() { awk -F'\t' -v n="$1" '$1 == n { print $2; exit }' "$LIST"; }

case "$cmd" in
  list) cut -f1 "$LIST"; exit 0 ;;
  shown) ;;
  off) ;;
  on) ;;
  *) echo "staging-site: usage: list, shown NAME, off NAME or on NAME" >&2; exit 2 ;;
esac

base=$(base_of "$name")
[ -n "$base" ] || { echo "staging-site: '$name' is not a staging site." >&2; exit 3; }
[ -d "$base/releases/placeholder" ] || { echo "staging-site: $base has no placeholder." >&2; exit 1; }

case "$cmd" in
  shown)
    if [ "$(readlink "$base/current")" = "$base/releases/placeholder" ]; then echo idle; else echo served; fi ;;
  off)
    ln -sfn "$base/releases/placeholder" "$base/current"
    echo "staging-site: $name -> placeholder" ;;
  on)
    # The sync scripts skip a build whose id matches the record they keep (live-sha for the
    # portfolio, live-sha256 for the dashboard). A site on its placeholder keeps that record, so an
    # expired site stays idle while the box runs. Switching it on removes the record, so the next
    # sync publishes the build again.
    # A missing or dangling current link also counts as idle, so the site can rebuild.
    if [ "$(readlink "$base/current" || true)" != "$base/releases/placeholder" ] && [ -e "$base/current" ]; then
      echo "staging-site: $name on, already serving"
    else
      rm -f "$base/live-sha" "$base/live-sha256"
      echo "staging-site: $name on, live build forgotten"
    fi ;;
esac
