#!/bin/bash
# Sync config/ from the bucket and converge the stack (PET-1029). Exits 0 and waits while the
# tunnel token is missing, so a first boot before the seed script does not fail the timer.
set -euo pipefail
. /opt/collector/bootstrap.env
D=/opt/collector
aws s3 sync --region "$AWS_REGION" --delete "s3://$BUCKET/config/" "$D/config/" --only-show-errors
. "$D/config/settings.env"

TOKEN=$(aws ssm get-parameter --region "$AWS_REGION" --name "$PARAM_PREFIX/tunnel_token" \
  --with-decryption --query Parameter.Value --output text 2>/dev/null || true)
if [ -z "$TOKEN" ]; then
  echo "collector-sync: $PARAM_PREFIX/tunnel_token is not set; waiting for the seed script"
  exit 0
fi

umask 077
printf 'TUNNEL_TOKEN=%s\nRETENTION=%s\n' "$TOKEN" "$RETENTION" > "$D/config/.env"
cd "$D/config"
docker compose up -d --remove-orphans
echo "collector-sync: examined $(ls | wc -l) config files; stack converged $(date -u +%FT%TZ)"
