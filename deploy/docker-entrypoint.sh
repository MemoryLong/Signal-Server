#!/usr/bin/env bash
set -euo pipefail

: "${S3_ACCESS_KEY:?S3_ACCESS_KEY is required}"
: "${S3_SECRET_KEY:?S3_SECRET_KEY is required}"
: "${TLS_KEYSTORE_PASSWORD:?TLS_KEYSTORE_PASSWORD is required}"

template=/etc/signal/secrets-bundle.template.yml
config=/etc/signal/config.yml
rendered=/run/signal/secrets-bundle.yml

test -r "$template"
test -r "$config"

# Keep literal & and backslash in credential values untouched during expansion.
shopt -u patsub_replacement 2>/dev/null || true

umask 077
mkdir -p /run/signal
while IFS= read -r line || [[ -n "$line" ]]; do
  line=${line//'${S3_ACCESS_KEY}'/$S3_ACCESS_KEY}
  line=${line//'${S3_SECRET_KEY}'/$S3_SECRET_KEY}
  line=${line//'${TLS_KEYSTORE_PASSWORD}'/$TLS_KEYSTORE_PASSWORD}
  printf '%s\n' "$line"
done < "$template" > "$rendered"

exec java \
  -Dsecrets.bundle.filename="$rendered" \
  -Djava.awt.headless=true \
  -XX:MaxRAMPercentage=75 \
  -cp /app/signal-server.jar:/app/signal-server-tests.jar \
  org.whispersystems.textsecuregcm.WhisperServerService \
  server "$config"
