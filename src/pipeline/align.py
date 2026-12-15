"""Границы слов по звуку: принудительное выравнивание текста (wav2vec2 + CTC).

Whisper ставит время слова по вниманию декодера, и оно врёт не на десятки
миллисекунд, а на секунды. Ролик владельца 06.12.2026 (77 с, whisper-1): «Это
только» стояло на 1.2 с раньше звука, «Вы так полюбите» — на 2.7 с раньше, у 41
слова из 156 начало уехало больше чем на 0.15 с. Субтитр появлялся до слова
(«точное появление», просьба 08.12.2026), а нарезка пауз считала тишиной место,
где человек говорит.

Выравнивание текст не трогает: буквы слов раскладываются по кадрам акустической
модели (20 мс), и слово получает время своих букв. Модель и torch живут в
ОТДЕЛЬНОМ окружении (`ALIGN_PYTHON`) и отдельном процессе (`align_worker.py`):
воркеру torch не нужен, 2.4 ГБ памяти заняты только на время расчёта, а любой
сбой — это тайминги Whisper как раньше, не упавшая задача.

Цена — около 1.2 длительности ролика на процессоре (88 с на 77 с звука).

Окружение ставится на сервере один раз (на главном сервере стоит с 08.12.2026):

    R=~/reelbot-runtime
    $R/bin/uv venv --python $R/venv/bin/python $R/alignvenv
    $R/bin/uv pip install --python $R/alignvenv/bin/python         --index-url https://download.pytorch.org/whl/cpu torch==2.15.0 torchaudio==2.11.1
    $R/bin/uv pip install --python $R/alignvenv/bin/python transformers==5.27.0

Модель (1.2 ГБ) скачивается с Hugging Face при первом ролике в `HF_HOME`.
⚠ Процессу нужно 2.4 ГБ: службе воркера с `MemoryMax=4G` этого может не
хватить вместе с остальным — на втором воркере окружение не ставилось, там
тайминги остаются от Whisper. Нет окружения — выравнивания просто нет.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Sequence

from src.core.edl import Word

log = logging.getLogger(__name__)

# Акустические модели по языкам (Apache-2.0). Языка нет — тайминги Whisper.
_RUSSIAN = "jonatasgrosman/wav2vec2-large-xlsr-53-russian"
ALIGN_MODELS: dict[str, str] = {
    "ru": _RUSSIAN,
    # Таджикская речь у владельца идёт вперемешку с русской, письмо — кириллица:
    # буквы ҳ қ ғ ӣ ӯ ҷ воркер читает ближайшим русским звуком (`KIN`). Замер ниже.
    "tg": _RUSSIAN,
}
ALIGN_MAX_SECONDS = 600.0  # длиннее — таблица выравнивания не лезет в разумную память
ALIGN_MIN_WORDS = 3
# Меньшая доля уверенно найденных слов — текст и звук о разном (выдумка
# распознавания, не та дорожка): такое выравнивание хуже таймингов Whisper.
# Замер 08.12.2026 на сервере, доля слов с уверенностью от 0.3: русский текст
# на своём звуке — 0.96, таджикский с русским (буквы — ближайшим русским
# звуком) — 0.76, заведомо чужой текст на том же звуке — 0.32.
ALIGN_MIN_SURE = 0.55
# Порог для текста модели текста, выровненного по звуку напрямую
# (`asr.align_text_first`) — запасного пути, когда слова распознавания со
# звуком не сошлись. Так бывает на песне: пение под гитару даёт низкие оценки
# и верному тексту. Песня 15.12.2026 (84 с, голос и гитара): доля 0.53, а
# буквы «ш/щ/с/ч/ц/ж/з» выравнивания попадали на всплески 4-8 кГц (их дают
# шипящие, гитара там почти молчит) в 81 % случаев — против 21-27 % у тех же
# букв со сдвигом и 49 % у таймингов whisper-1. Выравнивание верное, отказ ему
# давала только планка речи. Чужой текст на речи — 0.32, запас остаётся.
ALIGN_TEXT_MIN_SURE = 0.45
ALIGN_SURE_SCORE = 0.3
MIN_WORD = 0.06  # короче слово не показать; предлог в 20 мс получает этот пол
# Процесс с моделью занимает 2.4 ГБ. Не хватило памяти службе воркера — systemd
# по умолчанию останавливает её целиком, со всеми роликами в работе. Поэтому
# выравнивание идёт по одному и только когда в лимите службы есть место.
ALIGN_NEEDS_BYTES = 3 * 1024**3
_WORKER_LOCK = threading.Lock()


def align_python() -> str | None:
    """Интерпретатор окружения выравнивания или None — выравнивать нечем."""
    path = os.environ.get("ALIGN_PYTHON", "").strip()
    if not path:
        default = Path.home() / "reelbot-runtime" / "alignvenv" / "bin" / "python"
        path = str(default) if default.exists() else ""
    return path if path and Path(path).exists() else None


def room_for_worker(
    cgroup_file: str = "/proc/self/cgroup", root: str = "/sys/fs/cgroup"
) -> bool:
    """В лимите памяти службы есть место под процесс выравнивания.

    Считается занятая память без файлового кеша (он отдаётся по первому
    требованию). Не Linux, нет лимита, не прочиталось — места хватает.
    """
    try:
        line = next(x for x in Path(cgroup_file).read_text().splitlines() if x.startswith("0::"))
        top = Path(root)
        node = top / line[3:].strip().lstrip("/")
        while node != top and top in node.parents:
            limit = (node / "memory.max").read_text().strip() if (node / "memory.max").exists() else "max"
            if limit != "max":
                stat = dict(x.split()[:2] for x in (node / "memory.stat").read_text().splitlines())
                used = int(stat.get("anon", 0)) + int(stat.get("shmem", 0))
                if int(limit) - used < ALIGN_NEEDS_BYTES:
                    log.warning("памяти службы под модель выравнивания мало: занято %.1f из %.1f ГБ (%s)",
                                used / 1024**3, int(limit) / 1024**3, node.name)
                    return False
            node = node.parent
    except Exception:  # noqa: BLE001 — не узнали, значит не мешаем
        return True
    return True


def _run_worker(python: str, wav: Path, texts: list[str], model: str, timeout: float) -> list:
    work = Path(tempfile.mkdtemp(prefix="reelbot-align-"))
    try:
        (work / "words.json").write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")
        script = Path(__file__).with_name("align_worker.py")
        env = {**os.environ, "HF_HUB_DISABLE_TELEMETRY": "1", "TOKENIZERS_PARALLELISM": "false"}
        proc = subprocess.run(
            [python, str(script), str(wav), str(work / "words.json"), str(work / "out.json"),
             model, str(max(1, int(os.environ.get("ALIGN_THREADS", "4"))))],
            capture_output=True, text=True, timeout=timeout, env=env,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "").strip()[-400:])
        return json.loads((work / "out.json").read_text(encoding="utf-8"))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def sure_share(aligned: Sequence[Sequence[float] | None]) -> float:
    """Доля уверенно найденных слов среди найденных (0 — не найдено ни одного)."""
    found = [a for a in aligned if a]
    return sum(1 for a in found if a[2] >= ALIGN_SURE_SCORE) / len(found) if found else 0.0


def accepted(aligned: Sequence[Sequence[float] | None], min_sure: float = ALIGN_MIN_SURE) -> bool:
    """Выравнивание годится: найдена хотя бы половина слов и уверенных среди них не меньше `min_sure`."""
    found = sum(1 for a in aligned if a)
    return found >= max(ALIGN_MIN_WORDS, len(aligned) / 2) and sure_share(aligned) >= min_sure


def apply_alignment(
    words: list[Word], aligned: Sequence[Sequence[float] | None], *, duration: float = 0.0,
    min_sure: float = ALIGN_MIN_SURE,
) -> int:
    """Поставить словам время из выравнивания. Отдаёт, сколько слов сдвинуто.

    Слово без выравнивания (цифры, латиница) остаётся на своём времени, если оно
    лежит между выровненными соседями, иначе встаёт сразу за прошлым словом:
    порядок слов выравнивание не меняет, а Whisper мог унести такое слово за
    соседа. Времена считаются в копии и ставятся разом — сбой посреди расчёта
    не оставит половину слов сдвинутой.
    """
    if len(aligned) != len(words) or not accepted(aligned, min_sure):
        return 0
    times = [(w.start, w.end) for w in words]
    moved = 0
    for i, a in enumerate(aligned):
        if not a:
            continue
        start, end = float(a[0]), max(float(a[1]), float(a[0]) + MIN_WORD)
        # Пол длительности не даёт предлогу в один кадр модели наехать на слово за ним.
        after = next((float(x[0]) for x in aligned[i + 1:] if x), None)
        if after is not None and end > after:
            end = max(float(a[1]), after)
        if abs(start - words[i].start) > 0.02 or abs(end - words[i].end) > 0.02:
            moved += 1
        times[i] = (start, end)
    i = 0
    while i < len(words):
        if aligned[i]:
            i += 1
            continue
        j = i
        while j < len(words) and not aligned[j]:
            j += 1
        own = [max(e - s, 0.02) for s, e in times[i:j]]
        left = times[i - 1][1] if i else 0.0
        if j < len(words):
            right = times[j][0]
        else:
            right = max(times[j - 1][1], left + sum(own))
            right = min(right, duration) if duration else right
        right = max(right, left)
        # Своё время, зажатое между соседями: наезд на соседа в пару кадров —
        # не повод уносить слово от его звука.
        start, end = max(times[i][0], left), min(times[j - 1][1], right)
        if end - start < 0.02 * (j - i):
            # Между соседями своего времени нет вовсе (Whisper унёс слово).
            # Серия встаёт к ближнему краю промежутка на свою длительность: к
            # следующему слову, если она первая в ролике или стояла позже него,
            # иначе сразу за прошлым.
            if j < len(words) and (i == 0 or times[i][0] >= right):
                start, end = max(left, right - sum(own)), right
            else:
                start, end = left, min(right, left + sum(own))
        # Одна формула на серию: слова делят её в долях своей длительности.
        acc = start
        for k in range(i, j):
            nxt = acc + (end - start) * own[k - i] / sum(own)
            times[k] = (acc, nxt)
            acc = nxt
        i = j
    for k in range(1, len(times)):
        start = max(times[k][0], times[k - 1][0])
        times[k] = (start, max(times[k][1], start))
    for k, (start, end) in enumerate(times):
        if end - start >= 0.02:
            continue
        # Слову без места (соседи встали вплотную) место уступает следующее.
        if k + 1 < len(times) and times[k + 1][1] - max(times[k + 1][0], start) >= 2 * MIN_WORD:
            end = start + MIN_WORD
            times[k + 1] = (max(times[k + 1][0], end), times[k + 1][1])
        elif k + 1 == len(times):
            end = start + 0.02
        times[k] = (start, end)
    for w, (start, end) in zip(words, times):
        w.start, w.end = round(start, 3), round(end, 3)
    return moved


def run_alignment(
    texts: list[str], wav: Path, language: str, *, duration: float = 0.0
) -> list | None:
    """Сырой ответ воркера по словам `texts`: [start, end, score] или None у
    слова. None целиком — выравнивать нечем (язык, окружение, память, сбой)."""
    model = ALIGN_MODELS.get((language or "").lower())
    python = align_python()
    if not model or not python or len(texts) < ALIGN_MIN_WORDS:
        return None
    if os.environ.get("ALIGN_WORDS", "1") == "0" or duration > ALIGN_MAX_SECONDS:
        return None
    try:
        with _WORKER_LOCK:
            if not room_for_worker():
                log.warning("выравнивание по звуку пропущено: в памяти службы нет места под модель")
                return None
            return _run_worker(python, wav, texts, model, timeout=180.0 + 4.0 * duration)
    except Exception as e:  # noqa: BLE001 — без выравнивания ролик всё равно соберётся
        log.warning("выравнивание по звуку не удалось (%s: %s) — тайминги остаются от распознавания",
                    type(e).__name__, str(e)[:300])
        return None


def align_words(
    words: list[Word], wav: Path, language: str, *, duration: float = 0.0,
    stats: dict | None = None,
) -> int:
    """Выровнять слова по звуку на месте. 0 — не выравнивали, тайминги прежние.

    `stats["sure"]` — доля уверенно найденных слов (`sure_share`), если
    выравнивание считалось: по ней запасной путь сравнивает себя с этим.
    """
    if not words:
        return 0
    aligned = run_alignment([w.text for w in words], wav, language,
                            duration=max(duration, words[-1].end))
    if aligned is None:
        return 0
    try:
        moved = apply_alignment(words, aligned, duration=duration)
        share = sure_share(aligned)
    except Exception as e:  # noqa: BLE001 — без выравнивания ролик всё равно соберётся
        log.warning("выравнивание по звуку не удалось (%s: %s) — тайминги остаются от распознавания",
                    type(e).__name__, str(e)[:300])
        return 0
    if stats is not None:
        stats["sure"] = round(share, 3)
    if not moved:
        log.info("выравнивание по звуку отклонено: текст и звук не сошлись (уверенных %.2f) — "
                 "тайминги прежние", share)
    return moved
