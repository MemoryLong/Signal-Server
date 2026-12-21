#!/usr/bin/env bash
set -euo pipefail

: "${S3_ACCESS_KEY:?S3_ACCESS_KEY is required}"
: "${S3_SECRET_KEY:?S3_SECRET_KEY is required}"

template=/etc/storage/config.yml.template
rendered=/run/storage/config.yml

test -r "$template"

# Keep literal & and backslash in credential values untouched during expansion.
shopt -u patsub_replacement 2>/dev/null || true

umask 077
mkdir -p /run/storage
while IFS= read -r line || [[ -n "$line" ]]; do
  line=${line//'${S3_ACCESS_KEY}'/$S3_ACCESS_KEY}
  line=${line//'${S3_SECRET_KEY}'/$S3_SECRET_KEY}
  printf '%s\n' "$line"
done < "$template" > "$rendered"

java_opts=(-Djava.awt.headless=true)
classpath='/app/classes:/app/lib/*'

java "${java_opts[@]}" -cp "$classpath" org.signal.storageservice.BigtableInit

exec java "${java_opts[@]}" -XX:MaxRAMPercentage=75 -cp "$classpath" \
  org.signal.storageservice.StorageService \
  server "$rendered"
