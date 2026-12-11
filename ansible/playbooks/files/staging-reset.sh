#!/bin/sh
# staging-reset — put every staging site back on its placeholder page (PET-942).
#
# Run inside staging-249 by `pct exec`, from the node's staging-power command, when the work on a
# staging branch is merged into main. The next staging push publishes a fresh build, so the box
# never serves a merged build again. It changes the `current` links and nothing else. The site
# list is /etc/staging/sites.tsv.
set -eu
for name in $(/usr/local/sbin/staging-site list); do
  /usr/local/sbin/staging-site off "$name"
done
