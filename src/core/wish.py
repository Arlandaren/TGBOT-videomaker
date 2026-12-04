"""Ролик по описанию: что человек написал словами → настройки монтажа.

Человек пишет «динамично, без музыки, субтитры жёлтые, картинок не надо».
Модель (`pipeline/wish.py`) переводит это в заявку по схеме ниже, а здесь заявка
становится настройками: галочки `JobOptions`, тема, цвет выделения и пожелание
режиссёру (`JobOptions.wish`). Здесь только данные — ни сети, ни базы; всё
проверяется тестами без стенда (`tests/test_wish.py`).

Модель ничего не включает сама: она называет, что поменять, а принимает заявку
`settle` — только известные галочки, только существующие темы и цвета, только
то, что на этом сервере что-то меняет. Чего бот не умеет, модель обязана
назвать в `unsupported`: молча проигнорированная просьба хуже отказа.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from src.core.i18n import t
from src.core.options import ACCENTS, JobOptions, theme_label

# Сколько знаков описания читаем и сколько уходит режиссёру. Первое — цена
# вызова, второе — место в промпте режиссёра, где каждое слово спорит с правилами.
WISH_MAX = 500
NOTE_MAX = 300
UNSUPPORTED_MAX = 4
# Галочки, которыми модель вправе распоряжаться, в порядке показа человеку.
SWITCHES: tuple[str, ...] = (
    "cut", "captions", "title", "broll", "visuals", "backdrop", "transitions", "camera", "tracking",
    "music", "sfx", "studio", "grade", "progress", "smooth",
)


def wish_schema(presets: Iterable[str]) -> dict[str, Any]:
    """Схема ответа модели. Темы и цвета — перечислением: чужого ключа не назвать."""
    state = {"type": "string", "enum": ["on", "off", "keep"]}
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["switches", "preset", "accent", "note", "unsupported"],
        "properties": {
            "switches": {
                "type": "object",
                "additionalProperties": False,
                "required": list(SWITCHES),
                "properties": {name: state for name in SWITCHES},
            },
            "preset": {"type": "string", "enum": ["", *presets]},
            "accent": {"type": "string", "enum": ["", *ACCENTS]},
            "note": {"type": "string", "maxLength": NOTE_MAX},
            "unsupported": {
                "type": "array",
                "maxItems": UNSUPPORTED_MAX,
                "items": {"type": "string", "maxLength": 80},
            },
        },
    }


@dataclass(slots=True)
class Understood:
    """Принятая заявка: только то, что действительно меняется."""

    switches: dict[str, bool] = field(default_factory=dict)
    preset: str | None = None
    accent: str | None = None
    note: str = ""
    unsupported: list[str] = field(default_factory=list)
    # Галочки, о которых просили, но на этом сервере они ничего не меняют.
    dead: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.switches or self.preset or self.accent or self.note or self.unsupported or self.dead)

    def refused(self, lang: str | None) -> list[str]:
        """«Этого не умею» — словами человека плюс приёмы, выключенные на сервере."""
        return [*self.unsupported, *(t(f"wish.sw.{name}", lang) for name in self.dead)]

    def options(self, current: JobOptions) -> JobOptions:
        """Опции ролика после заявки. Исходные не меняются."""
        update: dict[str, Any] = dict(self.switches)
        if self.accent:
            update["accent"] = self.accent
        update["wish"] = self.note
        return current.model_copy(update=update)


def clean_text(text: Any, limit: int) -> str:
    """Одна строка без лишних пробелов, не длиннее `limit`."""
    if not isinstance(text, str):
        return ""
    return " ".join(text.split())[:limit].strip()


def settle(
    raw: Any,
    *,
    current: JobOptions,
    preset: str,
    presets: Iterable[str],
    switches: Iterable[str],
) -> Understood:
    """Ответ модели → принятая заявка. Мусор в ответе — пустая заявка, не падение.

    `switches` — галочки, которые на этом сервере что-то меняют
    (`options.available_switches` плюс нарезка). Просьба ВКЛЮЧИТЬ приём,
    которого на сервере нет, не пропадает молча: галочка уходит в `dead`, и
    человек видит, что это не сработало.
    """
    out = Understood()
    if not isinstance(raw, dict):
        return out
    live = set(switches)
    asked = raw.get("switches") if isinstance(raw.get("switches"), dict) else {}
    for name in SWITCHES:
        value = asked.get(name)
        if value not in ("on", "off"):
            continue
        want = value == "on"
        if want == bool(getattr(current, name)):
            continue
        if name in live:
            out.switches[name] = want
        elif want:
            out.dead.append(name)
    known = set(presets)
    got = raw.get("preset")
    if isinstance(got, str) and got in known and got != preset:
        out.preset = got
    got = raw.get("accent")
    if isinstance(got, str) and got in ACCENTS and got != current.accent:
        out.accent = got
    out.note = clean_text(raw.get("note"), NOTE_MAX)
    items = raw.get("unsupported") if isinstance(raw.get("unsupported"), list) else []
    for item in items[:UNSUPPORTED_MAX]:
        text = clean_text(item, 80)
        if text and text not in out.unsupported:
            out.unsupported.append(text)
    return out


def summary(got: Understood, lang: str | None) -> list[str]:
    """«Понял так» — строки для человека, по одной на перемену."""
    lines: list[str] = []
    if got.preset:
        lines.append(t("wish.preset", lang, name=theme_label(got.preset, lang)))
    if got.accent:
        labels = ACCENTS[got.accent][0]
        lines.append(t("wish.accent", lang, name=labels.get(lang or "ru") or labels["ru"]))
    for name in SWITCHES:
        if name in got.switches:
            lines.append(t(f"wish.{name}.{'on' if got.switches[name] else 'off'}", lang))
    if got.note:
        lines.append(t("wish.note", lang, text=got.note))
    return lines
