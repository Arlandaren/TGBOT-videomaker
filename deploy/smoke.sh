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
    python -c "from src.bot.notify import ensure_state; ensure_state()"
    /opt/align/bin/python -c "import torch, torchaudio, transformers"
    node render/render.mjs --ensure-browser
    node render/render.mjs --bundle
    cd render
    node --input-type=module -e '\''
        import { openBrowser } from "@remotion/renderer";
        process.chdir("/app");
        const browser = await openBrowser("chrome");
        await browser.close({silent: true});
    '\''
    ffmpeg -loglevel error -f lavfi -i color=s=64x64:r=10 -t 0.2 -pix_fmt yuv420p -c:v libx264 /tmp/smoke.mp4
    ffprobe -v error -show_streams /tmp/smoke.mp4 >/dev/null
    cloudflared --version
'
# A fresh bot container must be able to read the previous one's group binding.
compose run --rm --no-deps bot python -c 'from src.bot.notify import DEFAULT_CHAT_ID, load_state; state = load_state(); assert state is not None and state.chat_id == DEFAULT_CHAT_ID'
# The janitor starts against the real Redis and migrated PostgreSQL, without a token.
compose up -d --wait --wait-timeout 90 --no-deps janitor
