"""Ролик по описанию: один дешёвый вызов модели на текст человека.

Сами правила — что из ответа принять — в `core/wish.py`. Здесь только вызов:
собрать таблицы (что сейчас включено, какие есть темы и цвета) и спросить.
Модель недоступна или ответила не по схеме — `None`: человек получает «не
получилось разобрать», а настройки остаются как были.
"""

from __future__ import annotations

import logging
from typing import Iterable

from src.core.config import Settings
from src.core.config import settings as default_settings
from src.core.options import ACCENTS, JobOptions, theme_label
from src.core.wish import SWITCHES, WISH_MAX, Understood, clean_text, settle, wish_schema
from src.llm.client import LLMBadOutput, LLMClient, LLMUnavailable

log = logging.getLogger(__name__)


async def understand(
    text: str,
    *,
    llm: LLMClient | None,
    current: JobOptions,
    preset: str,
    presets: Iterable[str],
    switches: Iterable[str],
    cfg: Settings | None = None,
) -> Understood | None:
    """Описание ролика → заявка. `None` — разобрать не удалось."""
    cfg = cfg or default_settings
    text = clean_text(text, WISH_MAX)
    presets = list(presets)
    if not text or llm is None or not llm.ready:
        return None
    variables = {
        "text": text,
        "current": "\n".join(f"{name}: {'on' if getattr(current, name) else 'off'}" for name in SWITCHES),
        "preset": preset,
        "accent": current.accent,
        # Подписи на русском: это то, как темы названы в приложении, и человек
        # называет их так же («журнальный», «как в кино»).
        "presets_table": "\n".join(
            f"{name}: {theme_label(name, 'ru')} / {theme_label(name, 'en')}" for name in presets
        ),
        "accents_table": "\n".join(
            f"{key}: {labels['ru']} / {labels['en']}" for key, (labels, _) in ACCENTS.items()
        ),
    }
    try:
        result = await llm.complete(
            "understand_wish", variables, wish_schema(presets), "cheap", max_tokens=1500
        )
    except (LLMUnavailable, LLMBadOutput) as e:
        log.warning("описание ролика не разобрано: %s", e)
        return None
    got = settle(result.data, current=current, preset=preset, presets=presets, switches=switches)
    log.info(
        "описание ролика: «%s» → галочки %s, тема %s, цвет %s, режиссёру «%s», не умеем %s (%.4f $)",
        text[:120], got.switches, got.preset, got.accent, got.note, got.unsupported, result.usage.cost_usd,
    )
    return got
