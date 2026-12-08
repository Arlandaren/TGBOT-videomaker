"""Поведение режиссёра вокруг LLM: приём, один ретрай, фолбэк (§3).

Ключевое требование: что бы модель ни вернула, наружу выходит валидный EDL.
"""

from __future__ import annotations

import pytest

from src.core.config import Settings
from src.core.edl import Word, validate_edl
from src.llm.client import LLMClient
from src.pipeline.director import clean_transcript, direct
from tests.conftest import FakeProvider, result_of


def cfg() -> Settings:
    return Settings(
        _env_file=None,
        sub_max_words=4, sub_max_chars=40, sub_gap_split=0.6, cut_max_gap=0.8,
        llm_provider="deepseek", deepseek_api_key="test",
    )


def words(n: int = 9) -> list[Word]:
    return [Word(idx=i, text=f"сл{i}", start=i * 0.4, end=i * 0.4 + 0.3) for i in range(n)]


def good_plan() -> dict:
    return {
        "hook_end_word": 2,
        "drop_words": [],
        "blocks": [
            {"words": [0, 1, 2], "register": "poster",
             "accent_word": 1, "accent": "accent", "position": "auto", "follow_face": False},
            {"words": [3, 4, 5], "register": "poster",
             "accent_word": None, "accent": None, "position": "auto", "follow_face": False},
            {"words": [6, 7, 8], "register": "poster",
             "accent_word": 8, "accent": "shout", "position": "auto", "follow_face": False},
        ],
    }


def broken_plan() -> dict:
    """Слова 4 и 5 потеряны — валидатор обязан это поймать."""
    return {
        "hook_end_word": None,
        "drop_words": [],
        "blocks": [
            {"words": [0, 1, 2], "register": "poster",
             "accent_word": None, "accent": None, "position": "auto", "follow_face": False},
            {"words": [3, 6, 7, 8], "register": "poster",
             "accent_word": None, "accent": None, "position": "auto", "follow_face": False},
        ],
    }


def client_with(*payloads) -> LLMClient:
    provider = FakeProvider([result_of(p) for p in payloads])
    c = LLMClient(cfg=cfg(), provider=provider)
    c.fake = provider  # type: ignore[attr-defined]
    return c


async def test_good_plan_is_accepted():
    ws = words()
    llm = client_with(good_plan())
    edl = await direct(ws, 4.5, llm=llm, language="ru", cfg=cfg())
    assert validate_edl(edl) == []
    assert [cw.word_idx for b in edl.captions for cw in b.words] == list(range(9))
    assert any(cw.emphasis.value == "shout" for b in edl.captions for cw in b.words)
    assert len(llm.fake.calls) == 1


async def test_broken_plan_triggers_exactly_one_retry():
    ws = words()
    llm = client_with(broken_plan(), good_plan())
    edl = await direct(ws, 4.5, llm=llm, language="ru", cfg=cfg())
    assert validate_edl(edl) == []
    assert len(llm.fake.calls) == 2, "должен быть ровно один ретрай"


async def test_retry_carries_the_validation_error():
    ws = words()
    llm = client_with(broken_plan(), good_plan())
    await direct(ws, 4.5, llm=llm, language="ru", cfg=cfg())
    second = llm.fake.calls[1]["user"]
    assert "Предыдущий ответ не подошёл" in second
    assert "не попали ни в один блок" in second


async def test_two_bad_plans_fall_back_to_deterministic():
    """§3: второй провал → фолбэк, не третья попытка. Ролик всё равно соберётся."""
    ws = words()
    llm = client_with(broken_plan(), broken_plan())
    edl = await direct(ws, 4.5, llm=llm, language="ru", cfg=cfg())
    assert validate_edl(edl) == []
    assert len(llm.fake.calls) == 2
    # Фолбэк не ЧИТАЕТ смысл, но иерархию кегля держит: без неё блок выходит
    # стеной ровного крупного текста (С1 сделал кегль иерархией). Ровно одно
    # слово на блок, выбранное детерминированно, — см. `lead_word`.
    for block in edl.captions:
        assert sum(1 for cw in block.words if cw.emphasis.value != "none") == 1


async def test_the_director_says_whose_edit_it_is():
    """Флаг «лист от модели» ставится по принятому листу, а не по факту вызова.

    Раньше джоб смотрел, был ли вызов `direct`. Он бывает и у фолбэка: модель
    дважды ответила негодным листом, расход записан, монтаж детерминированный —
    а в базе стояло «от модели», и статистика качества режиссёра врала.
    """
    ws = words()

    accepted: dict = {}
    await direct(ws, 4.5, llm=client_with(good_plan()), language="ru", cfg=cfg(), report=accepted)
    assert accepted["from_llm"] is True

    fell_back: dict = {}
    llm = client_with(broken_plan(), broken_plan())
    await direct(ws, 4.5, llm=llm, language="ru", cfg=cfg(), report=fell_back)
    assert len(llm.fake.calls) == 2, "модель вызывалась — и всё равно лист не её"
    assert fell_back["from_llm"] is False

    no_llm: dict = {}
    await direct(ws, 4.5, llm=None, language="ru", cfg=cfg(), report=no_llm)
    assert no_llm["from_llm"] is False


async def test_llm_outage_falls_back_without_raising():
    from src.llm.providers import ProviderError

    ws = words()
    llm = LLMClient(cfg=cfg(), provider=FakeProvider(
        [ProviderError("сеть", retryable=True), ProviderError("сеть", retryable=True)]))
    edl = await direct(ws, 4.5, llm=llm, language="ru", cfg=cfg())
    assert validate_edl(edl) == []


async def test_no_llm_at_all_still_produces_edl():
    ws = words()
    edl = await direct(ws, 4.5, llm=None, language="ru", cfg=cfg())
    assert validate_edl(edl) == []
    assert [cw.word_idx for b in edl.captions for cw in b.words] == list(range(9))


async def test_llm_returning_garbage_indices_is_survivable():
    """Несуществующие индексы схему не нарушают — их отсеивает сборка EDL."""
    ws = words(6)
    plan = {
        "hook_end_word": 999,
        "drop_words": [-5, 999],
        "blocks": [
            {"words": [0, 1, 2, 999], "register": "poster",
             "accent_word": 999, "accent": "shout", "position": "auto", "follow_face": False},
            {"words": [3, 4, 5], "register": "poster",
             "accent_word": None, "accent": None, "position": "auto", "follow_face": False},
        ],
    }
    llm = client_with(plan)
    edl = await direct(ws, 3.0, llm=llm, language="ru", cfg=cfg())
    assert validate_edl(edl) == []
    assert [cw.word_idx for b in edl.captions for cw in b.words] == [0, 1, 2, 3, 4, 5]


async def test_out_of_range_value_costs_a_retry():
    """Блок из девяти слов схему нарушает — ловится ДО сборки EDL и лечится ретраем.

    Потолок схемы — потолок тихого регистра (8 слов, §1.4.1): длина блока это
    выбор режиссёра, и до восьми слов она законна. Девять не бывает ни плакатом,
    ни тихим блоком.
    """
    ws = words(9)
    good = {
        "hook_end_word": None, "drop_words": [],
        "blocks": [{"words": [0, 1, 2], "register": "poster",
                    "accent_word": None, "accent": None, "position": "auto", "follow_face": False},
                   {"words": [3, 4, 5], "register": "poster",
                    "accent_word": None, "accent": None, "position": "auto", "follow_face": False},
                   {"words": [6, 7, 8], "register": "poster",
                    "accent_word": None, "accent": None, "position": "auto", "follow_face": False}],
    }
    bad = {
        "hook_end_word": None, "drop_words": [],
        "blocks": [{"words": list(range(9)), "register": "quiet",
                    "accent_word": None, "accent": None,
                    "position": "top", "follow_face": False}],
    }
    llm = client_with(bad, good)
    edl = await direct(ws, 4.5, llm=llm, language="ru", cfg=cfg())
    assert validate_edl(edl) == []
    assert len(llm.fake.calls) == 2
    assert "максимум 8" in llm.fake.calls[1]["user"]


async def test_a_long_block_in_the_poster_position_costs_a_retry():
    """Тихий регистр в плакатной позиции — противоречие, и чинит его ретрай.

    Тихий блок измерен только наверху (§1.4.1). Подвинуть его туда самим значило
    бы решать за режиссёра, где висит текст: модель, которая набирает всё
    длинными блоками, молча получила бы ролик, где субтитры уехали наверх
    целиком. Позиция — её решение, и ошибка в нём приезжает ей текстом.
    """
    ws = words(6)
    good = {
        "hook_end_word": None, "drop_words": [],
        "blocks": [{"words": [0, 1, 2], "register": "poster",
                    "accent_word": None, "accent": None, "position": "auto", "follow_face": False},
                   {"words": [3, 4, 5], "register": "poster",
                    "accent_word": None, "accent": None, "position": "auto", "follow_face": False}],
    }
    bad = {
        "hook_end_word": None, "drop_words": [],
        "blocks": [{"words": list(range(6)), "register": "quiet",
                    "accent_word": None, "accent": None,
                    "position": "auto", "follow_face": False}],
    }
    llm = client_with(bad, good)
    edl = await direct(ws, 3.0, llm=llm, language="ru", cfg=cfg())
    assert validate_edl(edl) == []
    assert len(llm.fake.calls) == 2
    assert "тихого блока" in llm.fake.calls[1]["user"]


async def test_a_quiet_block_comes_out_as_bottom_posters():
    """Тихий блок наверху в лист больше не доезжает: субтитры стоят внизу.

    Просьба пользователя (03.12.2026): субтитры не меняют место и не мелькают.
    Лист модели проверяется как есть, а принятый приводится `steady_captions`:
    длинный тихий блок режется на плакаты, короткие блоки клеятся к соседям, и
    у каждого блока ровно одно главное слово.
    """
    ws = words(10)
    plan = {
        "hook_end_word": 1,
        "drop_words": [],
        "blocks": [
            {"words": [0, 1], "register": "poster",
             "accent_word": 1, "accent": "shout", "position": "auto", "follow_face": True},
            {"words": [2, 3, 4, 5, 6, 7], "register": "quiet",
             "accent_word": None, "accent": None, "position": "top", "follow_face": False},
            {"words": [8, 9], "register": "poster",
             "accent_word": 9, "accent": "accent", "position": "auto", "follow_face": False},
        ],
    }
    edl = await direct(ws, 5.0, llm=client_with(plan), language="ru", cfg=cfg())
    assert validate_edl(edl) == []
    assert [cw.word_idx for b in edl.captions for cw in b.words] == list(range(10))
    for block in edl.captions:
        assert block.position == "bottom" and block.quiet is False
        assert block.anchor_track is None and not block.item
        assert sum(1 for cw in block.words if cw.emphasis.value != "none") == 1
    # Блоки по два слова (0.7 с речи) склеены с соседями: 2+3 и 3+2.
    assert [len(b.words) for b in edl.captions] == [5, 5]
    # Ударное слово модели пережило склейку.
    assert edl.captions[0].words[1].emphasis.value == "shout"


def test_steady_captions_regroup_speech_by_phrase():
    """Связная речь пересобирается в блоки до пяти слов кеглем темы.

    Образец, который пользователь попросил скопировать (03.12.2026): блок — одна
    строка фразы. Рез встаёт у конца предложения, если тот рядом с ровным делением.
    """
    from src.core.edl import EDL, CaptionBlock, CaptionWord, Cut
    from src.pipeline.director import steady_captions

    texts = [f"сл{i}" for i in range(12)]
    texts[6] = "сл6."  # ровное деление — после шестого слова, точка — после седьмого
    ws = [Word(idx=i, text=t, start=i * 0.4, end=i * 0.4 + 0.3) for i, t in enumerate(texts)]
    edl = EDL(
        source_duration=5.0, words=ws,
        cuts=[Cut(src_in=0.0, src_out=5.0, reason="keep")],
        captions=[
            CaptionBlock(words=[CaptionWord(word_idx=i) for i in range(k, k + 3)])
            for k in range(0, 12, 3)
        ],
    )
    steady_captions(edl, cfg=cfg())
    assert validate_edl(edl) == []
    assert all(len(b.words) <= 5 for b in edl.captions)
    assert 7 in [b.words[0].word_idx for b in edl.captions], "рез не встал после точки"
    assert [cw.word_idx for b in edl.captions for cw in b.words] == list(range(12))
    assert all(b.size == "m" and b.position == "bottom" for b in edl.captions)
    assert all(sum(cw.emphasis.value != "none" for cw in b.words) == 1 for b in edl.captions)


def test_steady_captions_do_not_glue_across_a_pause():
    """Через паузу блоки не клеятся: там блок и так достаивает свой хвост."""
    from src.core.edl import EDL, CaptionBlock, CaptionWord, Cut
    from src.pipeline.director import steady_captions

    ws = [
        Word(idx=0, text="раз", start=0.0, end=0.3),
        Word(idx=1, text="два", start=0.4, end=0.7),
        Word(idx=2, text="три", start=2.0, end=2.3),
        Word(idx=3, text="четыре", start=2.4, end=2.7),
    ]
    edl = EDL(
        source_duration=3.0, words=ws,
        cuts=[Cut(src_in=0.0, src_out=3.0, reason="keep")],
        captions=[
            CaptionBlock(words=[CaptionWord(word_idx=0), CaptionWord(word_idx=1)]),
            CaptionBlock(words=[CaptionWord(word_idx=2), CaptionWord(word_idx=3)], item=False),
        ],
    )
    steady_captions(edl, cfg=cfg())
    assert [len(b.words) for b in edl.captions] == [2, 2]
    assert {b.position for b in edl.captions} == {"bottom"}
    assert validate_edl(edl) == []


async def test_gold_asked_for_a_quiet_block_is_dropped_not_retried():
    """Акцент в тихом блоке — перебор с приёмом, и он снимается молча.

    Так же устроены `anchor_track` и `panel`: лишний приём дешевле снять, чем
    гонять модель по кругу. Регистр при этом модель объявила сама, и позиция у
    него верная — спорить тут не о чем, противоречит только акцент.
    """
    ws = words(8)
    plan = {
        "hook_end_word": None,
        "drop_words": [],
        "blocks": [
            {"words": list(range(6)), "register": "quiet",
             "accent_word": 2, "accent": "shout", "position": "top", "follow_face": False},
            {"words": [6, 7], "register": "poster",
             "accent_word": 7, "accent": "accent", "position": "auto", "follow_face": False},
        ],
    }
    llm = client_with(plan)
    edl = await direct(ws, 4.0, llm=llm, language="ru", cfg=cfg())
    assert validate_edl(edl) == []
    assert len(llm.fake.calls) == 1, "ретрая быть не должно"
    # Сам тихий блок в лист не доезжает (`steady_captions`): он разрезан на
    # плакаты внизу, и главное слово каждому выбрано заново.
    assert {b.position for b in edl.captions} == {"bottom"}
    assert not any(b.quiet for b in edl.captions)


async def test_dropped_words_are_excluded_from_captions_and_cuts():
    ws = words(9)
    plan = {
        "hook_end_word": 2,
        "drop_words": [4],
        "blocks": [
            {"words": [0, 1, 2], "register": "poster",
             "accent_word": None, "accent": None, "position": "auto", "follow_face": False},
            {"words": [3, 5], "register": "poster",
             "accent_word": None, "accent": None, "position": "auto", "follow_face": False},
            {"words": [6, 7, 8], "register": "poster",
             "accent_word": None, "accent": None, "position": "auto", "follow_face": False},
        ],
    }
    llm = client_with(plan)
    edl = await direct(ws, 4.5, llm=llm, language="ru", cfg=cfg())
    assert validate_edl(edl) == []
    # Модель просила выбросить «сл4», но выброс — не её решение: режутся только
    # затяжные заминки. Каждое выброшенное слово даёт отдельный рез, а десяток
    # таких резов делал ролик рваным до неразборчивости.
    captioned = [cw.word_idx for b in edl.captions for cw in b.words]
    assert 4 in captioned, "смысловое слово обязано остаться в субтитрах"
    assert not any(c.reason == "drop_filler" for c in edl.cuts)


async def test_a_long_filler_is_still_cut():
    """Затяжную заминку режем — это второе исключение из «не режем»."""
    ws = words(9)
    # Заминка обязана уложиться в свой слот: слово 5 начинается в 2.0.
    ws[4] = Word(idx=4, text="эээ", start=1.6, end=1.98)
    plan = {
        "hook_end_word": 2,
        "drop_words": [],
        "blocks": [
            {"words": [0, 1, 2], "register": "poster",
             "accent_word": None, "accent": None, "position": "auto", "follow_face": False},
            {"words": [3, 5], "register": "poster",
             "accent_word": None, "accent": None, "position": "auto", "follow_face": False},
            {"words": [6, 7, 8], "register": "poster",
             "accent_word": None, "accent": None, "position": "auto", "follow_face": False},
        ],
    }
    edl = await direct(ws, 4.5, llm=client_with(plan), language="ru", cfg=cfg())
    assert validate_edl(edl) == []
    assert 4 not in [cw.word_idx for b in edl.captions for cw in b.words]
    assert any(c.reason == "drop_filler" for c in edl.cuts)


async def test_words_table_is_sent_not_raw_text():
    """Модель обязана видеть индексы, иначе ей нечем ссылаться (§0.1)."""
    ws = words(4)
    llm = client_with(
        {
            "hook_end_word": None,
            "drop_words": [],
            "blocks": [{"words": [0, 1, 2, 3], "register": "poster",
                        "accent_word": None, "accent": None,
                        "position": "auto", "follow_face": False}],
        }
    )
    await direct(ws, 2.0, llm=llm, language="ru", cfg=cfg())
    sent = llm.fake.calls[0]["user"]
    assert "   0 сл0" in sent
    assert "   3 сл3" in sent


# ------------------------------------------------------------------ правка распознавания


def heard(*texts: str) -> list[Word]:
    return [Word(idx=i, text=t, start=i * 0.4, end=i * 0.4 + 0.3) for i, t in enumerate(texts)]


async def fix_with(ws: list[Word], fixes: list[dict], **kw):
    provider = FakeProvider([result_of({"fixes": fixes})])
    provider.supports_audio = True
    llm = LLMClient(cfg=cfg(), provider=provider)
    out, n = await clean_transcript(ws, llm=llm, language="ru", cfg=cfg(), **kw)
    return out, n, provider


async def test_the_corrector_hears_the_voice():
    """«Родине» вместо «Зенит» по одному тексту не исправить — только услышав."""
    _, _, provider = await fix_with(heard("фотоаппарат", "Родине"), [], audio=(b"mp3", "audio/mp3"))
    assert provider.calls[0]["audio"] == (b"mp3", "audio/mp3")


async def test_a_glued_brand_comes_back_as_one_word():
    """Whisper слепил «Coffee Boom» в одно слово — в субтитре оно и остаётся одним,
    но с неразрывным пробелом: индексы EDL не сдвигаются, строка не рвётся."""
    out, n, _ = await fix_with(heard("в", "кофейню", "Coffee-bon"), [{"i": 2, "fix": "Coffee Boom"}])
    assert n == 1 and out[2].text == "Coffee Boom"
    assert [w.start for w in out] == [w.start for w in heard("в", "кофейню", "Coffee-bon")]


async def test_a_fix_that_adds_ordinary_words_is_refused():
    """«плёнку, 36» на месте «плёнку» — это вставка слова, а не правка."""
    out, n, _ = await fix_with(heard("всю", "пленку"), [{"i": 1, "fix": "плёнку и кадры"}])
    assert n == 0 and out[1].text == "пленку"


async def test_a_fix_shifted_onto_the_neighbour_is_refused():
    """Модель, потерявшая счёт, пишет в слово текст соседнего — субтитр съехал бы."""
    out, n, _ = await fix_with(
        heard("на", "всю", "пленку", "36"), [{"i": 1, "fix": "плёнку"}, {"i": 2, "fix": "36"}]
    )
    assert n == 0 and [w.text for w in out] == ["на", "всю", "пленку", "36"]


def _phrase_edl(spec: list[tuple[str, float]]):
    """Слова подряд: (текст, пауза перед словом)."""
    from src.core.edl import EDL, CaptionBlock, CaptionWord, Cut

    ws, t = [], 0.0
    for i, (text, gap) in enumerate(spec):
        t += gap
        ws.append(Word(idx=i, text=text, start=round(t, 2), end=round(t + 0.3, 2)))
        t += 0.3
    return EDL(
        source_duration=t + 1.0, words=ws,
        cuts=[Cut(src_in=0.0, src_out=t + 1.0, reason="keep")],
        captions=[
            CaptionBlock(words=[CaptionWord(word_idx=i) for i in range(k, min(k + 3, len(ws)))])
            for k in range(0, len(ws), 3)
        ],
    )


def _phrases(edl) -> list[str]:
    by = {w.idx: w.text for w in edl.words}
    return [" ".join(by[cw.word_idx] for cw in b.words) for b in edl.captions]


def test_a_block_is_a_phrase_not_two_halves_of_neighbours():
    """Ролик владельца 06.12.2026, «чтобы без звука было читаемо»: блоки шли
    «с нами. Это только начало,» и «и дальше уже будем с» — точка посреди блока
    и предлог без своего слова. Блок обязан быть фразой."""
    from src.pipeline.director import steady_captions

    text = ("которые умеют отлично стричь, снимать контент и просто двигаться вместе с нами. "
            "Это только начало, дальше будем развиваться, поэтому все, кто хотят к нам, "
            "пишите в комментариях.")
    edl = _phrase_edl([(w, 0.0) for w in text.split()])
    steady_captions(edl, cfg=cfg())
    got = _phrases(edl)
    assert validate_edl(edl) == []
    assert all(len(p.split()) <= 5 for p in got)
    assert not any("." in p[:-1] for p in got), f"точка посреди блока: {got}"
    hanging = {"с", "в", "к", "и", "на"}
    assert not any(p.split()[-1].strip(".,").lower() in hanging for p in got), got
    assert "Это только начало," in got


def test_a_name_in_the_middle_of_a_phrase_does_not_start_a_block():
    """Заглавная буква — начало предложения только в транскрипте без знаков.
    Со знаками это имя: «у нас с | Магой отличная новость» рвало фразу."""
    from src.pipeline.director import steady_captions

    edl = _phrase_edl([(w, 0.0) for w in
                       "всех приветствую, у нас с Магой отличная новость для вас, мы открываем барбершоп.".split()])
    steady_captions(edl, cfg=cfg())
    got = _phrases(edl)
    assert not any(p.endswith(" с") for p in got), got
    assert any("с Магой" in p for p in got), got


def test_a_pause_is_a_place_to_cut_even_without_a_comma():
    from src.pipeline.director import steady_captions

    spec = [(w, 0.0) for w in "приедете на собеседование и дальше уже будем с вами общаться".split()]
    spec[3] = ("и", 0.45)  # человек остановился перед «и»
    edl = _phrase_edl(spec)
    steady_captions(edl, cfg=cfg())
    assert _phrases(edl)[0] == "приедете на собеседование"


def test_a_block_too_short_to_be_seen_takes_a_word_from_its_neighbour():
    """Ролик с таджикской речью 08.12.2026: «брате.» длиной 0.28 с стоял отдельным
    блоком и мелькал 0.1 с — следующий блок начинался через 0.44 с."""
    from src.core.edl import EDL, CaptionBlock, CaptionWord, Cut
    from src.pipeline.director import STEADY_MIN_SHOW, steady_captions

    spec = [("Ин", 11.33, 11.50), ("ҳози", 11.55, 11.80), ("ҳамаша", 11.85, 12.20),
            ("шмоза", 12.25, 12.55), ("измекнем,", 12.60, 13.03), ("брате.", 13.09, 13.37),
            ("Кадоми", 13.53, 13.90), ("маслиҳадай,", 13.95, 14.45)]
    ws = [Word(idx=i, text=t, start=s, end=e) for i, (t, s, e) in enumerate(spec)]
    edl = EDL(
        source_duration=16.0, words=ws,
        cuts=[Cut(src_in=0.0, src_out=16.0, reason="keep")],
        captions=[CaptionBlock(words=[CaptionWord(word_idx=i) for i in range(len(ws))][k:k + 4])
                  for k in range(0, len(ws), 4)],
    )
    steady_captions(edl, cfg=cfg())
    got = _phrases(edl)
    assert validate_edl(edl) == []
    assert "брате." not in got, got
    starts = [ws[b.words[0].word_idx].start for b in edl.captions]
    assert all(b - a >= STEADY_MIN_SHOW for a, b in zip(starts, starts[1:])), (got, starts)
