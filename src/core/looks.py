"""Шаблоны монтажа: готовый вид ролика одним нажатием.

Просьба владельца 05.12.2026: «несколько стилей на выбор, 3-5, как можно
смонтировать видео — абсолютно с разными субтитрами, цветами, картинками».

Шаблон — не новый механизм, а набор уже существующих ручек, собранный так,
чтобы ролики разных шаблонов не были роднёй друг другу:

* `preset` и `accent` — тема субтитров и цвет главного слова;
* `switches` — какие приёмы включены (значения галочек `JobOptions`);
* `picture` — вид нарисованных картинок (вставки, смена фона), по-английски:
  уходит в промпт генерации вместо памятки «цвет и свет», снятой с ролика;
* `note` — пожелание режиссёру и планировщику графики о темпе и подаче.

Человек после выбора может поправить любую галочку руками: шаблон выставляет
начальные значения, а не запирает их. В задаче остаётся только ключ
(`JobOptions.look`) — по нему собираются `picture` и `note`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class Look:
    key: str
    title: dict[str, str]
    blurb: dict[str, str]
    preset: str
    accent: str
    switches: dict[str, bool] = field(default_factory=dict)
    picture: str = ""
    note: str = ""
    # Два цвета карточки шаблона в приложении: фон и главное слово.
    swatch: tuple[str, str] = ("#15171C", "#FFFFFF")

    def view(self, lang: str) -> dict[str, Any]:
        """Карточка шаблона для приложения."""
        return {
            "key": self.key,
            "title": self.title.get(lang, self.title["ru"]),
            "blurb": self.blurb.get(lang, self.blurb["ru"]),
            "preset": self.preset,
            "accent": self.accent,
            "switches": dict(self.switches),
            "swatch": list(self.swatch),
        }


# Все приёмы включены — точка отсчёта; шаблон перечисляет только отличия.
_ALL = {
    "broll": True, "visuals": True, "backdrop": True, "transitions": True,
    "camera": True, "title": True, "progress": True, "sfx": True, "music": False,
    "grade": True, "captions": True,
}


def _switches(**changes: bool) -> dict[str, bool]:
    return {**_ALL, **changes}


LOOKS: dict[str, Look] = {
    look.key: look
    for look in (
        Look(
            key="dynamic",
            title={"ru": "Динамика", "en": "Dynamic"},
            blurb={
                "ru": "Reels-темп: крупное красное слово, картинки, смена фона, переходы",
                "en": "Reels pace: big red keyword, pictures, background change, transitions",
            },
            preset="spotlight",
            accent="red",
            switches=_switches(),
            picture="vivid commercial photo, punchy contrast, saturated colours, crisp light",
            note="Энергичный темп: сильное слово в каждой фразе, картинки и графика на главных мыслях.",
            swatch=("#17110F", "#FF3B30"),
        ),
        Look(
            key="expert",
            title={"ru": "Эксперт", "en": "Expert"},
            blurb={
                "ru": "Спокойно и строго: шрифт с засечками, золото, цифры плашками, без суеты",
                "en": "Calm and strict: serif type, gold, numbers on chips, no fuss",
            },
            preset="press",
            accent="gold",
            switches=_switches(backdrop=False, transitions=False, sfx=False),
            picture="clean editorial photography, muted neutral palette, soft daylight, minimal",
            note="Спокойная деловая подача: выделяй цифры и факты, декора и стикеров минимум.",
            swatch=("#14161A", "#F3D28F"),
        ),
        Look(
            key="cinema",
            title={"ru": "Кино", "en": "Cinema"},
            blurb={
                "ru": "Киношная картинка: широкие титры, тёплый свет, музыка, плавные вставки",
                "en": "Film look: wide titles, warm light, music, smooth inserts",
            },
            preset="widescreen",
            accent="orange",
            switches=_switches(music=True, progress=False, sfx=False, visuals=True),
            picture=(
                "cinematic film still, anamorphic look, teal and orange grade, "
                "shallow depth of field, soft haze"
            ),
            note="Кинематографичная подача: редкие, но красивые вставки, графики мало, темп ровный.",
            swatch=("#0B1A1F", "#FF9F0A"),
        ),
        Look(
            key="neon",
            title={"ru": "Неон", "en": "Neon"},
            blurb={
                "ru": "Клип: жирные заглавные, розовый неон, ночные картинки, музыка",
                "en": "Music-video: heavy caps, pink neon, night pictures, music",
            },
            preset="heavyweight",
            accent="neon_pink",
            switches=_switches(music=True),
            picture=(
                "neon-lit night scene, magenta and cyan glow, wet reflections, "
                "dramatic contrast, cyberpunk mood"
            ),
            note="Дерзкая клиповая подача: короткие ударные фразы, яркие картинки, частые акценты.",
            swatch=("#140A1C", "#FF4FD8"),
        ),
        Look(
            key="clean",
            title={"ru": "Минимал", "en": "Minimal"},
            blurb={
                "ru": "Только вы и аккуратные тонкие субтитры: без картинок, графики и переходов",
                "en": "Just you and neat thin captions: no pictures, graphics or transitions",
            },
            preset="feather",
            accent="ice",
            switches=_switches(
                broll=False, visuals=False, backdrop=False, transitions=False,
                progress=False, sfx=False, camera=False,
            ),
            picture="",
            note="Минимализм: ничего лишнего, выделяй только самое важное слово.",
            swatch=("#16181B", "#EAF2FF"),
        ),
    )
}


def known(key: Any) -> str:
    """Ключ шаблона или пустая строка — «без шаблона»."""
    return key if isinstance(key, str) and key in LOOKS else ""


def picture_of(key: Any) -> str:
    look = LOOKS.get(known(key))
    return look.picture if look else ""


def note_of(key: Any) -> str:
    look = LOOKS.get(known(key))
    return look.note if look else ""


# Подача для ролика без шаблона и без описания: человек сам поставил галочки
# («Вручную») и ничего не сказал о подаче. Владелец 09.12.2026: «нужно чтобы
# гпт делал супер видео, когда человек ставит вручную галочки». Раньше режиссёр
# получал тут «нет» и монтировал без установки; теперь — ту же установку на
# выразительность, что даёт шаблон. Только про то, что решает режиссёр (хук,
# акценты, блоки): галочки человека она не трогает.
MANUAL_NOTE = (
    "Подача дорогого монтажа: хук — самая цепляющая мысль ролика; в каждом крупном "
    "блоке выдели одно сильное слово — цифру, предмет, вывод, на самых громких — shout; "
    "связки и паразиты не выделяй."
)


def brief(key: Any, wish: str = "") -> str:
    """Что уходит режиссёру: подача шаблона и слова человека, если он их писал.

    Ни шаблона, ни слов — подача ручного режима (`MANUAL_NOTE`). Слова человека
    без шаблона идут одни: его «спокойно, без акцентов» установка не перебивает.
    """
    wish = (wish or "").strip()
    note = note_of(key)
    if not note and not wish:
        return MANUAL_NOTE
    return " ".join(part for part in (note, wish) if part)


def views(lang: str, *, presets: Any = None, switches: Any = None) -> list[dict[str, Any]]:
    """Карточки для приложения. Шаблон без своей темы на сервере не показывается;
    галочки, которых сервер не предлагает, из набора убираются."""
    have = set(presets) if presets is not None else None
    live = set(switches) if switches is not None else None
    out = []
    for look in LOOKS.values():
        if have is not None and look.preset not in have:
            continue
        card = look.view(lang)
        if live is not None:
            card["switches"] = {k: v for k, v in card["switches"].items() if k in live}
        out.append(card)
    return out
