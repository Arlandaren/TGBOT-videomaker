"""Редактор сцен: что из монтажного листа показать человеку и как применить его правки.

Сцена редактора — блок субтитров листа (`CaptionBlock`): его текст, слова,
место и размер текста, картинка поверх. Человек правит сцены в приложении,
сюда приходит словарь правок, отсюда выходит НОВЫЙ лист — версия ролика
собирается из него тем же путём, что перерендер, без распознавания и без LLM.

Здесь только данные: ни базы, ни файлов, ни времени. Поэтому всё проверяется
тестами без стенда (`tests/test_edit.py`).

Что правка может и чего не может.

* Текст сцены меняет ТЕКСТ слов, а не их число и не их время: слово в листе —
  это ещё и отрезок звука, и резы, вставки, звуки и графика ссылаются на слова
  по номерам. Новых слов больше, чем было, — хвост уезжает в последнее слово;
  меньше — лишние слова в кадре просто не показываются (звучать продолжают).
* «Вырезать слова» убирает слова из ролика совсем: из кадра и из звука.
* «Вырезать кусок» (`trim`) убирает отрезок времени, заданный человеком в
  секундах ролика с точностью до миллисекунды, — паузу, лишний кадр, кусок без
  слов. Слово, большая часть которого попала в кусок, уходит из субтитров
  вместе со своей картинкой. Владелец 10.12.2026: «в редакции вручную убирать
  кадры на видео, именно секунды или миллисекунды».
* Правила режиссёра (не больше двух картинок, одно выделенное слово) писались
  для модели. Человеку они не указ, кроме тех, без которых кадр ломается.
* Речь, у которой своего текста в кадре нет, — тоже сцены, «скрытые»
  (`_ghosts`). Так бывает у ролика со вшитыми субтитрами исходника, с
  выключенной галочкой «Субтитры» и после стёртого текста сцены. Без них
  редактор такого ролика был пуст (04.12.2026), а в скрытой сцене можно всё то
  же: вырезать слова, поставить фото, показать или написать текст.
* Исправленное слово расходится по ролику (`_spread_fixes`). Кирилл
  13.12.2026: «вместо C S добавил… здесь поменял, а там сверху не поменял» —
  плашка доски «Магазин CJ» осталась с ослышкой. Замена «было → стало» из
  текста сцены ложится целым словом в плашки, заголовки, пункты сцен и
  заголовок ролика и в то же слово в других сценах. Расходятся только
  названия — слово с латиницей или цифрами, слово, которое во всей речи пишется
  с большой буквы: переписанная фраза («CJ на третьем» → «SJ 3 этаж») иначе
  дала бы «на → 3» во всех плашках. Исправления прошлых версий тоже
  расходятся: слова сверяются с исходным роликом (`origin`), номера слов в
  версиях те же.
* «Оформление» (`drop_layouts`) убирает смену раскладки кадра — смену фона,
  доску, лист, рамку телефона (`edl.visuals.scenes`) — вместе с её
  содержимым: на эти секунды остаётся обычный кадр. Кирилл 11.12.2026: «белый
  фон появляется… я не смогу его вообще убрать».
* Громкость музыки (`music`): `quiet` — тише на `MUSIC_STEP_QUIET` дБ, `loud` —
  громче на `MUSIC_STEP_LOUD`, `off` — без музыки, `on` — вернуть выключенную
  (`MUSIC_DEFAULT_DB`). Шаг считается от громкости этой версии: «тише» дважды —
  ещё тише. Выключенная музыка остаётся в листе
  подложкой с громкостью `MUSIC_MUTE_DB`: так её не вернёт ни трек темы, ни звук
  рилса, который версия снова скачивает у исходной задачи.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

from src.core.edl import (
    BLOCK_MAX_WORDS,
    BLOCK_POSTER_MAX_WORDS,
    EDL,
    MUSIC_DEFAULT_DB,
    MUSIC_MUTE_DB,
    MUSIC_VOLUME_DEFAULT,
    music_gain_db,
    music_muted,
    set_music_volume,
    LIST_MIN_ITEMS,
    Broll,
    BrollAnim,
    CaptionBlock,
    CaptionWord,
    Cut,
    Music,
    ScenePhoto,
    Timeline,
    Word,
    list_runs,
)

POSITIONS = ("auto", "top", "center", "bottom")
SIZES = ("s", "m", "l")
# Длина текста одной сцены и заголовка ролика. Сцена — до восьми слов; предел
# стоит от случайно вставленного абзаца, а не от длинной фразы.
MAX_SCENE_TEXT = 160
MAX_TITLE = 80
# Карточка длится всего 1.5–2.5 с, серия делит это время между снимками.
MAX_SCENE_PHOTOS = 6
# Пауза после вырезанного слова уходит вместе с ним, если она короче этого:
# иначе на месте слова остаётся двойная тишина — до него и после.
SWALLOW_GAP = 0.5
# Кусок короче этого после вырезания слова не оставляем: это не кадр, а вспышка.
MIN_PIECE = 0.08
# Своя картинка стоит в кадре столько, сколько звучит сцена, в пределах обычной
# карточки (`pipeline.broll.FULLSCREEN_SECONDS`).
MEDIA_MIN, MEDIA_MAX = 1.5, 2.5
# Между своими картинками — зазор: две карточки разом рендерер не разводит.
MEDIA_GAP = 0.3
# Скрытая сцена — до стольких слов подряд; пауза длиннее `GHOST_GAP` или конец
# фразы начинают новую. Мера та же, что у обычного блока субтитров.
GHOST_WORDS = 4
GHOST_GAP = 0.6
# «Вырезать кусок»: короче этого — не кусок, а дрожь пальца (кадр при 25 к/с —
# 0.04 с). Кусков на версию — не больше `TRIM_MAX`.
TRIM_MIN = 0.04
TRIM_MAX = 30
# Громкость музыки: шаги «тише» и «громче», дБ к громкости версии, и пределы,
# за которые шаги не уводят. Голос важнее: громче подложка ставится на мало.
MUSIC_STEP_QUIET = -6.0
MUSIC_STEP_LOUD = 4.0
MUSIC_GAIN_MIN = -40.0
MUSIC_GAIN_MAX = 6.0


class EditError(ValueError):
    """Правку нельзя применить. `code` — ключ фразы для человека (`api.edit_*`)."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        super().__init__(detail or code)


def _timeline(edl: EDL, apply_cuts: bool) -> Timeline:
    return edl.timeline() if apply_cuts else Timeline([], edl.source_duration)


def _movable(block: CaptionBlock) -> bool:
    """Можно ли переставить текст сцены. Пункт списка стоит в своей плашке, а
    длинный тихий блок бывает только наверху: кеглем плаката он не влезет."""
    if block.item:
        return False
    return not (block.quiet_register() and len(block.words) > BLOCK_POSTER_MAX_WORDS)


def _ghosts(edl: EDL, tl: Timeline) -> list[list[int]]:
    """Скрытые сцены: слова, которые в ролике звучат, а в блоки субтитров не входят.

    Группа — номера слов подряд. Слово ВНУТРИ блока (между его первым и
    последним) сюда не идёт, даже если в кадре не показано: его место в блоке,
    и свой блок на нём нарушил бы порядок слов листа. Группы зависят только от
    листа, поэтому имя сцены `w<первое слово>` одно и то же при показе и при
    приёме правок.
    """
    covered: set[int] = set()
    for block in edl.captions:
        if block.words:
            covered.update(range(block.words[0].word_idx, block.words[-1].word_idx + 1))
    groups: list[list[int]] = []
    current: list[int] = []
    prev = None
    for word in edl.words:
        if word.idx in covered or tl.word_window(word) is None:
            if current:
                groups.append(current)
                current = []
            prev = None
            continue
        if current and prev is not None and (
            len(current) >= GHOST_WORDS
            or word.start - prev.end >= GHOST_GAP
            or prev.text.rstrip()[-1:] in ".!?…"
        ):
            groups.append(current)
            current = []
        current.append(word.idx)
        prev = word
    if current:
        groups.append(current)
    return groups


def scenes_of(edl: EDL, *, apply_cuts: bool) -> list[dict[str, Any]]:
    """Сцены ролика для редактора, по порядку. Времена — на таймлайне результата.

    `i` — имя сцены в правках: номер блока в листе, а у скрытой сцены (речь
    без текста в кадре, `hidden`) — `w<номер первого слова>`. Блок, все слова
    которого вырезаны нарезкой, сценой не становится — в ролике его нет.
    """
    tl = _timeline(edl, apply_cuts)
    by_idx = {w.idx: w for w in edl.words}
    out: list[dict[str, Any]] = []
    entries: list[tuple[Any, CaptionBlock, bool]] = [(bi, block, False) for bi, block in enumerate(edl.captions)]
    for group in _ghosts(edl, tl):
        entries.append((f"w{group[0]}", CaptionBlock(words=[CaptionWord(word_idx=i) for i in group]), True))
    for bi, block, hidden in entries:
        shown = []
        for cw in block.words:
            word = by_idx.get(cw.word_idx)
            window = tl.word_window(word) if word is not None else None
            if word is not None and window is not None:
                shown.append((cw, word, window))
        if not shown:
            continue
        ids = {cw.word_idx for cw, _, _ in shown}
        media = next((b for b in edl.broll if b.word_idx in ids), None)
        out.append(
            {
                "i": bi,
                "start": round(shown[0][2][0], 3),
                "end": round(shown[-1][2][1], 3),
                "text": " ".join(w.text for _, w, _ in shown),
                "words": [
                    {"idx": w.idx, "text": w.text, "em": cw.emphasis.value != "none"}
                    for cw, w, _ in shown
                ],
                "position": block.position,
                "size": block.size,
                "movable": _movable(block),
                # Текста этой сцены в кадре нет: карточка показывает речь.
                "hidden": hidden,
                "photo_keys": media.photo_keys if media else [],
                "media": (
                    {
                        # Слово, на котором картинка появляется, — подпись «На картинке».
                        "word": by_idx[media.word_idx].text,
                        "custom": bool(media.asset_key),
                    }
                    if media is not None
                    else None
                ),
            }
        )
    out.sort(key=lambda scene: scene["start"])
    return out


def layouts_of(edl: EDL, *, apply_cuts: bool) -> list[dict[str, Any]]:
    """Смены раскладки кадра (`edl.visuals.scenes`) на таймлайне результата.

    `n` — номер сцены в листе, его и присылает правка `drop_layouts`. Сцена,
    целиком попавшая под нарезку, в ролике не видна и здесь не показывается.
    """
    if edl.visuals is None:
        return []
    tl = _timeline(edl, apply_cuts)
    by_idx = {w.idx: w for w in edl.words}
    out: list[dict[str, Any]] = []
    for n, scene in enumerate(edl.visuals.scenes):
        windows = [
            window for idx in range(scene.word_from, scene.word_to + 1)
            if (word := by_idx.get(idx)) is not None and (window := tl.word_window(word))
        ]
        if not windows:
            continue
        out.append(
            {
                "n": n,
                "layout": scene.layout,
                "start": round(windows[0][0], 3),
                "end": round(windows[-1][1], 3),
                "heading": scene.heading,
            }
        )
    return out


def music_of(edl: EDL) -> dict[str, Any] | None:
    """Музыка версии для «Общих»: есть ли она и не выключена ли. `None` — нет."""
    if edl.music is None:
        return None
    off = music_muted(edl.music)
    return {"source": edl.music.source, "off": off,
            "volume": 0 if off else (edl.music.volume if edl.music.volume is not None else MUSIC_VOLUME_DEFAULT)}


def _tokens(text: Any, limit: int) -> list[str]:
    if not isinstance(text, str):
        raise EditError("edit_bad", "текст сцены — строка")
    text = " ".join(text.split())
    if len(text) > limit:
        raise EditError("edit_text_long", f"текст длиннее {limit} знаков")
    return text.split(" ") if text else []


def _spread(count: int, slots: int) -> list[int]:
    """Какие `count` из `slots` мест занять, чтобы текст шёл через всю сцену:
    первое и последнее — всегда, остальные равномерно между ними."""
    if count >= slots:
        return list(range(slots))
    if count == 1:
        return [0]
    return sorted({round(i * (slots - 1) / (count - 1)) for i in range(count)})


_EDGE = re.compile(r"^[^\w]+|[^\w]+$")


def _core(token: str) -> str:
    """Слово без знаков по краям: «CJ,» → «CJ»."""
    return _EDGE.sub("", token)


def _fixes(old: list[str], new: list[str]) -> list[tuple[str, str]]:
    """Какие слова человек исправил: пары «было → стало» без знаков по краям.

    Слова сопоставляются выравниванием, а не по номеру: вставленное или
    стёртое слово не должно превращать всё после него в «исправления».
    Исправление — только замена слово в слово, а не дописанная фраза.
    """
    a = [_core(t).lower() for t in old]
    b = [_core(t).lower() for t in new]
    out: list[tuple[str, str]] = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "replace" and i2 - i1 == j2 - j1:
            for x, y in zip(old[i1:i2], new[j1:j2]):
                was, now = _core(x), _core(y)
                if was and now and was.lower() != now.lower():
                    out.append((was, now))
    return out


def _cased(sample: str, word: str) -> str:
    """`word` в регистре `sample`: на плашке капсом — капсом."""
    letters = [c for c in sample if c.isalpha()]
    if len(letters) > 1 and all(c.isupper() for c in letters):
        return word.upper()
    if letters and sample[0].isupper():
        return word[:1].upper() + word[1:]
    return word


def _swap(text: str, was: str, now: str) -> str:
    """Заменить слово `was` целым словом, без учёта регистра, в регистре места."""
    pattern = re.compile(rf"(?<!\w){re.escape(was)}(?!\w)", re.IGNORECASE)
    return pattern.sub(lambda m: _cased(m.group(0), now), text)


def _name_like(word: str, everywhere: list[str]) -> bool:
    """Название, а не обычное слово: латиница или цифры (бренд, «SJ», «2+1»),
    либо слово, которое во всей речи пишется с большой буквы (имя)."""
    if re.search(r"[A-Za-z0-9]", word):
        return True
    return bool(everywhere) and all(w[:1].isupper() for w in everywhere)


def _spread_fixes(new: EDL, fixes: list[tuple[str, str]], edited: set[int], *, title_typed: bool) -> None:
    """Разнести исправленные названия по надписям ролика и по другим сценам."""
    if not fixes:
        return
    by_key: dict[str, list[str]] = {}
    for w in new.words:
        by_key.setdefault(_core(w.text).lower(), []).append(_core(w.text))
    for was, now in dict.fromkeys(fixes):
        if not (_name_like(was, by_key.get(was.lower(), [])) or re.search(r"[A-Za-z0-9]", now)):
            continue
        if new.visuals is not None:
            for o in new.visuals.overlays:
                if o.text:
                    o.text = _swap(o.text, was, now)
            for sc in new.visuals.scenes:
                if sc.heading:
                    sc.heading = _swap(sc.heading, was, now)
                for item in sc.items:
                    if item.text:
                        item.text = _swap(item.text, was, now)
        if new.title and not title_typed:
            new.title = _swap(new.title, was, now)
        for w in new.words:
            if w.idx not in edited and _core(w.text).lower() == was.lower():
                w.text = _swap(w.text, was, now)


def _carve(cuts: list[Cut], holes: list[tuple[float, float]]) -> list[Cut]:
    """Вырезать отрезки из оставленных кусков: кусок делится на «до» и «после»."""
    out: list[Cut] = []
    for cut in cuts:
        if not cut.kept:
            out.append(cut)
            continue
        pieces = [(cut.src_in, cut.src_out)]
        for a, b in holes:
            fresh: list[tuple[float, float]] = []
            for p_in, p_out in pieces:
                if b <= p_in or a >= p_out:
                    fresh.append((p_in, p_out))
                    continue
                if a - p_in >= MIN_PIECE:
                    fresh.append((p_in, a))
                if p_out - b >= MIN_PIECE:
                    fresh.append((b, p_out))
            pieces = fresh
        for n, (p_in, p_out) in enumerate(pieces):
            # Первый кусок остаётся тем, чем был (зацепка остаётся зацепкой),
            # продолжения — обычные оставленные куски той же крупности.
            reason = cut.reason if n == 0 and abs(p_in - cut.src_in) < 1e-6 else "keep"
            out.append(Cut(src_in=round(p_in, 3), src_out=round(p_out, 3), reason=reason, framing=cut.framing))
    return out


def apply_edits(
    edl: EDL, edits: dict[str, Any], *, apply_cuts: bool, origin: list[Word] | None = None,
    music_track: Music | None = None,
) -> tuple[EDL, bool]:
    """Правки → лист; любой мусор во входе — `EditError("edit_bad")`, а не 500.

    `origin` — слова исходного ролика (у версии): по ним видно, какие слова
    человек исправил в прошлых версиях.
    `music_track` — проверенный сервером трек из библиотеки, до правок громкости.
    """
    try:
        return _apply_edits(edl, edits, apply_cuts=apply_cuts, origin=origin, music_track=music_track)
    except EditError:
        raise
    except (TypeError, ValueError, KeyError, AttributeError) as e:
        # Сюда попадает то, что не прошло проверку формы: несписок вместо
        # списка, словарь вместо номера слова, `Broll` с негодным полем.
        raise EditError("edit_bad", f"правки не разобрать: {e}") from None


def _out_to_src(tl: Timeline, t: float) -> float:
    """Время результата → время исходника (обратное `Timeline.map`)."""
    for src_in, src_out, out_start in tl.segments:
        if t <= out_start + (src_out - src_in) + 1e-9:
            return src_in + max(0.0, t - out_start)
    src_in, src_out, _ = tl.segments[-1]
    return src_out


def _trims(raw: Any, duration: float) -> list[tuple[float, float]]:
    """Куски «вырезать» из правок: `[[с, по], ...]` в секундах ролика → по порядку,
    слитые там, где касаются. Мусор — `EditError("edit_bad")`."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > TRIM_MAX:
        raise EditError("edit_bad", f"trim — список до {TRIM_MAX} кусков")
    spans: list[tuple[float, float]] = []
    for item in raw:
        pair = [item.get("start"), item.get("end")] if isinstance(item, dict) else item
        if not isinstance(pair, (list, tuple)) or len(pair) != 2 or not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) for v in pair
        ):
            raise EditError("edit_bad", f"кусок {item!r}")
        a, b = max(0.0, float(pair[0])), min(duration, float(pair[1]))
        if not (a == a and b == b) or b - a < TRIM_MIN:  # NaN или пустой кусок
            raise EditError("edit_trim_short", f"кусок {item!r} короче {TRIM_MIN} с")
        spans.append((round(a, 3), round(b, 3)))
    spans.sort()
    merged: list[tuple[float, float]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1] + 1e-3:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def _apply_edits(
    edl: EDL, edits: dict[str, Any], *, apply_cuts: bool, origin: list[Word] | None = None,
    music_track: Music | None = None,
) -> tuple[EDL, bool]:
    """Правки редактора → новый лист. Исходный лист не меняется.

    `edits`: `{"scenes": {"<i>": {"text"?, "cut"?, "position"?, "size"?,
    "media"?, "show"?}}, "title"?, "trim"?, "drop_layouts"?, "music"?}`;
    `drop_layouts` — номера сцен `edl.visuals.scenes` (`layouts_of`), `music` —
    `quiet` | `loud` | `off` | `on`; `trim` — `[[с, по], ...]`
    в секундах ролика, каким его видит человек (таймлайн результата); `media` — `{"op": "remove"}` или
    `{"op": "set", "keys": [...]}` (для старых клиентов — один `key`).
    `show` понимает только скрытая
    сцена (`w<слово>`): её текст встаёт в кадр блоком — как звучит или каким
    его написали в `text`.

    Возвращает лист и новое значение «нарезка применяется»: вырезанное слово
    включает нарезку и у ролика, собранного без неё, — тогда режется ТОЛЬКО
    это слово, а паузы остаются, как человек и просил.
    """
    if not isinstance(edits, dict):
        raise EditError("edit_bad", "правки — словарь")
    scenes = edits.get("scenes", {})
    if scenes is None:
        scenes = {}
    if not isinstance(scenes, dict):
        raise EditError("edit_bad", "scenes — словарь")

    new = edl.model_copy(deep=True)
    by_idx = {w.idx: w for w in new.words}
    tl = _timeline(new, apply_cuts)
    # Куски «вырезать» → секунды исходника. Кусок через уже вырезанное место
    # захватывает его в исходнике целиком — это безвредно: там нечего резать.
    trims = _trims(edits.get("trim"), tl.duration)
    trim_holes = [(_out_to_src(tl, a), _out_to_src(tl, b)) for a, b in trims]
    # Слова, большая часть которых в вырезанном куске, уходят из кадра. Время
    # слова — по таймлайну ролика: на нём человек и ставил кусок.
    trimmed: set[int] = set()
    for word in new.words:
        window = tl.word_window(word)
        if window is None or window[1] <= window[0]:
            continue
        inside = sum(max(0.0, min(window[1], b) - max(window[0], a)) for a, b in trims)
        if inside > 0.5 * (window[1] - window[0]):
            trimmed.add(word.idx)
    dropped: set[int] = set()
    custom: list[Broll] = []
    # Исправленные человеком слова — разойдутся по надписям (`_spread_fixes`):
    # и в прошлых версиях (сверка с исходным роликом), и в этой правке.
    fixes: list[tuple[str, str]] = []
    edited: set[int] = set()
    for old in origin or []:
        now = by_idx.get(old.idx)
        if now is not None and " " not in now.text.strip() and " " not in old.text.strip():
            was, fixed = _core(old.text), _core(now.text)
            if was and fixed and was.lower() != fixed.lower():
                fixes.append((was, fixed))
    ghosts = {f"w{group[0]}": group for group in _ghosts(new, tl)}
    # Скрытые сцены, которым человек дал текст: встанут в лист блоками.
    born: list[CaptionBlock] = []

    for raw_i, change in scenes.items():
        if not isinstance(change, dict):
            raise EditError("edit_bad", f"сцена {raw_i!r}")
        ghost = ghosts.get(raw_i) if isinstance(raw_i, str) else None
        if ghost is not None:
            bi: Any = raw_i
            block = CaptionBlock(words=[CaptionWord(word_idx=i) for i in ghost])
        else:
            try:
                bi = int(raw_i)
            except (TypeError, ValueError):
                raise EditError("edit_bad", f"сцена {raw_i!r}") from None
            if not (0 <= bi < len(new.captions)):
                raise EditError("edit_bad", f"сцена {raw_i!r}")
            block = new.captions[bi]
        ids = [cw.word_idx for cw in block.words]

        cut = change.get("cut") or []
        if not isinstance(cut, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in cut) \
                or not set(cut) <= set(ids):
            raise EditError("edit_bad", f"сцена {bi}: вырезать можно только её слова")
        dropped |= set(cut)
        left = [cw for cw in block.words if cw.word_idx not in dropped]
        # Слова, которых нет в ролике (попали под нарезку), текстом не правятся.
        live = [cw for cw in left if cw.word_idx in by_idx and tl.word_window(by_idx[cw.word_idx])]

        tokens: list[str] | None = None
        if change.get("text") is not None:
            tokens = _tokens(change["text"], MAX_SCENE_TEXT)
            if not tokens:
                left = []
            elif live:
                fixes += _fixes([by_idx[cw.word_idx].text for cw in live], tokens)
                edited |= {cw.word_idx for cw in block.words}
                take = _spread(len(tokens), len(live))
                slots = [live[k] for k in take]
                texts = tokens[: len(slots) - 1] + [" ".join(tokens[len(slots) - 1 :])]
                for cw, text in zip(slots, texts):
                    by_idx[cw.word_idx].text = text
                keep = {cw.word_idx for cw in slots}
                left = [cw for cw in left if cw.word_idx in keep]
        block.words = left
        if ghost is not None and block.words and (tokens or (tokens is None and change.get("show") is True)):
            born.append(block)

        place = change.get("position")
        if place is not None:
            if place not in POSITIONS:
                raise EditError("edit_bad", f"сцена {bi}: место {place!r}")
            if _movable(block) or place == block.position:
                block.position = place
                if place != "auto":
                    # Явное место отменяет привязку к голове: иначе блок всё
                    # равно ездил бы за лицом, а не стоял, где его поставили.
                    block.anchor_track = None
        size = change.get("size")
        if size is not None:
            if size not in SIZES:
                raise EditError("edit_bad", f"сцена {bi}: размер {size!r}")
            block.size = size

        media = change.get("media")
        if media is not None:
            if not isinstance(media, dict) or media.get("op") not in ("remove", "set"):
                raise EditError("edit_bad", f"сцена {bi}: картинка")
            new.broll = [b for b in new.broll if b.word_idx not in ids]
            if media["op"] == "set":
                keys = media.get("keys", [media.get("key")])
                if (not isinstance(keys, list) or not 1 <= len(keys) <= MAX_SCENE_PHOTOS
                        or not all(isinstance(k, str) and k.strip() for k in keys)
                        or ("key" in media and "keys" in media)):
                    raise EditError("edit_bad", f"сцена {bi}: неверный список фото")
                words = [by_idx[cw.word_idx] for cw in live if cw.word_idx not in trimmed]
                if not words:
                    raise EditError("edit_bad", f"сцена {bi}: картинке не к чему привязаться")
                spoken = words[-1].end - words[0].start
                custom.append(
                    Broll(
                        word_idx=words[0].idx,
                        duration=round(min(MEDIA_MAX, max(MEDIA_MIN, spoken)), 2),
                        query="photo",
                        anim=BrollAnim.POP_IN,
                        anchor="card",
                        asset_key=keys[0],
                        extra_photos=[ScenePhoto(asset_key=key) for key in keys[1:]],
                    )
                )

    if "title" in edits and edits["title"] is not None:
        title = " ".join(_tokens(edits["title"], MAX_TITLE))
        new.title = title or None
    _spread_fixes(new, fixes, edited, title_typed=edits.get("title") is not None)

    drop = edits.get("drop_layouts")
    if drop:
        count = len(new.visuals.scenes) if new.visuals is not None else 0
        if not isinstance(drop, list) or not all(
            isinstance(n, int) and not isinstance(n, bool) and 0 <= n < count for n in drop
        ):
            raise EditError("edit_bad", f"оформление {drop!r}")
        gone_scenes = set(drop)
        assert new.visuals is not None
        new.visuals.scenes = [sc for n, sc in enumerate(new.visuals.scenes) if n not in gone_scenes]

    if music_track is not None:
        new.music = music_track.model_copy()
    level = edits.get("music")
    if level is not None:
        if level not in ("quiet", "loud", "off", "on"):
            raise EditError("edit_bad", f"музыка {level!r}")
        if new.music is None:
            raise EditError("edit_bad", "в ролике нет музыки")
        muted = music_muted(new.music)
        base = (MUSIC_DEFAULT_DB[new.music.source] if new.music.gain_db <= MUSIC_MUTE_DB
                else new.music.gain_db if muted else music_gain_db(new.music))
        if level == "off":
            new.music.gain_db = MUSIC_MUTE_DB
            new.music.volume = None
        elif level == "on":
            # Preserve an absolute slider level if the track is already on.
            if muted:
                new.music.gain_db = base
                new.music.volume = None
        else:
            step = MUSIC_STEP_QUIET if level == "quiet" else MUSIC_STEP_LOUD
            new.music.gain_db = round(min(MUSIC_GAIN_MAX, max(MUSIC_GAIN_MIN, base + step)), 1)
            new.music.volume = None

    if "music_volume" in edits:
        if new.music is None:
            raise EditError("edit_bad", "в ролике нет музыки")
        set_music_volume(new.music, edits["music_volume"])

    if trimmed:
        for block in new.captions:
            block.words = [cw for cw in block.words if cw.word_idx not in trimmed]
        for b in born:
            b.words = [cw for cw in b.words if cw.word_idx not in trimmed]
        born = [b for b in born if b.words]

    # Блоки приводятся к тому, что рендерер умеет нарисовать.
    for block in new.captions:
        if block.quiet_register() and block.position != "top":
            if len(block.words) > BLOCK_POSTER_MAX_WORDS:
                block.position = "top"
            else:
                block.quiet = False
    new.captions = [b for b in new.captions if b.words]
    if born:
        new.captions = sorted(new.captions + born, key=lambda b: b.words[0].word_idx)
    for run in list_runs(new.captions):
        if len(run) < LIST_MIN_ITEMS:
            # Список из одного пункта списком не бывает — пункт играет плакатом.
            for bi in run:
                new.captions[bi].item = False
                new.captions[bi].emoji = None
    if any(len(b.words) > BLOCK_MAX_WORDS for b in new.captions):
        raise EditError("edit_bad", "в сцене слишком много слов")

    cut_on = apply_cuts
    if dropped or trim_holes:
        if not apply_cuts or not new.kept_cuts:
            # Ролик собран без нарезки (или резов в листе нет вовсе): режем
            # только то, что вырезал человек, — из цельного исходника.
            new.cuts = [Cut(src_in=0.0, src_out=new.source_duration, reason="keep")]
            cut_on = True
        holes: list[tuple[float, float]] = []
        for idx in sorted(dropped):
            word = by_idx[idx]
            nxt = by_idx.get(idx + 1)
            end = word.end
            if nxt is not None and idx + 1 not in dropped and 0 <= nxt.start - word.end < SWALLOW_GAP:
                end = nxt.start
            if holes and (idx - 1 in dropped or word.start - holes[-1][1] < 1e-3):
                # Соседние вырезанные слова — одна дыра: пауза между ними
                # осталась бы обрывком в десятую секунды.
                holes[-1] = (holes[-1][0], max(holes[-1][1], end))
            else:
                holes.append((word.start, end))
        new.cuts = _carve(new.cuts, holes + trim_holes)
        if not new.kept_cuts:
            raise EditError("edit_empty", "вырезано всё — в ролике ничего не осталось")
        # «Два видео»: момент раскрытия стоит в секундах РЕЗУЛЬТАТА, а вырезанное
        # слово сдвигает всё, что после него. Переводим момент через исходник:
        # старый таймлайн → секунда исходника → новый таймлайн.
        if new.split_until is not None:
            old_tl = _timeline(edl, apply_cuts)
            fresh_tl = _timeline(new, True)
            moved = fresh_tl.map(_out_to_src(old_tl, new.split_until), clamp=True)
            if moved is not None:
                new.split_until = round(min(moved, fresh_tl.duration), 3)

    # Картинки, слово которых вырезано, уходят вместе с ним; свои встают в лист
    # и не наезжают друг на друга и на прежние.
    out_tl = _timeline(new, cut_on)
    gone = dropped | trimmed
    new.broll = [b for b in new.broll if b.word_idx not in gone]
    for item in custom:
        if item.word_idx not in gone:
            new.broll.append(item)
    new.broll.sort(key=lambda b: b.word_idx)
    if new.editorial_scenes and (
        dropped or trim_holes or [w.text for w in new.words] != [w.text for w in edl.words]
        or new.title != edl.title or custom
    ):
        # Editorial scenes refer to exact output seconds and the source speech.
        # Without re-planning, a trim would put old text on the wrong moment;
        # custom user media should also take priority over the pilot graphics.
        new.clear_editorial_scenes()
    # Звуковые акценты (whoosh на входе картинки, swish на укрупнении) стоят на
    # словах. Сменились картинки или резы — расстановка устарела: убранная
    # картинка оставила бы свой whoosh, а своя появилась бы беззвучно. Пустой
    # список сведение расставляет заново той же функцией (`audio_post.plan_sfx`).
    if gone or trim_holes or [b.model_dump() for b in new.broll] != [b.model_dump() for b in edl.broll]:
        new.sfx = []
    busy_until = -1.0
    for item in new.broll:
        window = out_tl.word_window(by_idx[item.word_idx]) if item.word_idx in by_idx else None
        if window is None:
            continue
        if window[0] < busy_until + MEDIA_GAP:
            raise EditError("edit_media_close", "картинки стоят слишком близко друг к другу")
        busy_until = window[0] + item.duration

    return new, cut_on


def changed(before: EDL, after: EDL) -> bool:
    """Отличается ли лист после правок: «Собрать» без изменений ничего не стоит."""
    return before.model_dump() != after.model_dump()
