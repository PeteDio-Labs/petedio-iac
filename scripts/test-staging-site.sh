#!/bin/sh
# Tests that `staging-site off` forgets the live build, so the next sync rebuilds the site.
# Run: sh scripts/test-staging-site.sh
set -eu
here=$(cd "$(dirname "$0")/.." && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
fail=0
check() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: got '$2', want '$3'"; fail=1; fi; }
mkdir -p "$tmp/a/releases/placeholder" "$tmp/a/releases/abc" "$tmp/b/releases/placeholder" "$tmp/b/releases/def"
printf 'portfolio\t%s\nother\t%s\n' "$tmp/a" "$tmp/b" > "$tmp/sites.tsv"
sed "s#^LIST=.*#LIST=$tmp/sites.tsv#" "$here/ansible/playbooks/files/staging-site.sh" > "$tmp/staging-site"
ln -sfn "$tmp/a/releases/abc" "$tmp/a/current"; printf abc > "$tmp/a/live-sha"
ln -sfn "$tmp/b/releases/def" "$tmp/b/current"; printf def > "$tmp/b/live-sha256"
check "a served site reads served" "$(sh "$tmp/staging-site" shown portfolio)" served
sh "$tmp/staging-site" on portfolio >/dev/null
check "on leaves a served site's record alone" "$([ -e "$tmp/a/live-sha" ] && echo kept || echo gone)" kept
sh "$tmp/staging-site" off portfolio >/dev/null
check "off idles the site" "$(sh "$tmp/staging-site" shown portfolio)" idle
check "off keeps the record, so a sync leaves an expired site idle" "$([ -e "$tmp/a/live-sha" ] && echo kept || echo gone)" kept
sh "$tmp/staging-site" on portfolio >/dev/null
check "on forgets the live build of an idle site" "$([ -e "$tmp/a/live-sha" ] && echo kept || echo gone)" gone
sh "$tmp/staging-site" off other >/dev/null
sh "$tmp/staging-site" on other >/dev/null
check "on removes live-sha256 too" "$([ -e "$tmp/b/live-sha256" ] && echo kept || echo gone)" gone
rm -f "$tmp/a/current"; printf abc > "$tmp/a/live-sha"
sh "$tmp/staging-site" on portfolio >/dev/null
check "on treats a missing current link as idle" "$([ -e "$tmp/a/live-sha" ] && echo kept || echo gone)" gone
if sh "$tmp/staging-site" on nosuch >/dev/null 2>&1; then r=ran; else r=refused; fi
check "an unknown site is refused" "$r" refused
echo "examined 8 cells"
exit $fail
