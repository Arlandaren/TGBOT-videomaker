#!/usr/bin/env bash
# Run as the owner of the production Docker daemon.
set -Eeuo pipefail
umask 077

root=${1:?usage: deploy.sh ROOT IMAGE [GHCR_USER]}
image=${2:?usage: deploy.sh ROOT IMAGE [GHCR_USER]}
release=$(cd -- "$(dirname -- "$0")" && pwd)
export DOCKER_HOST=${DOCKER_HOST:-unix:///run/user/$(id -u)/docker.sock}

exec 9>"$root/deploy.lock"
flock -w 2400 9

compose() {
    REELBOT_IMAGE="$image" docker compose --project-directory "$root" \
        --env-file "$root/compose.env" -f "$release/compose.yml" "$@"
}

if [[ -n ${3:-} ]]; then
    # The Actions token is streamed to stdin and discarded with this temp config.
    registry_config=$(mktemp -d)
    (
        export DOCKER_CONFIG="$registry_config"
        trap 'docker logout ghcr.io >/dev/null 2>&1 || true; [[ ! -f "$DOCKER_CONFIG/config.json" ]] || unlink "$DOCKER_CONFIG/config.json"; rmdir "$DOCKER_CONFIG" 2>/dev/null || true' EXIT
        docker login ghcr.io --username "$3" --password-stdin
        docker pull "$image"
    )
fi
docker image inspect "$image" >/dev/null

if [[ ! -f "$root/data-ready" ]]; then
    candidate=$(cd -- "$release"; sha256sum compose.yml deploy.sh import-legacy.sh | sha256sum | cut -d' ' -f1)
    if [[ ! -r "$root/import-approved" || "$candidate" != "$(<"$root/import-approved")" ]]; then
        echo "Образ скачан; для первого переноса нужен подготовленный сервер и согласованный комплект скриптов." >&2
        exit 1
    fi
    exec 9>&-
    exec bash "$release/import-legacy.sh" "$root" "$image"
fi
if systemctl --user is-active -q reelbot-bot.service; then
    echo "Старый бот ещё активен. Не запускаю второй экземпляр с тем же токеном." >&2
    exit 1
fi
compose config --quiet

previous=
if [[ -L "$root/current" ]]; then
    previous=$(readlink -f -- "$root/current")
fi

schema_version() {
    compose exec -T postgres psql -XAt -v ON_ERROR_STOP=1 -U reelbot -d reelbot \
        -c "SELECT COALESCE(string_agg(version_num, ',' ORDER BY version_num), '') FROM alembic_version"
}

start_apps() {
    local target=$1
    (
        trap - ERR
        release="$target"
        image=$(<"$target/image")
        compose up --detach --wait --wait-timeout 250 --no-deps --pull never worker janitor || exit
        compose up --detach --wait --wait-timeout 150 --no-deps --pull never bot
    )
}

recover() {
    local status=$?
    trap - ERR
    compose ps --all || true
    if [[ -n "$previous" ]] && [[ "$(schema_version || printf failed)" == "$schema_before" ]]; then
        echo "Выкладка не прошла; возвращаю предыдущий образ без отката данных." >&2
        start_apps "$previous" || echo "Автоматический возврат не прошёл." >&2
    elif [[ -n "$previous" ]]; then
        echo "Версия схемы изменилась: предыдущий образ автоматически не запускаю." >&2
    fi
    exit "$status"
}

# The shared Nginx serves a configured HTTPS address without cloudflared.
webapp_url=$(compose config --format json | python3 -c '
import json, sys
print((json.load(sys.stdin)["services"]["bot"]["environment"].get("WEBAPP_URL") or "").strip())
')
if [[ -n "$webapp_url" ]]; then
    compose up --detach --wait --wait-timeout 100 --no-recreate postgres redis
else
    compose up --detach --wait --wait-timeout 100 --no-recreate postgres redis tunnel
fi
printf '%s\n' "$image" > "$release/image"

schema_before=
if [[ -n "$previous" ]]; then
    schema_before=$(schema_version)
    trap recover ERR
    # SIGTERM drains the worker; Telegram keeps accepting jobs while it finishes.
    compose stop worker
    compose stop bot janitor
    mkdir -p "$root/backups"
    backup=$(mktemp "$root/backups/postgres-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX.dump")
    compose exec -T postgres pg_dump -Fc --no-owner --no-acl -U reelbot -d reelbot > "$backup"
    test -s "$backup"
fi
trap recover ERR

compose run --rm --no-deps --pull never migrate
start_apps "$release"
if [[ -s "$root/admin.env" ]]; then
    check_admin_config=$(cat <<'PYTHON'
import json, sys
from src.core.config import settings

expected = json.loads(sys.stdin.read().strip().removeprefix("ADDITIONAL_ADMIN_IDS="))
if settings.additional_admin_ids != expected or not set(expected).issubset(settings.admin_ids):
    sys.exit("Дополнительный список админов не загрузился.")
print(f"Дополнительный список админов загружен: {len(set(expected))}.")
PYTHON
    )
    compose exec -T bot python -c "$check_admin_config" < "$root/admin.env"
fi
trap - ERR

if [[ -n "$previous" && "$previous" != "$release" ]]; then
    ln -sfn "$previous" "$root/previous"
fi
ln -sfn "$release" "$root/current.next"
mv -Tf "$root/current.next" "$root/current"
compose ps
