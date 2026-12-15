#!/usr/bin/env bash
set -euo pipefail
image=${1:?usage: smoke.sh IMAGE}
manifest=$(cd -- "$(dirname -- "$0")" && pwd)/compose.yml
scratch=$(mktemp -d)
project="reelbot-smoke-$(basename "$scratch" | tr '[:upper:]' '[:lower:]' | tr -cd '[:alnum:]')"
export REELBOT_IMAGE="$image"
export POSTGRES_PASSWORD=compose-smoke-only
touch "$scratch/app.env"

compose() {
    docker compose -p "$project" --project-directory "$scratch" -f "$manifest" "$@"
}

cleanup() {
    local status=$?
    if (( status != 0 )); then
        compose ps --all >&2 || true
    fi
    compose down --volumes --remove-orphans >/dev/null 2>&1 || true
    unlink "$scratch/app.env"
    rmdir "$scratch"
}
trap cleanup EXIT

compose config --quiet
compose up -d --wait --wait-timeout 90 postgres redis
compose run --rm --no-deps migrate
compose run --rm --no-deps bot sh -euc '
    test "$(id -u)" = 10001
    touch /data/storage/.smoke /data/work/.smoke
    python -c "import av, skia; from src.webapp.server import start_server"
    /opt/align/bin/python -c "import torch, torchaudio, transformers"
    node render/render.mjs --ensure-browser
    node render/render.mjs --bundle
    cloudflared --version
'
# The janitor starts against the real Redis and migrated PostgreSQL, without a token.
compose up -d --wait --wait-timeout 90 --no-deps janitor
