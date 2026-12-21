#!/bin/sh
# staging-site — read or change one staging site's page, inside staging-249.
#
#   staging-site list         the site names, one per line
#   staging-site shown NAME   `served` while NAME's current link points at a build, else `idle`
#   staging-site off NAME     point NAME's current link at its placeholder page, and forget the live
#                             build, so the next sync rebuilds it instead of reporting `unchanged`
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
  *) echo "staging-site: usage: list, shown NAME or off NAME" >&2; exit 2 ;;
esac

base=$(base_of "$name")
[ -n "$base" ] || { echo "staging-site: '$name' is not a staging site." >&2; exit 3; }
[ -d "$base/releases/placeholder" ] || { echo "staging-site: $base has no placeholder." >&2; exit 1; }

case "$cmd" in
  shown)
    if [ "$(readlink "$base/current")" = "$base/releases/placeholder" ]; then echo idle; else echo served; fi ;;
  off)
    ln -sfn "$base/releases/placeholder" "$base/current"
    # The sync scripts skip a build whose id matches this record. Remove it, or a site that went
    # back to its placeholder stays there until the next push (live-sha: portfolio; live-sha256: dashboard).
    rm -f "$base/live-sha" "$base/live-sha256"
    echo "staging-site: $name -> placeholder" ;;
esac
