#!/usr/bin/env bash
# Обновление бота на сервере без sudo и Docker (systemd --user).
#
#   deploy/update.sh               # хост `redstar` из ~/.ssh/config
#   DEPLOY_HOST=user@host deploy/update.sh
#
# Код → миграции → перезапуск. Postgres и Redis не трогаются. Туннель Mini App
# тоже: его адрес живёт, пока жива служба, и перезапуск убил бы приложение,
# открытое у пользователей. Он перезапускается, только если поменялся сам файл
# службы; правки src/webapp/tunnel.py применяются руками:
#   ssh <хост> systemctl --user restart reelbot-tunnel
# Новые Python- или npm-зависимости ставятся сами, если поменялись
# pyproject.toml или render/package-lock.json.
#
# Второй воркер (другой сервер, та же очередь — deploy/README.md):
#   DEPLOY_ROLE=worker DEPLOY_HOST=orange deploy/update.sh
# Туда едет тот же код и `.env` главного сервера (DEPLOY_MAIN, по умолчанию
# redstar), а из служб — только воркер и его туннель: ни бота, ни базы, ни
# миграций там нет. Выкладывать ПОСЛЕ главного: воркер сверяет свой коммит с
# тем, что главный сервер объявил в Redis, и на чужом коммите не стартует.
set -euo pipefail
HOST="${DEPLOY_HOST:-redstar}"
ROLE="${DEPLOY_ROLE:-main}"
MAIN="${DEPLOY_MAIN:-redstar}"
cd "$(dirname "$0")/.."

# Отметка о том, ЧТО именно выложено. Сегодня (3 ноября 2026) полдня
# ушло на выяснение, доехал ли код: службы живы, а на сервере лежал
# прошлый коммит. Проверять приходилось по содержимому файлов. Теперь
# ответ лежит рядом: `ssh <хост> cat reelbot/.deployed`.
#
# Грязное дерево помечается отдельно: rsync везёт рабочие файлы, а не
# коммит, и «выложен 9cb0c6c» без этой пометки было бы неправдой.
# Ролик, который монтируется на этом сервере, выкладка не обрывает: ждёт его
# конца и только потом трогает код. 08.12.2026 пуш посреди монтажа оборвал
# ролик на 8-й минуте, и он начался заново — человек ждал 27 минут вместо десяти.
# Ждём ДО rsync, а не перед перезапуском: воркер подгружает модули по ходу
# ролика, и новый код под старым процессом дал бы смесь версий.
#
# Занят ли воркер, видно по пульсу задачи в Redis: его значение — имя сервера
# (`worker.tasks.HOST`). Дольше DEPLOY_WAIT секунд не ждём: выкладка идёт как
# раньше, ролик начнётся заново. DEPLOY_WAIT=0 — не ждать совсем. Сбой самой
# проверки выкладку не держит. Ролик, взятый в те секунды, пока едет код,
# по-прежнему оборвётся — это окно не закрыто.
WAIT="${DEPLOY_WAIT:-1200}"
ssh "$HOST" "WAIT='$WAIT' bash -s" <<'REMOTE' || echo "⚠ занятость воркера не проверена — выкладываю как есть"
set -uo pipefail
R=~/reelbot-runtime
cd ~/reelbot 2>/dev/null || exit 0
[ -x "$R/venv/bin/python" ] || exit 0
systemctl --user is-active -q reelbot-worker || exit 0
"$R/venv/bin/python" - <<'PY'
import os
import socket
import time

import redis

from src.core.config import settings

limit = float(os.environ.get("WAIT") or 0)
me = socket.gethostname()
client = redis.Redis.from_url(
    settings.redis_url, socket_timeout=10, socket_connect_timeout=10, decode_responses=True
)
started = time.monotonic()
said = False
while True:
    try:
        mine = [key for key in client.scan_iter("reelbot:alive:*") if client.get(key) == me]
    except redis.RedisError as e:
        print(f"⚠ очередь не отвечает ({e}) — выкладываю, не дожидаясь")
        break
    if not mine:
        if said:
            print(f"ролик доделан, ждал {time.monotonic() - started:.0f} с")
        break
    if time.monotonic() - started >= limit:
        print(f"⚠ на {me} всё ещё монтируется ролик, ждал {limit:.0f} с — выкладываю, он начнётся заново")
        break
    if not said:
        print(f"→ на {me} монтируется ролик — жду конца (до {limit / 60:.0f} мин)", flush=True)
        said = True
    time.sleep(15)
PY
REMOTE

SHA=$(git rev-parse --short HEAD 2>/dev/null || echo "без-git")
[ -n "$(git status --porcelain 2>/dev/null)" ] && SHA="$SHA+несохранённые-правки"
STAMP="$SHA $(date -Is) $(whoami)@$(hostname)"

rsync -az --delete --itemize-changes \
  --exclude '.git/' --exclude '.venv/' --exclude 'data/' --exclude 'logs/' \
  --exclude 'samples/' --exclude '.kilo/' --exclude '.claude/' --exclude '.playwright-mcp/' \
  --exclude '.pytest_cache/' --exclude '.ruff_cache/' --exclude '.remotion/' \
  --exclude '__pycache__/' --exclude 'render/node_modules/' --exclude 'render/.cache/' \
  --exclude '*.mp4' --exclude '*.mov' --exclude '*.wav' \
  --exclude '.env' --exclude '.env.docker' --exclude 'deploy/.env' \
  ./ "$HOST:reelbot/" > /tmp/reelbot-rsync.log
# Отдельно от rsync: в одном конвейере с `|| true` его провал терялся, и службы
# перезапускались на старом коде под видом успешной выкладки.
grep -E 'pyproject|package-lock|\.py$|\.tsx?$|\.mjs$|\.css$|\.js$|\.html$' /tmp/reelbot-rsync.log | head -30 || true

if [ "$ROLE" = worker ]; then
  # Настройки — одни на оба сервера: правят их на главном, сюда они приезжают
  # с каждой выкладкой. Отличия второго сервера (потоки, память, адрес
  # хранилища) лежат в его службе и её drop-in — окружение службы сильнее `.env`.
  ssh -n "$MAIN" 'cat reelbot/.env' > /tmp/reelbot-env
  test -s /tmp/reelbot-env
  ssh "$HOST" 'umask 077; cat > reelbot/.env.new && test -s reelbot/.env.new && mv reelbot/.env.new reelbot/.env' < /tmp/reelbot-env
  rm -f /tmp/reelbot-env
fi

ssh "$HOST" "STAMP='$STAMP' ROLE='$ROLE' bash -s" <<'REMOTE'
set -euo pipefail
R=~/reelbot-runtime
cd ~/reelbot
if [ pyproject.toml -nt "$R/requirements.txt" ]; then
  echo "→ Python-зависимости"
  python3 -c "import tomllib; print(chr(10).join(tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']))" > "$R/requirements.txt"
  UV_HTTP_TIMEOUT=300 "$R/bin/uv" pip install --python "$R/venv/bin/python" -r "$R/requirements.txt"
fi
if [ render/package-lock.json -nt render/node_modules/.package-lock.json ]; then
  echo "→ npm-зависимости"
  source ~/.nvm/nvm.sh >/dev/null && nvm use 20 >/dev/null
  (cd render && npm ci --no-audit --no-fund \
    && npm install --no-save --no-audit --no-fund "@rspack/binding-linux-x64-gnu@$(node -p "require('./node_modules/@rspack/binding/package.json').version")" \
    && node render.mjs --ensure-browser)
fi
if [ "$ROLE" = worker ]; then
  LINK_CHANGED=""
  cmp -s deploy/worker-node/reelbot-link.service ~/.config/systemd/user/reelbot-link.service || LINK_CHANGED=1
  cp deploy/worker-node/*.service ~/.config/systemd/user/
  systemctl --user daemon-reload
  # Отметка — ДО перезапуска: по ней воркер решает, можно ли ему стартовать
  # (deploy/worker-node/precheck.sh).
  printf '%s\n' "$STAMP" > ~/reelbot/.deployed
  systemctl --user enable reelbot-link reelbot-worker
  # Туннель перезапускается, только если поменялась его служба: живой туннель
  # незачем рвать, а воркер, запущенный сразу за ним, не застаёт связи.
  if [ -n "$LINK_CHANGED" ]; then echo "→ служба туннеля изменилась"; systemctl --user restart reelbot-link; fi
  systemctl --user start reelbot-link
  systemctl --user restart reelbot-worker
  sleep 25
  systemctl --user is-active reelbot-link reelbot-worker
  echo "выложено на второй воркер: $STAMP"
  journalctl --user -u reelbot-worker -n 15 --no-pager | grep -E "воркер поднят|жду выкладки|Traceback|ERROR" || true
  exit 0
fi
TUNNEL_CHANGED=""
cmp -s deploy/systemd/reelbot-tunnel.service ~/.config/systemd/user/reelbot-tunnel.service || TUNNEL_CHANGED=1
cp deploy/systemd/*.service ~/.config/systemd/user/
systemctl --user daemon-reload
if [ -n "$TUNNEL_CHANGED" ]; then echo "→ служба туннеля изменилась"; systemctl --user restart reelbot-tunnel; fi
systemctl --user enable --now reelbot-tunnel
systemctl --user restart reelbot-migrate
systemctl --user restart reelbot-worker reelbot-janitor reelbot-bot
sleep 20
systemctl --user is-active reelbot-postgres reelbot-redis reelbot-worker reelbot-janitor reelbot-bot reelbot-tunnel
# Пишем ПОСЛЕ перезапуска: отметка значит «этот код запущен», а не «этот код
# скопирован». Сам файл живёт только на сервере — следующий rsync его снесёт
# (--delete) и этот же шаг напишет заново.
printf '%s\n' "$STAMP" > ~/reelbot/.deployed
# Тот же коммит — в Redis: по нему второй воркер (если он есть) понимает, что
# его код устарел, и не берёт задачи до своей выкладки.
"$R/venv/bin/python" -c "
import redis, sys
from src.core.config import settings
redis.Redis.from_url(settings.redis_url, socket_timeout=10).set('reelbot:deployed', sys.argv[1])" "${STAMP%% *}" \
  || echo "⚠ версия не объявлена в Redis — второй воркер стартует без сверки"
echo "выложено: $STAMP"
journalctl --user -u reelbot-bot -n 30 --no-pager | grep -E "Mini App:|Run polling|Traceback|ERROR" || true
REMOTE
