#!/usr/bin/env bash
# Перед стартом второго воркера: уборка и сверка версии кода с главным сервером.
#
# Версия. Оба воркера берут задачи из одной очереди и пишут в одну базу. Если
# этот сервер проспал выкладку (его перезагружают без спроса) и поднялся со
# старым кодом, он смонтировал бы ролик по вчерашним правилам или упал бы на
# новой колонке. Главный сервер после каждой выкладки пишет свой коммит в Redis
# (`reelbot:deployed`, deploy/update.sh); здесь он сверяется с ~/reelbot/.deployed.
# Не совпало или нет связи — выход с ошибкой: systemd повторит через RestartSec,
# и воркер поднимется сам, как только доедет выкладка или вернётся туннель.
set -euo pipefail
R=~/reelbot-runtime
cd ~/reelbot

# Уборщика (reelbot-janitor) здесь нет: рабочие папки оборванных задач и копии
# перевезённых файлов чистятся при старте. Двое суток — с запасом на повторную
# сборку того же исходника в другой теме.
find "$R/work" -mindepth 1 -maxdepth 1 -mmin +720 -exec rm -rf {} + 2>/dev/null || true
find "$R/storage" -type f -mmin +2880 -delete 2>/dev/null || true
find "$R/storage" -mindepth 1 -type d -empty -delete 2>/dev/null || true

MINE=$(cut -d' ' -f1 .deployed 2>/dev/null || true)
# Туннель поднимается секунду-другую после своей службы (и после перезагрузки
# сервера — вместе с сетью), поэтому Redis ждём до полутора минут, а не падаем
# на первом отказе: 03.12.2026 выкладка перезапустила туннель и воркер подряд,
# воркер не дождался и остался лежать.
MAIN=$("$R/venv/bin/python" - <<'PY'
import sys, time
import redis
from src.core.config import settings
client = redis.Redis.from_url(settings.redis_url, socket_timeout=10, socket_connect_timeout=10)
for attempt in range(30):
    try:
        print((client.get("reelbot:deployed") or b"").decode())
        break
    except redis.RedisError as e:
        last = e
        time.sleep(3)
else:
    sys.exit(f"нет связи с очередью главного сервера: {last}")
PY
)
if [ -z "$MAIN" ]; then
  echo "главный сервер версию не объявил — стартую как есть ($MINE)"
elif [ "$MAIN" != "$MINE" ]; then
  echo "код здесь ($MINE) не тот, что на главном сервере ($MAIN) — жду выкладки" >&2
  exit 1
fi
