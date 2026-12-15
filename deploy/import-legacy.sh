#!/usr/bin/env bash
# One-time cutover, on redstar as developer, after the release image is loaded.
set -Eeuo pipefail
umask 077

release=$(cd -- "$(dirname -- "$0")" && pwd)
root=${1:?usage: import-legacy.sh ROOT IMAGE [prepare]}
image=${2:?usage: import-legacy.sh ROOT IMAGE [prepare]}
legacy="$HOME/reelbot-runtime"
legacy_env="$HOME/reelbot/.env"
pgbin="$legacy/sys/usr/lib/postgresql/16/bin"
export DOCKER_HOST=${DOCKER_HOST:-unix:///run/user/$(id -u)/docker.sock}

compose() {
    REELBOT_IMAGE="$image" docker compose --project-directory "$root" \
        --env-file "$root/compose.env" -f "$release/compose.yml" "$@"
}

if [[ -e "$root/data-ready" || -e "$root/current" ]]; then
    echo "Перенос уже выполнен; копировать старые данные поверх активных нельзя." >&2
    exit 1
fi
systemctl --user is-active -q reelbot-bot.service
test -r "$legacy_env"
test -x "$pgbin/pg_dump"
test -x "$pgbin/psql"
docker image inspect "$image" >/dev/null

mkdir -p "$root/backups"
exec 8>"$root/import.lock"
flock -n 8

# Parse the old dotenv without exporting it or putting credentials in command lines.
if [[ ! -e "$root/app.env" ]]; then
    "$legacy/venv/bin/python" - "$legacy_env" "$root/app.env" <<'PY'
from pathlib import Path
import sys

from dotenv import dotenv_values

source, target = map(Path, sys.argv[1:])
values = dotenv_values(source, interpolate=False)
lines = []
for key, value in values.items():
    if value is None:
        continue
    if "\n" in value or "\r" in value:
        raise SystemExit(f"{key}: a multiline value needs an explicit Compose secret")
    lines.append(f"{key}={value}\n")
temporary = target.with_suffix(".pending")
temporary.write_text("".join(lines))
temporary.replace(target)
PY
fi
if [[ ! -e "$root/compose.env" ]]; then
    printf 'POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 32)" > "$root/compose.env"
fi
compose config --quiet
compose pull postgres redis
compose up -d --wait --wait-timeout 90 postgres

copy_volume() {
    local source=$1 volume=$2 owner=$3 helper=$4
    [[ -d "$source" ]] || return 0
    docker run --rm --user 0:0 --entrypoint sh \
        --mount "type=bind,src=$source,dst=/source,readonly" \
        --mount "type=volume,src=reelbot_$volume,dst=/destination" "$helper" -euc '
            cp -a /source/. /destination/
            chown -hR "$1" /destination
        ' sh "$owner"
}

# HF cache can be preloaded while production is still serving users.
if [[ ! -e "$root/models-copied" ]]; then
    copy_volume "$legacy/hf" models 10001:10001 "$image"
    touch "$root/models-copied"
fi
if [[ ${3:-} == prepare ]]; then
    echo "Готово к переключению: старый бот продолжает работать."
    exit 0
fi

# Refuse to import into Redis if any Compose rollout has already used it.
if [[ -n "$(compose ps --all --quiet redis)" ]]; then
    echo "Compose Redis уже создан; нужен просмотр предыдущей попытки переноса." >&2
    exit 1
fi
if [[ -n "$(compose exec -T postgres psql -XAt -U reelbot -d reelbot -c "SELECT to_regclass('public.users')")" ]]; then
    echo "В целевом PostgreSQL уже есть данные; не перезаписываю." >&2
    exit 1
fi

export LD_LIBRARY_PATH="$legacy/sys/usr/lib/x86_64-linux-gnu"
legacy_redis=("$legacy/sys/usr/bin/redis-cli" -h 127.0.0.1 -p 6390)
wait_for_jobs() {
    local deadline=$((SECONDS + 1200)) busy
    while :; do
        busy=$("${legacy_redis[@]}" --scan --pattern 'reelbot:alive:*')
        [[ -n "$busy" ]] || return 0
        if (( SECONDS >= deadline )); then
            echo "Воркер ещё монтирует; перенос остановлен." >&2
            return 1
        fi
        sleep 5
    done
}

legacy_db() {
    "$legacy/venv/bin/python" - "$legacy_env" "$pgbin/$1" "${@:2}" <<'PY'
import os
import sys
from urllib.parse import unquote, urlsplit

from dotenv import dotenv_values

env_path, program, *args = sys.argv[1:]
dsn = urlsplit(dotenv_values(env_path)["POSTGRES_DSN"])
environment = {**os.environ, "PGPASSWORD": unquote(dsn.password or "")}
os.execve(
    program,
    [program, "--no-password", "--host", dsn.hostname or "127.0.0.1",
     "--port", str(dsn.port or 5432), "--username", unquote(dsn.username or ""),
     "--dbname", unquote(dsn.path.lstrip("/")), *args],
    environment,
)
PY
}

restart_legacy() {
    local status=$?
    trap - ERR
    compose stop redis || true
    systemctl --user start reelbot-postgres reelbot-redis reelbot-tunnel \
        reelbot-worker reelbot-janitor reelbot-bot || true
    echo "Перенос до запуска Compose-приложения не прошёл; старый запуск восстановлен." >&2
    exit "$status"
}

wait_for_jobs
trap restart_legacy ERR
systemctl --user stop reelbot-bot reelbot-janitor
wait_for_jobs
systemctl --user stop reelbot-worker

counts='SELECT (SELECT count(*) FROM users), (SELECT count(*) FROM jobs), (SELECT count(*) FROM payments)'
before=$(legacy_db psql -XAt -v ON_ERROR_STOP=1 -c "$counts")
backup=$(mktemp "$root/backups/legacy-postgres-XXXXXX.dump")
legacy_db pg_dump -Fc --no-owner --no-acl > "$backup"
test -s "$backup"
queue_before=$("${legacy_redis[@]}" ZCARD arq:queue:cpu)
systemctl --user stop reelbot-redis reelbot-postgres
unset LD_LIBRARY_PATH

copy_volume "$legacy/storage" storage 10001:10001 "$image"
copy_volume "$legacy/work" work 10001:10001 "$image"
redis_image=$(compose config --format json | python3 -c 'import json, sys; print(json.load(sys.stdin)["services"]["redis"]["image"])')
redis_owner=$(docker run --rm --entrypoint sh "$redis_image" -c 'echo "$(id -u redis):$(id -g redis)"')
copy_volume "$legacy/redis" redisdata "$redis_owner" "$redis_image"

compose exec -T postgres pg_restore --exit-on-error --no-owner --no-acl -U reelbot -d reelbot < "$backup"
after=$(compose exec -T postgres psql -XAt -v ON_ERROR_STOP=1 -U reelbot -d reelbot -c "$counts")
[[ "$before" == "$after" ]]
compose up -d --wait --wait-timeout 90 redis
queue_after=$(compose exec -T redis redis-cli ZCARD arq:queue:cpu)
[[ "$queue_before" == "$queue_after" ]]
printf 'Проверено: пользователи|задачи|платежи %s; очередь монтажа %s\n' "$after" "$queue_after"

# No more automatic fallback to old data: workers may now write to the new database.
trap - ERR
touch "$root/data-ready"
"$release/deploy.sh" "$root" "$image"
compose exec -T bot python - <<'PY'
import time
from pathlib import Path
from urllib.request import urlopen

from src.core.config import settings
from src.webapp.tunnel import read_url

for attempt in range(12):
    url = settings.webapp_url or read_url(Path(settings.webapp_tunnel_file))
    if url.startswith("https://"):
        try:
            with urlopen(url, timeout=5) as response:
                if response.status == 200:
                    break
        except OSError:
            pass
    time.sleep(5)
else:
    raise SystemExit("Compose запущен, но публичный HTTPS Mini App не отвечает")
print("Публичный Mini App отвечает HTTP 200")
PY

units=(reelbot-bot reelbot-worker reelbot-janitor reelbot-migrate reelbot-redis reelbot-postgres reelbot-tunnel)
systemctl --user disable --now "${units[@]}"
archive=$(mktemp -d "$root/backups/legacy-units-XXXXXX")
for unit in "${units[@]}"; do
    for path in "$HOME/.config/systemd/user/$unit.service" "$HOME/.config/systemd/user/$unit.service.d"; do
        if [[ -e "$path" || -L "$path" ]]; then mv -- "$path" "$archive/"; fi
    done
done
systemctl --user daemon-reload
if [[ -e "$root/import-approved" ]]; then unlink "$root/import-approved"; fi
