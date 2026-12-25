"""EDL (Edit Decision List) — контракт системы.

Восприятие (детерминированное) → LLM-режиссёр (JSON) → Рендерер (тупой).

LLM возвращает ТОЛЬКО ссылки на индексы слов. Таймкоды подставляет Python из
вывода ASR (§0.1). Все enum строго закрытые — иначе модель изобретёт эффект,
которого нет в рендерере.

Здесь же живёт семантический валидатор (§3) — отдельно от pydantic, потому что
он проверяет связи между полями, а не форму каждого поля.
"""

from __future__ import annotations

import math
from enum import Enum
from typing import Any, Iterable, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.core.config import settings as default_settings
from src.core.editorial import EditorialScene
from src.core.overlay_models import Visuals

# Потолок b-roll: не чаще одной картинки на BROLL_WINDOW секунд и не больше
# BROLL_MAX на ролик. Одна картинка на 8 с — это мельтешение: на 20-секундном
# ролике их выходило три, и ролик переставал быть про говорящего. 04-08.12.2026
# окно было 20 с; 08.12 владелец попросил вернуть вставки «как было» — снова 12.
BROLL_WINDOW = 12.0
# Сколько вставок на ролик — от его длины: две на короткий и ещё по одной на
# каждую минуту, но не больше `BROLL_MAX`. Было ровно две на любой ролик.
# Владелец 09.12.2026 прислал монтаж конкурента из того же исходника, что наш
# проверочный (74 с — три фото-вставки), и ещё два его ролика (151 с — четыре,
# 172 с — три): две картинки на минуту с лишним — заметно беднее.
BROLL_BASE = 2
BROLL_EXTRA_EVERY = 60.0
BROLL_MAX = 5


def broll_cap(duration: float) -> int:
    """Потолок вставок ролика длиной `duration` секунд результата."""
    by_length = BROLL_BASE + int(max(duration, 0.0) // BROLL_EXTRA_EVERY)
    by_window = max(0, math.ceil(duration / BROLL_WINDOW))
    return min(BROLL_MAX, by_length, by_window)


# Окно вставки относительно ключевого слова (`broll_window`). Картинка обязана
# СТОЯТЬ на экране, когда слово звучит: в образцах конкурента (08.12.2026) она
# входит за 0.2-0.8 с до слова. Раньше окно начиналось ровно с началом слова, а
# вход карточки длится 0.6 с — картинка дорисовывалась, когда слово уже
# прозвучало. `BROLL_LEAD` — на сколько раньше слова начинается вход: вырезка
# (вход 0.27 с) к слову стоит целиком с запасом ~0.13 с, карточка в рамке
# (0.6 с) проявлена на ~90 %. `BROLL_HOLD` — сколько картинка держится после
# конца слова: уход (0.2 с) начинается не раньше, чем слово прозвучало целиком.
# `BROLL_SPAN_MAX` — потолок на случай слова с кривыми метками (Whisper иногда
# тянет слово на секунды): вставка не висит дольше контракта `Broll.duration`.
BROLL_LEAD = 0.4
BROLL_HOLD = 0.25
BROLL_SPAN_MAX = 3.0
# Сколько слов допустимо в одном блоке субтитров. Регистров ДВА (STYLE_PLAN
# §1.4.1), и потолок у них разный.
BLOCK_MIN_WORDS = 1
# Плакат — нижний регистр: 1-2 строки огромным кеглем, одно золотое слово.
# Потолок был 5 (`sub_max_words` + 1): больше пяти слов в две строки кеглем
# темы не влезает. 03.12.2026 поднят до 7 по просьбе пользователя («сделай 6-7
# слов в блоке и уменьши кегль»): длинный блок набирается мелким размером сцены
# и ужимается под ширину строки (`director.steady_captions`,
# `render_plan.wrap_block`).
BLOCK_POSTER_MAX_WORDS = 7
# Тихий — верхний регистр: 4 строки мелким кеглем у левого края, золота нет
# вообще. В эталоне это «Я лишь отправляю ему сырое видео» (3.6-5.2 с) — шесть
# слов в четыре строки, то есть ~1.5 слова на строку.
BLOCK_QUIET_MIN_WORDS = 6
# Потолок поднят с 5 до 8 ровно под тихий регистр: при ~2 словах на строку
# четыре строки держат восемь слов, а на пяти словах тихий блок невозможен в
# принципе — он вырождается в плакат. Причина правки — замер золотой маски: у
# эталона размер главного слова гуляет 2.7-7.5 % высоты кадра (медиана 4.5 %), у
# нас до этой работы 5.4-7.6 % (медиана 6.5 %) — разброса не было вовсе, потому
# что все блоки выходили одной длины. Даёт его разная длина блока, а не мелкий
# шрифт: с двумя регистрами замер стал 3.0-6.8 % при медиане 5.0 %.
BLOCK_MAX_WORDS = 8
# Сколько блоков за ролик могут ездить за головой (М2). Приём для ОДНОГО
# смыслового пика: когда за головой ездят все субтитры, ролик невозможно
# смотреть. Промпт `direct.md` это объясняет, валидатор — обеспечивает.
ANCHOR_TRACK_MAX = 2
# Сколько блоков за ролик носят матовое стекло. В эталоне 23.6 с плашка есть у
# двух блоков из тринадцати; поставить её всем — значит вернуть тот самый фон,
# от которого мы уходили. Число взято с эталона, а не выбрано.
PANEL_MAX = 2
# Перечисление: пункты отдельными плашками, стопкой (блоки с `item=True`, идущие
# подряд). Пункт — это название, а не фраза: длиннее четырёх слов он не влезает
# в одну строку плашки. Список короче двух пунктов — не список, длиннее четырёх
# — стопка выше свободной полосы под лицом. Больше двух списков на ролик — приём
# перестаёт быть приёмом, как и стекло (`PANEL_MAX`).
LIST_ITEM_MAX_WORDS = 4
LIST_MIN_ITEMS = 2
LIST_MAX_ITEMS = 4
LIST_MAX = 2


# --------------------------------------------------------------------------- модели


class Word(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idx: int  # позиция в исходном транскрипте
    text: str
    start: float  # сек, из ASR
    end: float
    prob: float = 1.0  # уверенность ASR, нужна для фильтра галлюцинаций

    @property
    def mid(self) -> float:
        return (self.start + self.end) / 2.0


class Cut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    src_in: float
    src_out: float
    reason: Literal["hook", "keep", "drop_silence", "drop_filler"]
    # Крупность куска. Движение в кадре делается сменой крупности на резе, а не
    # зумом внутри куска: оно мотивировано монтажом, не спорит с субтитрами и не
    # требует физики по номеру кадра. Ставит Python по готовым резам, не LLM.
    framing: Literal["wide", "tight"] = "wide"

    @property
    def kept(self) -> bool:
        return self.reason in ("hook", "keep")

    @property
    def duration(self) -> float:
        return max(0.0, self.src_out - self.src_in)


class Emphasis(str, Enum):
    NONE = "none"
    ACCENT = "accent"  # крупно + акцентный цвет
    SHOUT = "shout"  # ещё крупнее + лёгкий поворот


class CaptionWord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    word_idx: int
    emphasis: Emphasis = Emphasis.NONE
    emoji: str | None = None


class AnchorTrack(BaseModel):
    """Привязка блока к треку лица (М2).

    Смещение — доли кадра, а не пиксели: трек нормализованный, и привязка обязана
    пережить смену разрешения вместе с ним. Минус по Y — вверх, то есть блок
    висит НАД головой, а не на ней.

    Числа — краткая часть решения, и её принимает не LLM: модель решает, нужен ли
    приём в этом месте ролика, а насколько выше головы стоит текст — это ремесло
    (§0). Поэтому в схему `direct` уезжает один булев флаг.
    """

    model_config = ConfigDict(extra="forbid")

    source: Literal["face"] = "face"
    offset_y: float = Field(default=-0.14, ge=-0.5, le=0.5)
    offset_x: float = Field(default=0.0, ge=-0.5, le=0.5)
    follow_x: bool = True
    follow_y: bool = True


class CaptionBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    words: list[CaptionWord] = Field(min_length=1)  # 3-5 слов
    position: Literal["top", "center", "bottom", "auto"] = "auto"
    # РЕГИСТР субтитра (STYLE_PLAN §1.4.1): `False` — плакат (крупно, по центру,
    # одно золотое слово), `True` — тихий (мелко у левого края, 4 строки, золота
    # нет вовсе). Имя поля то же, что у регистра дальше по конвейеру
    # (`RenderPlan` → `Captions.tsx`), чтобы решение звалось одним словом на всём
    # пути.
    #
    # Объявляет РЕЖИССЁР, как `position` и `panel`. До этого поля регистр
    # выводился из позиции — «наверху значит тихий», — и из-за этого второй
    # регистр верха был невыразим в принципе. А верх в эталоне носит ОБА: тихий
    # блок на 3.6-5.2 с и ЗОЛОТОЙ плакат на 9.2-12.0 с, поднятый наверх потому,
    # что центр занят вставкой (§1.4.1 и §1.5). Под старым правилом такой блок
    # терял золото, которое на кадре есть.
    #
    # `None` — регистр не объявлен: лист, сохранённый до появления поля. Такой
    # лист обязан и рендериться, и проходить валидацию ровно как раньше, а «как
    # раньше» у двух потребителей РАЗНОЕ, потому что примета была разная:
    # рендерер смотрел на позицию (он знает тему, см. `Quiet.plays_at`), а
    # валидатор — на длину (темы он не знает вовсе, а длиннее плаката блок бывает
    # только тихий). Поэтому `None` каждый разрешает своей старой приметой:
    # контрактную сторону считает `quiet_register` здесь, рендерную —
    # `render_plan.plays_quiet`.
    quiet: bool | None = None
    layout: Literal["stack", "ragged", "single_line"] = "stack"
    # `None` — статичная позиция, то есть поведение до М2. Приём редкий: если за
    # головой ездят все субтитры, смотреть невозможно, поэтому валидатор держит
    # потолок ANCHOR_TRACK_MAX.
    anchor_track: AnchorTrack | None = None
    # Средняя яркость кадра под блоком, 0..1. Заполняет Python замером, не LLM.
    # Единственное место, где стиль уступает измерению: панель фиксированной
    # прозрачности не читается над светлым фоном.
    bg_luma: float | None = Field(default=None, ge=0.0, le=1.0)
    # Матовое стекло под ЭТИМ блоком. В эталоне плашка есть у 2 блоков из 13, и
    # правило, по которому монтажёр её ставит, измерить не удалось: ни яркость
    # фона, ни его суетливость плашечные блоки не выделяют (STYLE_PLAN §1.4).
    # Значит это решение, а не следствие, и принимает его режиссёр — как
    # `position` и `anchor_track`. Потолок держит PANEL_MAX.
    #
    # Читаемость от флага НЕ зависит: правило контраста (Ф9) поднимает заливку
    # на любом блоке, где порог не взят. Флаг добавляет стекло — размытие и
    # рамку, — то есть стиль поверх закона.
    #
    # У тихого регистра плашки не бывает: замер §1.4.1 — «плашка: иногда» у
    # плаката и «нет» у тихого. Тему это и так держит (`Quiet.preset` гасит
    # панель), а заявку «тихий блок со стеклом» валидатор отклоняет.
    panel: bool = False
    # Пункт перечисления. Подряд идущие пункты — один список: каждый встаёт
    # своей плашкой под предыдущим и остаётся в кадре до конца списка
    # (`list_runs`, `render_plan.build_plan`). Решает режиссёр — услышать, что
    # человек перечисляет, может только он. У пункта нет ни золота, ни стекла
    # блока, ни привязки к голове, и он не тихий: это третий класс блока.
    item: bool = False
    # Значок блока — один цветной эмодзи. Рисуется слева в плашке пункта и
    # значком у блока со стеклом; у остальных блоков его нет.
    emoji: str | None = None
    # Размер текста ЭТОЙ сцены — правка человека в редакторе (`core/edit.py`):
    # мельче или крупнее кегля темы. Ни режиссёр, ни модель поле не ставят; у
    # листов без него текст прежний.
    size: Literal["s", "m", "l"] = "m"

    def quiet_register(self) -> bool:
        """Тихий ли это регистр по КОНТРАКТУ — то есть без оглядки на тему.

        Заявку режиссёра берём как есть. Необъявленный регистр (`None`, лист до
        появления поля) разрешаем ДЛИНОЙ, ровно как разрешал прежний потолок:
        больше `BLOCK_POSTER_MAX_WORDS` слов кеглем плаката — это строка,
        уехавшая за кадр, значит такой блок бывает только тихим. Позицией здесь
        разрешать нельзя: тему валидатор не знает, а у glass и bold второго
        регистра нет вовсе — верхний блок у них плакат, и золото ему нужно.
        """
        if self.quiet is None:
            return len(self.words) > BLOCK_POSTER_MAX_WORDS
        return self.quiet


def list_runs(captions: "Sequence[CaptionBlock]") -> list[list[int]]:
    """Списки ролика: номера блоков-пунктов, идущих подряд.

    Одно место, где «подряд идущие пункты — список» превращается в данные: им
    пользуются и режиссёр (потолки), и валидатор, и сборка плана.
    """
    runs: list[list[int]] = []
    current: list[int] = []
    for i, block in enumerate(captions):
        if block.item:
            current.append(i)
            continue
        if current:
            runs.append(current)
            current = []
    if current:
        runs.append(current)
    return runs


class BrollAnim(str, Enum):
    POP_IN = "pop_in"
    SLIDE_UP = "slide_up"
    FULLSCREEN_TO_INSET = "fullscreen_to_inset"


class ScenePhoto(BaseModel):
    """Снимок в серии редактора. Путь и пропорцию узнаёт воркер перед сборкой."""

    asset_key: str
    asset: str | None = None
    asset_aspect: float | None = Field(default=None, gt=0.0)


class Broll(BaseModel):
    model_config = ConfigDict(extra="forbid")

    word_idx: int  # к какому слову привязана
    duration: float = Field(ge=0.8, le=3.0)
    query: str  # короткое имя предмета по-английски: ключ кеша и проверки картинки
    prompt: str | None = None  # что рисовать; пусто — рисуется `query`
    # Названный предмет: человек сказал конкретную модель, марку, здание — и на
    # картинке должен быть именно он, с заводской эмблемой, а не похожий
    # безымянный (`pipeline/broll.py`: свой промпт и своё качество картинки).
    exact: bool = False
    anim: BrollAnim
    anchor: Literal[
        "top_left", "top_right", "bottom_left", "bottom_right", "center", "fullscreen", "card"
    ]
    # Всё ниже заполняет Python после генерации, не LLM.
    asset: str | None = None
    # Своя картинка человека из редактора сцен: ключ файла в хранилище. Перед
    # рендером воркер скачивает его и ставит путь в `asset` (`pipeline/reedit.py`).
    asset_key: str | None = None
    # Первое фото остаётся в обычных полях вставки, следующие делят с ним
    # одно окно и один звуковой акцент. Старые листы содержат только первое.
    extra_photos: list[ScenePhoto] = []

    # Пропорция ФАЙЛА (ширина/высота). Карточка наследует её, иначе `cover`
    # срезает картинку (AUDIT §8.3). Меряется файл, а не заказ: провайдер отдаёт
    # вертикаль на пиксель мимо заказанной.
    asset_aspect: float | None = Field(default=None, gt=0.0)
    # Направление медленного наезда (Ken Burns), М3. Неподвижная картинка поверх
    # видео читается как наклейка, поэтому вставке дают еле заметное движение.
    # Знак берётся из ПОЗИЦИИ вставки в списке, а не из `random`: рендерер обязан
    # быть воспроизводимым (инвариант 4), иначе перерендер сохранённого листа даёт
    # другое видео. Ставит Python, не LLM.
    kb_dir: Literal[-1, 1] = 1

    @property
    def photo_keys(self) -> list[str]:
        return [self.asset_key, *(p.asset_key for p in self.extra_photos)] if self.asset_key else []


class Sfx(BaseModel):
    """Звуковой акцент на резе или входе картинки. Расставляет Python, не LLM."""

    model_config = ConfigDict(extra="forbid")

    at_word_idx: int
    name: str  # имя файла в assets/sfx без расширения
    gain_db: float = -6.0


# Громкость подложки, с которой и ниже она не играет вовсе: так редактор
# выключает музыку (`core/edit.py`). Подложка при этом остаётся в листе —
# иначе версия вернула бы трек темы или звук рилса исходной задачи.
MUSIC_MUTE_DB = -90.0
# Громкость, с которой музыка возвращается после «выключить» (`core/edit.py`):
# у трека библиотеки — как у тем, у звука рилса — как прислан.
MUSIC_DEFAULT_DB = {"asset": -20.0, "reel": 0.0}


class Music(BaseModel):
    """Подложка на весь ролик с дакингом под голос."""

    model_config = ConfigDict(extra="forbid")

    # `asset` — файл в assets/music, `track` — его имя. `reel` — звук рилса,
    # который прислал человек (Mini App, «Музыка из рилса»): файл принадлежит
    # задаче (`Job.music_key`) и приходит в сведение параметром, а `track` —
    # просто метка «reel». Так лист не несёт путей конкретной машины.
    source: Literal["asset", "reel"] = "asset"
    track: str  # имя файла в assets/music; для source="reel" — метка "reel"
    gain_db: float = -20.0
    duck_db: float = -12.0
    # Absolute slider relative to this track's nominal background gain.
    # None is the old format: keep its existing gain/duck setting exactly.
    volume: int | None = Field(default=None, strict=True, ge=0, le=100)


MUSIC_VOLUME_DEFAULT = 20


def music_muted(spec: Music) -> bool:
    return spec.volume == 0 or spec.gain_db <= MUSIC_MUTE_DB


def music_gain_db(spec: Music) -> float:
    """At slider 20 the original background mix is unchanged; 0 is silence."""
    if music_muted(spec):
        return MUSIC_MUTE_DB
    if spec.volume is None:
        return spec.gain_db
    return round(spec.gain_db + 20 * math.log10(spec.volume / MUSIC_VOLUME_DEFAULT), 2)


def set_music_volume(spec: Music, volume: int) -> Music:
    """Set an absolute, serializable volume, without accumulating gain."""
    if type(volume) is not int or not 0 <= volume <= 100:
        raise ValueError("music_volume must be an integer from 0 to 100")
    if spec.gain_db <= MUSIC_MUTE_DB:
        # The old format used a sentinel gain for off; there is no prior
        # nominal gain saved, so restore the same default as old 'on'.
        spec.gain_db = MUSIC_DEFAULT_DB[spec.source]
    spec.volume = volume
    return spec


class Focus(BaseModel):
    """Главный предмет ролика: как его назвать и где он звучит."""

    model_config = ConfigDict(extra="forbid")

    name: str
    words: list[int] = []


class Brief(BaseModel):
    """Замысел режиссёра: о чём ролик и что в нём главное.

    Пишет его `direct` первым делом, до блоков: по нему он сам выбирает главные
    слова субтитров, а следующие вызовы (графика, вставки) получают его текстом
    и ставят стикер и картинку на главный предмет, а не на первое попавшееся
    существительное.
    """

    model_config = ConfigDict(extra="forbid")

    topic: str = ""
    focus: list[Focus] = []

    def as_prompt(self) -> str:
        """Замысел строкой для промптов графики и вставок."""
        lines = [f"тема — {self.topic}" if self.topic else "тема не названа"]
        for n, item in enumerate(self.focus, 1):
            where = ", ".join(str(i) for i in item.words) or "не названы"
            lines.append(f"{n}. {item.name} (слова: {where})")
        return "\n".join(lines)


class EDL(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    source_duration: float
    words: list[Word]  # заполняет Python, не LLM
    cuts: list[Cut]
    captions: list[CaptionBlock]
    # В исходнике уже есть вшитые субтитры (ролик смонтирован до нас или снят с
    # экрана) — свои поверх них не рисуем, `captions` пуст. Тот же флаг ставит
    # выключенная галочка «Субтитры» (`options.apply_captions`). Он лежит в листе:
    # перерендер обязан дать то же видео и не требовать блоков на каждое слово.
    source_captions: bool = False
    broll: list[Broll] = []
    sfx: list[Sfx] = []
    music: Music | None = None
    # Умолчание из конфига, а не зашитое «glass» (дефект №5): лист, собранный без
    # явной темы, обязан получить ту же тему, что и новый пользователь.
    # `default_factory` — чтобы значение читалось при создании листа, а не при
    # импорте модуля.
    preset: str = Field(default_factory=lambda: default_settings.default_preset)
    # Шрифт субтитра поверх темы — выбор пользователя (`core.options.FONTS`).
    # Лежит в листе по тому же инварианту 4, что и заголовок ниже: перерендер
    # получает РОВНО лист, и шрифт, оставшийся в опциях задачи, до него бы не
    # доехал — сохранённый лист дал бы другое видео. `None` и `"theme"` значат
    # одно и то же: шрифт, задуманный темой.
    font: str | None = None
    # Заголовок ролика — текст ТИТРА первых секунд (STYLE_PLAN §5). Пишет его
    # `make_metadata`, рисует `render_plan` третьим регистром субтитра, если тема
    # титр просит (`caption.title_card`).
    #
    # Почему здесь, а не в метаданных задачи. Инвариант 4: перерендер
    # сохранённого листа обязан давать то же видео. Перерендер (`rerender_job`,
    # `process_from_edl`) получает РОВНО EDL и больше ничего — ни метаданных, ни
    # транскрипта, ни LLM, — поэтому всё, что должно пережить его, обязано лежать
    # в листе. Заголовок живёт в `jobs.edl` вместе с резами и блоками и
    # восстанавливается оттуда, а не сочиняется заново: второй вызов LLM дал бы
    # другой заголовок и другое видео из того же листа.
    #
    # `None` — лист без титра: сохранённый до появления поля, собранный без LLM
    # или с темой, которая титра не просит. Такой лист обязан рендериться ровно
    # как раньше, и рендерится: нет текста — нет блока.
    title: str | None = None
    # Замысел режиссёра (`Brief`). `None` — лист собран без LLM или до появления
    # поля: графика и вставки тогда определяют тему сами.
    brief: Brief | None = None
    # Режим «Два видео»: до этой секунды ВЫХОДНОГО таймлайна кадр поделён —
    # сверху второе видео пользователя, снизу говорящий, — после неё нижнее
    # раскрыто на весь экран. В листе по той же причине, что и `title`:
    # перерендер получает ровно лист и обязан собрать ту же склейку, а момент
    # выбран по границам субтитров, которых у перерендера под рукой нет.
    # `None` — обычный ролик из одного видео.
    split_until: float | None = None
    # Графика поверх ролика (`core/overlay_models.py`): плашки, стикеры, декор,
    # сцены. Как и остальной лист — только номера слов; времена и места считает
    # `core/overlays.py`. `None` — графики нет, ролик прежний. В листе, чтобы
    # перерендер повторил ровно ту же графику, не спрашивая модель заново.
    visuals: Visuals | None = None
    # Editorial Pop is authored directly on the rendered timeline. Its saved
    # segments fingerprint makes it impossible to accidentally reuse its old
    # timings if the source cut or the cut switch changes after generation.
    editorial_scenes: list[EditorialScene] = Field(default_factory=list)
    editorial_timeline: list[tuple[float, float, float]] | None = None
    # Движение камеры в рендере (`core/camera.py`): медленный наезд внутри плана
    # и укрупнение на резе там, где кроп его дать не смог. В листе по инварианту
    # 4: галочка «Движение камеры» живёт в опциях задачи, а перерендер получает
    # ровно лист. У листов, сохранённых до появления поля, камера включена — их
    # смена крупности на резах и так была решением «камера есть».
    camera: bool = True

    @model_validator(mode="before")
    @classmethod
    def _drop_stock_leftovers(cls, data: Any) -> Any:
        """Листы, сохранённые до снятия стока, обязаны читаться и сейчас.

        У вставок тех времён были поля `kind` и `asset_start`, а вставка с
        `kind: "video"` была клипом Pexels. Клипы рендерер больше не играет,
        поэтому такая вставка выпадает из листа целиком; у картинок лишние поля
        просто срезаются. Без этого `extra="forbid"` ронял бы перерендер любого
        старого ролика с вставкой.
        """
        if not isinstance(data, dict) or not isinstance(data.get("broll"), list):
            return data
        broll = []
        for item in data["broll"]:
            if isinstance(item, dict):
                if item.get("kind") == "video":
                    continue
                item = {k: v for k, v in item.items() if k not in ("kind", "asset_start")}
            broll.append(item)
        return {**data, "broll": broll}

    # ---------------------------------------------------------------- удобные срезы
    @property
    def kept_cuts(self) -> list[Cut]:
        return [c for c in self.cuts if c.kept]

    @property
    def out_duration(self) -> float:
        """Длительность результата: сумма оставленных кусков (или весь исходник)."""
        kept = self.kept_cuts
        if not kept:
            return self.source_duration
        return sum(c.duration for c in kept)

    def word_by_idx(self, idx: int) -> Word | None:
        if 0 <= idx < len(self.words) and self.words[idx].idx == idx:
            return self.words[idx]
        for w in self.words:
            if w.idx == idx:
                return w
        return None

    def timeline(self) -> "Timeline":
        return Timeline(self.kept_cuts, self.source_duration)

    def set_editorial_scenes(
        self, scenes: Sequence[EditorialScene], *, apply_cuts: bool,
    ) -> None:
        """Store generated scenes with the exact rendered timeline they describe."""
        self.editorial_scenes = [scene.model_copy(deep=True) for scene in scenes]
        tl = self.timeline() if apply_cuts else Timeline([], self.source_duration)
        self.editorial_timeline = list(tl.segments) if self.editorial_scenes else None

    def clear_editorial_scenes(self) -> None:
        self.editorial_scenes = []
        self.editorial_timeline = None

    def editorial_for_timeline(self, timeline: "Timeline") -> list[EditorialScene]:
        """Fail closed for unbound or stale output-time scenes."""
        if self.editorial_timeline is None or self.editorial_timeline != timeline.segments:
            return []
        return self.editorial_scenes


# --------------------------------------------------------------------------- таймлайн


class Timeline:
    """Пересчёт времени исходника во время результата после вырезания кусков.

    Рендерер получает уже пересчитанные тайминги: он ничего не решает (§0).
    """

    def __init__(self, kept: Iterable[Cut], source_duration: float) -> None:
        segs = sorted((c for c in kept), key=lambda c: c.src_in)
        self.segments: list[tuple[float, float, float]] = []  # (src_in, src_out, out_start)
        acc = 0.0
        for c in segs:
            if c.duration <= 0:
                continue
            self.segments.append((c.src_in, c.src_out, acc))
            acc += c.duration
        if not self.segments:
            self.segments = [(0.0, source_duration, 0.0)]
            acc = source_duration
        self.duration = acc

    def map(self, t: float, *, clamp: bool = True) -> float | None:
        """src-время → out-время. None, если точка попала в вырезанный кусок."""
        for src_in, src_out, out_start in self.segments:
            if src_in <= t <= src_out:
                return out_start + (t - src_in)
        if not clamp:
            return None
        # Точка в дырке: прижимаем к ближайшей границе, чтобы субтитр не пропал.
        best: tuple[float, float] | None = None
        for src_in, src_out, out_start in self.segments:
            for edge, out_edge in ((src_in, out_start), (src_out, out_start + (src_out - src_in))):
                d = abs(t - edge)
                if best is None or d < best[0]:
                    best = (d, out_edge)
        return best[1] if best else None

    def keeps(self, t: float) -> bool:
        return any(src_in <= t <= src_out for src_in, src_out, _ in self.segments)

    def word_window(self, w: Word) -> tuple[float, float] | None:
        """Окно слова на выходном таймлайне. None — слово вырезано."""
        if not self.keeps(w.mid):
            return None
        a = self.map(w.start)
        b = self.map(w.end)
        if a is None or b is None:
            return None
        if b <= a:
            b = a + 0.04
        return (a, b)


def broll_window(
    word: tuple[float, float], duration: float, total: float | None = None
) -> tuple[float, float]:
    """Окно вставки `(start, end)` на выходном таймлайне по окну её слова.

    Одна формула на всех, кто спрашивает «когда на экране картинка»: сборка
    плана, расстановка графики (`overlays`, `overlay_rules`), звук. Вход — за
    `BROLL_LEAD` до слова (но не раньше нуля), длина — `duration` от входа; если
    слово длиннее, вставка держится до его конца плюс `BROLL_HOLD`, но не дольше
    `BROLL_SPAN_MAX`. `total` — длина ролика: за его конец окно не выходит.
    """
    start = max(0.0, word[0] - BROLL_LEAD)
    end = max(start + duration, min(word[1] + BROLL_HOLD, start + BROLL_SPAN_MAX))
    if total is not None:
        end = min(end, total)
    return start, max(start, end)


# --------------------------------------------------------------------------- валидатор


class EDLValidationError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def kept_word_indices(edl: EDL) -> list[int]:
    """Слова, которые остались в ролике после нарезки, в порядке следования."""
    tl_cuts = edl.kept_cuts
    if not tl_cuts:
        return [w.idx for w in edl.words]
    segs = sorted(((c.src_in, c.src_out) for c in tl_cuts))
    out: list[int] = []
    for w in edl.words:
        m = w.mid
        if any(a <= m <= b for a, b in segs):
            out.append(w.idx)
    return out


def validate_edl(edl: EDL, *, strict_coverage: bool = True) -> list[str]:
    """Семантическая валидация (§3). Возвращает список ошибок; пустой список = ок."""
    errors: list[str] = []

    # --- words: индексы должны совпадать с позицией, иначе ссылки LLM разъедутся
    for pos, w in enumerate(edl.words):
        if w.idx != pos:
            errors.append(f"words[{pos}].idx={w.idx}, ожидалось {pos}")
            break
        if w.end < w.start:
            errors.append(f"word {w.idx}: end < start")
            break
    known = {w.idx for w in edl.words}

    # --- cuts: отсортированы, не пересекаются, внутри исходника
    prev_out = -1e9
    for i, c in enumerate(edl.cuts):
        if c.src_out <= c.src_in:
            errors.append(f"cuts[{i}]: src_out <= src_in ({c.src_in}..{c.src_out})")
        if c.src_in < -1e-6 or c.src_out > edl.source_duration + 0.5:
            errors.append(
                f"cuts[{i}]: выход за пределы исходника "
                f"({c.src_in:.2f}..{c.src_out:.2f} vs 0..{edl.source_duration:.2f})"
            )
        if c.src_in < prev_out - 1e-6:
            errors.append(f"cuts[{i}]: пересекается с предыдущим (src_in={c.src_in:.2f})")
        prev_out = max(prev_out, c.src_out)

    if edl.cuts and not edl.kept_cuts:
        errors.append("cuts: не осталось ни одного kept-куска, рендерить нечего")

    # --- captions: каждый word_idx существует, порядок строго возрастает, без дублей
    flat: list[int] = []
    for bi, block in enumerate(edl.captions):
        if not (BLOCK_MIN_WORDS <= len(block.words) <= BLOCK_MAX_WORDS):
            errors.append(
                f"captions[{bi}]: {len(block.words)} слов, допустимо "
                f"{BLOCK_MIN_WORDS}..{BLOCK_MAX_WORDS}"
            )
        accents = [cw for cw in block.words if cw.emphasis != Emphasis.NONE]
        if len(accents) > 1:
            errors.append(f"captions[{bi}]: {len(accents)} акцентных слов, допустимо не больше 1")
        # Правила регистра (§1.4.1). Раньше они были записаны через ДЛИНУ, и из
        # этого выходило, что золото теряет любой верхний блок. Теперь длина
        # связана с регистром только в одну сторону — длинный блок бывает лишь
        # тихим, потому что кеглем плаката такая строка уезжает за кадр, — а
        # обратное неверно: наверху стоят оба регистра, и плакат наверху остаётся
        # плакатом со своим золотым словом (эталон, 9.2-12.0 с).
        quiet = block.quiet_register()
        if len(block.words) > BLOCK_POSTER_MAX_WORDS and not quiet:
            errors.append(
                f"captions[{bi}]: {len(block.words)} слов в плакате — больше "
                f"{BLOCK_POSTER_MAX_WORDS} слов бывает только у тихого регистра "
                f'(quiet=true, position="top")'
            )
        if quiet:
            # Две приметы тихого регистра, обе замерены: он висит наверху и в
            # нём нет ни одного выделенного слова. Мелкое золото у левого края —
            # не иерархия, а пятно, и в эталоне его нет ни на одном кадре.
            if block.position != "top":
                # Причину называем ту, по которой регистр и оказался тихим:
                # заявку режиссёра или длину. Текст ошибки уезжает модели на
                # ретрае, и «блок объявлен тихим» с «блок длиннее плаката» —
                # разные правки с её стороны.
                why = (
                    "объявлен тихим"
                    if block.quiet
                    else (
                        f"длиннее {BLOCK_POSTER_MAX_WORDS} слов, а столько бывает "
                        f"только у тихого регистра"
                    )
                )
                errors.append(
                    f"captions[{bi}]: блок {why}, но стоит в position="
                    f'{block.position!r} — тихого блока вне верха (position="top") '
                    f"в эталоне нет"
                )
            if accents:
                errors.append(
                    f"captions[{bi}]: тихий регистр и акцент — у тихого блока "
                    f"выделенного слова нет вообще, акцент живёт в плакате "
                    f"до {BLOCK_POSTER_MAX_WORDS} слов"
                )
        # Стекло на тихом блоке — противоречие в самой заявке (§1.4.1: «плашка:
        # нет»). Спрашиваем только ОБЪЯВЛЕННЫЙ регистр: у необъявленного он
        # угадан, а не заявлен, и стекло на нём всё равно не рисуется —
        # `Quiet.preset` гасит панель вместе с её хромом.
        if block.quiet and block.panel:
            errors.append(
                f"captions[{bi}]: тихий регистр с плашкой — матовое стекло носит "
                f"только плакат"
            )
        if block.item:
            if len(block.words) > LIST_ITEM_MAX_WORDS:
                errors.append(
                    f"captions[{bi}]: пункт списка из {len(block.words)} слов — в "
                    f"плашку помещается не больше {LIST_ITEM_MAX_WORDS}"
                )
            if accents or block.quiet or block.panel or block.anchor_track is not None:
                errors.append(
                    f"captions[{bi}]: пункт списка — отдельный класс блока: у него "
                    f"нет выделенного слова, стекла, привязки к голове, и он не тихий"
                )
        for cw in block.words:
            if cw.word_idx not in known:
                errors.append(f"captions[{bi}]: word_idx={cw.word_idx} отсутствует в words")
            flat.append(cw.word_idx)

    runs = list_runs(edl.captions)
    for run in runs:
        if not (LIST_MIN_ITEMS <= len(run) <= LIST_MAX_ITEMS):
            errors.append(
                f"captions[{run[0]}]: список из {len(run)} пунктов подряд, допустимо "
                f"{LIST_MIN_ITEMS}..{LIST_MAX_ITEMS} — одиночный пункт списком не бывает"
            )
    if len(runs) > LIST_MAX:
        errors.append(
            f"captions: {len(runs)} списков из пунктов, допустимо не больше {LIST_MAX}"
        )

    anchored = sum(1 for b in edl.captions if b.anchor_track is not None)
    if anchored > ANCHOR_TRACK_MAX:
        errors.append(
            f"captions: {anchored} блоков привязано к треку лица, "
            f"допустимо не больше {ANCHOR_TRACK_MAX}"
        )

    panelled = sum(1 for b in edl.captions if b.panel)
    if panelled > PANEL_MAX:
        errors.append(
            f"captions: {panelled} блоков с плашкой, допустимо не больше {PANEL_MAX}"
        )

    if len(flat) != len(set(flat)):
        dupes = sorted({i for i in flat if flat.count(i) > 1})[:5]
        errors.append(f"captions: слова повторяются в нескольких блоках: {dupes}")
    if any(b <= a for a, b in zip(flat, flat[1:])):
        errors.append("captions: порядок слов нарушен (индексы должны строго возрастать)")

    if strict_coverage and not edl.source_captions:
        expected = kept_word_indices(edl)
        missing = [i for i in expected if i not in set(flat)]
        extra = [i for i in flat if i not in set(expected)]
        if missing:
            errors.append(f"captions: слова не попали ни в один блок: {missing[:8]}")
        if extra:
            errors.append(f"captions: слова из вырезанных кусков попали в блоки: {extra[:8]}")

    # --- broll: жёсткий потолок по количеству и по плотности
    cap = broll_cap(edl.out_duration)
    if len(edl.broll) > cap:
        errors.append(
            f"broll: {len(edl.broll)} штук при потолке {cap} "
            f"(1 на {BROLL_WINDOW:.0f} с, {BROLL_BASE} + 1 за минуту, максимум {BROLL_MAX})"
        )
    tl = edl.timeline()
    stamps: list[float] = []
    for i, b in enumerate(edl.broll):
        if b.word_idx not in known:
            errors.append(f"broll[{i}]: word_idx={b.word_idx} отсутствует в words")
            continue
        w = edl.word_by_idx(b.word_idx)
        assert w is not None
        win = tl.word_window(w)
        if win is None:
            errors.append(f"broll[{i}]: привязан к вырезанному слову {b.word_idx}")
            continue
        stamps.append(win[0])
    stamps.sort()
    for a, b_ in zip(stamps, stamps[1:]):
        if b_ - a < BROLL_WINDOW - 1e-6:
            errors.append(f"broll: две картинки ближе {BROLL_WINDOW:.0f} с ({a:.1f} и {b_:.1f})")
            break

    # --- sfx
    for i, s in enumerate(edl.sfx):
        if s.at_word_idx not in known:
            errors.append(f"sfx[{i}]: word_idx={s.at_word_idx} отсутствует в words")

    # --- монотонность слов: тайминги — единственный источник правды о времени,
    # и если они врут, подсветка уезжает на слово. Проверка здесь, а не только в
    # тесте: сломанный ASR должен ронять валидацию, а не тихо ехать в рендер.
    for i in range(len(edl.words) - 1):
        cur, nxt = edl.words[i], edl.words[i + 1]
        if cur.end > nxt.start + 1e-6:
            errors.append(
                f"words[{i}]: конец {cur.end:.3f} позже начала следующего {nxt.start:.3f}"
            )
            break

    return errors


def assert_valid(edl: EDL, *, strict_coverage: bool = True) -> None:
    errs = validate_edl(edl, strict_coverage=strict_coverage)
    if errs:
        raise EDLValidationError(errs)
