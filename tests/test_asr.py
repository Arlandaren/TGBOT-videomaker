"""DoD M1: тайминги слов совпадают с речью в пределах 100 мс.

Тесты, которые грузят модели, помечены `slow` и по умолчанию пропускаются:
`pytest -m slow` запускает их явно. Выбор бэкенда и выпрямление таймингов —
чистая логика, она проверяется всегда.
"""

from __future__ import annotations

from itertools import pairwise

import pytest

from src.pipeline.probe import probe

TOLERANCE_MEAN = 0.100
TOLERANCE_MAX = 0.250


def norm(s: str) -> str:
    return "".join(ch for ch in s.lower() if ch.isalnum())


# ------------------------------------------------------------------ выбор бэкенда


def test_auto_prefers_whisperx(monkeypatch):
    """Границы слов важнее скорости: whisperx промахивается на 46 мс, whisper — на 234."""
    from src.pipeline import asr

    monkeypatch.setattr(asr, "_has_whisperx", lambda: True)
    assert asr.pick_backend("auto") == "whisperx"


def test_auto_falls_back_to_faster_whisper(monkeypatch):
    from src.pipeline import asr

    monkeypatch.setattr(asr, "_has_whisperx", lambda: False)
    assert asr.pick_backend("auto") == "faster_whisper"


def test_explicit_backend_wins_over_auto(monkeypatch):
    from src.pipeline import asr

    monkeypatch.setattr(asr, "_has_whisperx", lambda: True)
    assert asr.pick_backend("faster_whisper") == "faster_whisper"


def test_asking_for_missing_whisperx_is_an_error(monkeypatch):
    """Молча подменять бэкенд нельзя: тайминги разъедутся, а причины не видно."""
    from src.pipeline import asr

    monkeypatch.setattr(asr, "_has_whisperx", lambda: False)
    with pytest.raises(RuntimeError):
        asr.pick_backend("whisperx")


# ------------------------------------------------------------------ инвариант таймингов


def test_finalize_straightens_overlaps():
    """Перекрытие границ = подсветка на двух словах разом. Выпрямляем на входе."""
    from src.pipeline.asr import _finalize

    words = _finalize([("раз", 0.0, 1.0, 0.9), ("два", 0.5, 1.4, 0.9)], duration=2.0)
    assert [w.idx for w in words] == [0, 1]
    assert words[0].end <= words[1].start


def test_finalize_reindexes_after_dropping_empty():
    """Индекс равен позиции — на этом стоит весь EDL (§3)."""
    from src.pipeline.asr import _finalize

    words = _finalize(
        [("раз", 0.0, 0.4, 0.9), ("  ", 0.4, 0.6, 0.9), ("два", 0.6, 1.0, 0.9)], duration=2.0
    )
    assert [(w.idx, w.text) for w in words] == [(0, "раз"), (1, "два")]


def test_finalize_gives_zero_length_words_a_duration():
    from src.pipeline.asr import _finalize

    words = _finalize([("раз", 1.0, 1.0, 0.9)], duration=2.0)
    assert words[0].end > words[0].start


# ------------------------------------------------------- обрезка тишины на краях
#
# Оба бэкенда растягивают последнее слово перед паузой на саму паузу, а нарезка
# считает паузы как зазор МЕЖДУ словами — и не видит спрятанную. Замер на
# эталонном ролике: без обрезки whisperx вырезает 0.98 с из 20.01, с обрезкой —
# 3.44 с (build_cuts на выводе ASR; это замер, не зависящий от той же энергии,
# по которой работает сама обрезка).


def _wav(path, spans, *, duration=2.0, sr=16000):
    """wav, где `spans` — отрезки (start, end) с тоном, остальное тишина."""
    import math
    import struct
    import wave

    total = int(duration * sr)
    data = [0.0] * total
    for start, end in spans:
        for i in range(int(start * sr), min(int(end * sr), total)):
            data[i] = 0.5 * math.sin(2 * math.pi * 220.0 * i / sr)
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(sr)
        f.writeframes(b"".join(struct.pack("<h", int(v * 32767)) for v in data))
    return path


def test_trim_cuts_silence_swallowed_by_the_word(tmp_path):
    """Слово, растянутое на паузу, возвращается к концу речи."""
    from src.core.edl import Word
    from src.pipeline.asr import trim_word_silence

    wav = _wav(tmp_path / "a.wav", [(0.0, 0.5), (1.5, 2.0)])
    words = [
        Word(idx=0, text="раз", start=0.0, end=1.5),
        Word(idx=1, text="два", start=1.5, end=2.0),
    ]
    assert trim_word_silence(words, wav) == 1
    assert words[0].end == pytest.approx(0.5, abs=0.05)
    assert words[1].end == pytest.approx(2.0, abs=0.05)


def test_trim_moves_the_start_forward_over_silence(tmp_path):
    """Начало, поставленное в тишину, тоже неверно: подсветка загорается раньше речи."""
    from src.core.edl import Word
    from src.pipeline.asr import trim_word_silence

    wav = _wav(tmp_path / "a.wav", [(0.0, 0.3), (1.0, 2.0)])
    words = [
        Word(idx=0, text="раз", start=0.0, end=0.3),
        Word(idx=1, text="два", start=0.35, end=2.0),
    ]
    trim_word_silence(words, wav)
    assert words[1].start == pytest.approx(1.0, abs=0.05)


def test_trim_never_grows_a_word(tmp_path):
    """Обрезка не имеет права ДОБАВИТЬ времени: время речи не выдумывается."""
    from src.core.edl import Word
    from src.pipeline.asr import trim_word_silence

    wav = _wav(tmp_path / "a.wav", [(0.0, 2.0)])
    words = [Word(idx=0, text="раз", start=0.5, end=1.0)]
    trim_word_silence(words, wav)
    assert (words[0].start, words[0].end) == (0.5, 1.0)


def test_trim_ignores_short_silence(tmp_path):
    """Провал короче порога — это смычка внутри слова, а не пауза."""
    from src.core.edl import Word
    from src.pipeline.asr import trim_word_silence

    wav = _wav(tmp_path / "a.wav", [(0.0, 0.9), (0.98, 2.0)])
    words = [Word(idx=0, text="раз", start=0.0, end=1.05)]
    assert trim_word_silence(words, wav) == 0


def test_trim_keeps_timings_monotonic(tmp_path):
    """Границы едут только внутрь слова — инвариант EDL не может сломаться."""
    from src.core.edl import Word
    from src.pipeline.asr import trim_word_silence

    wav = _wav(tmp_path / "a.wav", [(0.0, 0.4), (1.6, 2.0)])
    words = [
        Word(idx=0, text="раз", start=0.0, end=1.0),
        Word(idx=1, text="два", start=1.0, end=1.7),
        Word(idx=2, text="три", start=1.7, end=2.0),
    ]
    trim_word_silence(words, wav)
    for a, b in pairwise(words):
        assert a.end <= b.start + 1e-6
        assert a.end > a.start


def test_trim_survives_a_file_it_cannot_read(tmp_path):
    """Не PCM, не wav, нет файла — обрезки просто не будет, задача не падает."""
    from src.core.edl import Word
    from src.pipeline.asr import trim_word_silence

    junk = tmp_path / "a.wav"
    junk.write_bytes(b"not a wav at all")
    words = [Word(idx=0, text="раз", start=0.0, end=1.0)]
    assert trim_word_silence(words, junk) == 0
    assert trim_word_silence(words, tmp_path / "missing.wav") == 0
    assert (words[0].start, words[0].end) == (0.0, 1.0)


def test_trim_survives_a_truncated_pcm(tmp_path):
    """Усечённый wav (нечётное число байт) — не повод ронять готовый транскрипт.

    Раньше `wave` открывал такой файл штатно, а np.frombuffer падал уже за
    пределами try — то есть задача умирала ПОСЛЕ успешного распознавания.
    """
    from src.core.edl import Word
    from src.pipeline.asr import trim_word_silence

    wav = _wav(tmp_path / "a.wav", [(0.0, 0.5), (1.5, 2.0)])
    cut = tmp_path / "cut.wav"
    cut.write_bytes(wav.read_bytes()[:-1])
    words = [Word(idx=0, text="раз", start=0.0, end=1.0)]
    changed = trim_word_silence(words, cut)  # главное — что не бросает
    assert changed >= 0
    assert 0.0 <= words[0].start < words[0].end <= 1.0


def test_trim_gives_up_on_signal_without_dynamics(tmp_path):
    """Ровный уровень: порога «речь/тишина» нет, и выдумывать его нельзя."""
    from src.core.edl import Word
    from src.pipeline.asr import trim_word_silence

    wav = _wav(tmp_path / "a.wav", [(0.0, 2.0)])
    words = [Word(idx=0, text="раз", start=0.0, end=2.0)]
    assert trim_word_silence(words, wav) == 0


# ------------------------------------------------------ whisperx без whisperx
#
# Оба случая ниже — про поведение НОВОГО дефолтного бэкенда, которое иначе видно
# только на живых моделях: потерянное слово и падение посреди прогона.


def _fake_whisperx(monkeypatch, segments, *, boom: Exception | None = None):
    """Подставить модуль whisperx: настоящий тут не нужен, нужна его форма."""
    import sys
    import types

    import numpy as np

    from src.pipeline import asr

    mod = types.ModuleType("whisperx")

    class _Model:
        def transcribe(self, audio, **kw):
            if boom is not None:
                raise boom
            return {"language": "ru", "segments": [{"text": "x"}]}

    mod.load_model = lambda *a, **k: _Model()
    mod.load_audio = lambda *a, **k: np.zeros(16000, dtype="float32")
    mod.load_align_model = lambda **k: ("align", "meta")
    mod.align = lambda *a, **k: {"segments": segments}
    monkeypatch.setitem(sys.modules, "whisperx", mod)
    monkeypatch.setattr(asr, "_MODEL_CACHE", {})
    monkeypatch.setattr(asr, "_has_whisperx", lambda: True)
    return mod


def test_whisperx_counts_and_logs_words_it_could_not_align(tmp_path, monkeypatch, caplog):
    """Слово без границ выбрасывается — но не молча: зритель увидит его пропажу."""
    from src.pipeline import asr

    segments = [
        {
            "text": "раз 100% два",
            "words": [
                {"word": "раз", "start": 0.1, "end": 0.4, "score": 0.9},
                {"word": "100%", "start": None, "end": None, "score": 0.9},
                {"word": "два", "start": 0.6, "end": 0.9, "score": 0.9},
            ],
        }
    ]
    _fake_whisperx(monkeypatch, segments)
    wav = _wav(tmp_path / "a.wav", [(0.0, 2.0)])
    with caplog.at_level("WARNING"):
        res = asr._transcribe_whisperx(wav, language="ru", model_name="small")
    assert [w.text for w in res.words] == ["раз", "два"]
    assert res.meta["unaligned_words"] == 1
    assert any("100%" in r.getMessage() for r in caplog.records)


def test_whisperx_falls_back_on_any_failure_not_only_the_align_model(tmp_path, monkeypatch):
    """OOM, оборванная закачка, битый кеш — задача обязана доехать на фолбэке.

    Раньше откат стоял только вокруг load_align_model, а job.py вызывает
    transcribe() без обработчика: любой другой отказ whisperx ронял задачу целиком.
    """
    from src.core.edl import Word
    from src.pipeline import asr

    _fake_whisperx(monkeypatch, [], boom=RuntimeError("out of memory"))
    called: list[str] = []

    def fake_fw(wav, *, language, model_name):
        called.append(model_name)
        return asr.ASRResult(
            words=[Word(idx=0, text="раз", start=0.0, end=0.5)],
            language=language or "",
            backend="faster_whisper",
            model=model_name,
        )

    monkeypatch.setattr(asr, "_transcribe_faster_whisper", fake_fw)
    wav = _wav(tmp_path / "a.wav", [(0.0, 2.0)])
    res = asr._transcribe_whisperx(wav, language="ru", model_name="small")
    assert res.backend == "faster_whisper"
    assert called == ["small"]


# ------------------------------------------------------------- сам измеритель
#
# Измеритель — часть доказательной базы выбора бэкенда, поэтому он проверяется
# так же, как код продукта: сломанный измеритель печатает «0 мс» и выглядит как
# успех.


def _has_ffmpeg() -> bool:
    import shutil

    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


@pytest.mark.skipif(not _has_ffmpeg(), reason="нужен ffmpeg/ffprobe")
def test_speech_edges_finds_the_pause_in_a_clip_that_starts_with_speech(tmp_path):
    """Ролик БЕЗ ведущей тишины: единственная пауза обязана попасть в эталон.

    Отсев ведущей тишины раньше стоял на сравнении `starts[0] < ends[0]`, которое
    истинно всегда, и выбрасывал первое настоящее возобновление речи. На таком
    ролике измеритель оставался без точек и печатал идеальный ноль.
    """
    from tests.asr_accuracy import speech_edges

    wav = _wav(tmp_path / "a.wav", [(0.0, 2.0), (3.0, 5.0)], duration=5.0)
    onsets, offsets = speech_edges(wav)
    assert [round(e, 1) for _s, e in onsets] == [3.0]
    assert [round(s, 1) for s, _e in offsets] == [2.0]


@pytest.mark.skipif(not _has_ffmpeg(), reason="нужен ffmpeg/ffprobe")
def test_speech_edges_drops_leading_and_trailing_silence(tmp_path):
    """Тишина в начале файла — не уход в паузу, тишина в конце — не возобновление."""
    from tests.asr_accuracy import speech_edges

    wav = _wav(tmp_path / "a.wav", [(1.0, 2.0), (3.0, 4.0)], duration=5.0)
    onsets, offsets = speech_edges(wav)
    assert [round(e, 1) for _s, e in onsets] == [3.0]  # 1.0 — начало файла, 5.0 — конец
    assert [round(s, 1) for s, _e in offsets] == [2.0, 4.0]


def test_measure_media_does_not_reward_a_backend_that_never_heard_the_audio(tmp_path):
    """Сопоставление по порядку, а не «ближайшее слово».

    «Бэкенд», печатающий слово каждые 100 мс, на ближайшем слове набирал 37 мс и
    выглядел точнее настоящих: метрика мерила плотность границ, а не выравнивание.
    """
    if not _has_ffmpeg():
        pytest.skip("нужен ffmpeg/ffprobe")
    from src.core.edl import Word
    from tests.asr_accuracy import _stats, measure_media

    wav = _wav(tmp_path / "a.wav", [(0.0, 2.0), (3.0, 5.0)], duration=5.0)
    dense = [
        Word(idx=i, text="x", start=round(i * 0.1, 3), end=round(i * 0.1 + 0.09, 3))
        for i in range(50)
    ]
    (d_on, _miss_on), _off = measure_media(dense, wav)
    stats = _stats(d_on)
    assert stats is not None
    assert stats[0] > 0.030 * 1000, "плотная сетка слов не должна выглядеть точной"


def test_stats_says_nothing_to_measure_instead_of_zero():
    """Пустой список — это «мерить нечего», а не «отклонение 0 мс»."""
    from tests.asr_accuracy import _stats

    assert _stats([]) is None
    assert _stats([0.1])[0] == pytest.approx(100.0)


# ------------------------------------------------------------------ на моделях (slow)


@pytest.fixture(scope="module")
def fixture_video():
    from tests.fixtures.make_fixture import ensure

    return ensure()


@pytest.mark.slow
def test_probe_matches_fixture(fixture_video):
    video, truth = fixture_video
    info = probe(video)
    assert info.width == truth["width"]
    assert info.height == truth["height"]
    assert info.has_audio is True
    assert info.duration == pytest.approx(truth["duration"], abs=0.15)
    assert info.fps == pytest.approx(truth["fps"], abs=0.1)


@pytest.mark.slow
def test_word_timings_match_speech(fixture_video):
    """DoD меряется на бэкенде, который код выбирает САМ (`auto`).

    Не на том, что стоит в .env: локальная настройка — это не свойство продукта,
    а faster_whisper на этой же фикстуре даёт 216 мс и завалил бы проверку по
    причине, к коду отношения не имеющей. Но и молчать о расхождении нельзя:
    зелёная галочка на бэкенде, которым машина не пользуется, — худший вариант,
    поэтому расхождение поднимается предупреждением (pytest покажет его в
    сводке), а не печатается в поток, который никто не читает.
    """
    import warnings

    from src.core.config import settings
    from src.pipeline.asr import pick_backend, transcribe

    backend = pick_backend("auto")
    if backend != "whisperx":
        pytest.skip(
            "whisperx не установлен, а faster_whisper не проходит DoD "
            "(216 мс среднего отклонения на этой фикстуре): pip install whisperx"
        )
    configured = pick_backend(settings.asr_backend)
    if configured != backend:
        warnings.warn(
            f"ASR_BACKEND в настройках даёт {configured}, а DoD меряется на {backend}: "
            f"на этой машине продукт поедет на другом бэкенде, чем проверяет тест",
            UserWarning,
            stacklevel=2,
        )

    video, truth = fixture_video
    result = transcribe(video, language="en", model="small", backend=backend)

    assert result.words, "ASR не вернул ни одного слова"
    # индексы обязаны совпадать с позицией — на этом стоит весь EDL
    assert [w.idx for w in result.words] == list(range(len(result.words)))
    # тайминги монотонны и не перекрываются
    for a, b in zip(result.words, result.words[1:]):
        assert a.end <= b.start + 1e-6, f"перекрытие: {a.text!r} и {b.text!r}"
        assert a.end > a.start

    deltas: list[float] = []
    cursor = 0
    for phrase in truth["phrases"]:
        expected = [norm(w) for w in phrase["words"]]
        first = next(
            (
                i
                for i in range(cursor, len(result.words))
                if norm(result.words[i].text) == expected[0]
            ),
            None,
        )
        assert first is not None, f"фраза не найдена в транскрипте: {phrase['text']!r}"
        last = first + len(expected) - 1
        assert last < len(result.words), f"фраза обрезана: {phrase['text']!r}"
        # Совпадения одного первого слова мало: склей ASR два слова — и `last`
        # укажет на чужое, а «отклонение» посчитается от границы другой фразы.
        got = [norm(w.text) for w in result.words[first : last + 1]]
        assert got == expected, f"слова фразы {phrase['text']!r} не совпали: {' '.join(got)}"
        deltas.append(abs(result.words[first].start - phrase["start"]))
        deltas.append(abs(result.words[last].end - phrase["end"]))
        cursor = last + 1

    mean = sum(deltas) / len(deltas)
    worst = max(deltas)
    print(f"\nотклонение: среднее {mean * 1000:.0f} мс, максимум {worst * 1000:.0f} мс")
    assert mean <= TOLERANCE_MEAN, (
        f"среднее отклонение {mean * 1000:.0f} мс > {TOLERANCE_MEAN * 1000:.0f} мс"
    )
    assert worst <= TOLERANCE_MAX, f"максимум {worst * 1000:.0f} мс > {TOLERANCE_MAX * 1000:.0f} мс"


@pytest.mark.slow
def test_asr_output_feeds_director(fixture_video):
    """Транскрипт из ASR должен без правок собираться в валидный EDL.

    Здесь бэкенд НАМЕРЕННО берётся из настроек, а не форсируется: это проверка
    того пути, по которому пойдёт задача на этой машине. Какой бэкенд сработал —
    печатается, чтобы «3 passed» не скрывало, что мерили и что гоняли.
    """
    from src.core.edl import validate_edl
    from src.pipeline.asr import transcribe
    from src.pipeline.director import deterministic_edl

    video, truth = fixture_video
    result = transcribe(video, language="en", model="small")
    print(f"\nEDL собран на бэкенде из настроек: {result.backend}/{result.model}")
    edl = deterministic_edl(result.words, truth["duration"])
    assert validate_edl(edl) == []
    assert edl.out_duration < truth["duration"], "паузы должны были сократить ролик"

# ------------------------------------------------------------------ язык и выдуманные подписи


def test_the_configured_language_yields_only_to_a_confident_other_one():
    """Язык в настройках — «наши говорят по-русски». Чужой берётся, только когда
    модель в нём уверена, а русскому не оставила почти ничего: короткую русскую
    реплику Whisper изредка принимает за украинский."""
    from src.pipeline.asr import choose_language

    assert choose_language("ru", "ru", 0.99, {"ru": 0.99}) == "ru"
    assert choose_language("ru", "zh", 1.0, {"zh": 1.0, "ru": 0.0}) == "zh"
    assert choose_language("ru", "en", 0.93, {"en": 0.93, "ru": 0.02}) == "en"
    assert choose_language("ru", "uk", 0.62, {"uk": 0.62, "ru": 0.35}) == "ru"
    assert choose_language("ru", "uk", 0.85, {"uk": 0.85, "ru": 0.14}) == "ru"
    assert choose_language("ru", None, 0.0, {}) == "ru"
    # Без настроенного языка — что услышано, то и берётся.
    assert choose_language("", "kk", 0.4, {}) == "kk"
    assert choose_language(None, None, 0.0, None) is None


@pytest.mark.parametrize("text", [
    " Субтитры создавал DimaTorzok", "Субтитры сделал DimaTorzok", "Субтитры делал DimaTorzok",
    "Редактор субтитров А.Семкин Корректор А.Егорова", "Subtitles by the Amara.org community",
])
def test_whisper_credits_are_recognised(text):
    from src.pipeline.asr import is_credits

    assert is_credits(text)


@pytest.mark.parametrize("text", [
    "Сегодня расскажу про субтитры", "Я сделал субтитры за минуту", "Спасибо за просмотр", "",
])
def test_ordinary_speech_about_subtitles_is_kept(text):
    from src.pipeline.asr import is_credits

    assert not is_credits(text)


def test_letters_the_fonts_cannot_draw_are_counted():
    from src.core.edl import Word
    from src.pipeline.asr import unreadable_share

    def words(*texts):
        return [Word(idx=i, text=t, start=i, end=i + 0.5) for i, t in enumerate(texts)]

    assert unreadable_share(words("Привет,", "world!", "қазақша", "ça", "2026")) == 0.0
    assert unreadable_share(words("我那万丈的胸心")) == 1.0
    assert unreadable_share(words("مرحبا", "بكم")) == 1.0
    assert 0 < unreadable_share(words("Компания", "小米", "выпустила", "телефон")) < 0.3
    assert unreadable_share([]) == 0.0


class _Seg:
    def __init__(self, text, start, end):
        self.text = text
        self.words = [
            type("W", (), {"word": w, "start": start + i * 0.3, "end": start + i * 0.3 + 0.25,
                           "probability": 0.9})()
            for i, w in enumerate(text.split())
        ]


def _fake_whisper(monkeypatch, heard: str, prob: float, by_language: dict[str, list[_Seg]]):
    """Whisper-двойник: «слышит» язык `heard` и отдаёт сегменты запрошенного языка."""
    import sys
    import types

    from src.pipeline import asr

    calls: list[str | None] = []

    class Model:
        def __init__(self, *a, **k):
            pass

        def transcribe(self, path, language=None, **k):
            calls.append(language)
            used = language or heard
            info = types.SimpleNamespace(
                language=used, language_probability=prob if language is None else 1.0,
                all_language_probs=[(heard, prob), ("ru", 0.0 if heard != "ru" else prob)],
                duration=15.0,
            )
            return iter(by_language.get(used, [])), info

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=Model))
    monkeypatch.setattr(asr, "_MODEL_CACHE", {})
    return calls


def test_a_foreign_reel_is_transcribed_in_its_own_language(monkeypatch, tmp_path):
    """Авария 01-02.12.2026: ролик на китайском при языке, зашитом как русский,
    вышел с «репликой» «Субтитры создавал DimaTorzok». Теперь запись слушается
    до распознавания, и уверенно чужой язык распознаётся как есть."""
    from src.pipeline import asr

    calls = _fake_whisper(monkeypatch, "zh", 1.0, {
        "zh": [_Seg("我那万丈的胸心", 0.0, 2.5)],
        "ru": [_Seg("Субтитры создавал DimaTorzok", 8.1, 11.0)],
    })
    got = asr._transcribe_faster_whisper(tmp_path / "a.wav", language="ru", model_name="m")
    assert got.language == "zh" and [w.text for w in got.words] == ["我那万丈的胸心"]
    assert calls == [None], "язык совпал с услышанным — второй проход не нужен"


def test_a_russian_reel_costs_one_pass_and_an_unsure_guess_falls_back(monkeypatch, tmp_path):
    from src.pipeline import asr

    ru = {"ru": [_Seg("Привет всем", 0.0, 1.0)], "uk": [_Seg("Привіт усім", 0.0, 1.0)]}
    calls = _fake_whisper(monkeypatch, "ru", 0.98, ru)
    got = asr._transcribe_faster_whisper(tmp_path / "a.wav", language="ru", model_name="m")
    assert got.language == "ru" and calls == [None]

    calls = _fake_whisper(monkeypatch, "uk", 0.55, ru)
    got = asr._transcribe_faster_whisper(tmp_path / "a.wav", language="ru", model_name="m")
    assert got.language == "ru" and [w.text for w in got.words] == ["Привет", "всем"]
    assert calls == [None, "ru"], "неуверенная догадка — распознаём на настроенном языке"


# ------------------------------------------------------------------ Whisper API (OpenAI)
#
# Сеть в тестах закрыта (`conftest._no_network`): API — двойник на MockTransport.


def _api_seg(text, start, end, *, logprob=-0.2, no_speech=0.01, ratio=1.3):
    return {"text": text, "start": start, "end": end, "avg_logprob": logprob,
            "no_speech_prob": no_speech, "compression_ratio": ratio}


def _api_payload(language, segments, words, duration=10.0):
    return {"task": "transcribe", "language": language, "duration": duration,
            "text": " ".join(s["text"] for s in segments), "segments": segments,
            "words": [{"word": w, "start": s, "end": e} for w, s, e in words]}


def _fake_api(monkeypatch, responses, *, key="sk-test", text_model="", keyterms=""):
    """Двойник API: отдаёт ответы по очереди и запоминает запросы."""
    import httpx

    from src.pipeline import asr

    requests: list[httpx.Request] = []
    queue = list(responses)

    def handle(request: httpx.Request) -> httpx.Response:
        request.read()  # файл закроется после запроса — тело читаем сейчас
        requests.append(request)
        status, body = queue.pop(0)
        return httpx.Response(status, json=body)

    monkeypatch.setattr(asr.settings, "openai_api_key", key)
    monkeypatch.setattr(asr.settings, "openai_asr_api_key", "")
    # Эти тесты — про проход whisper-1; модель текста проверяется отдельно.
    monkeypatch.setattr(asr.settings, "openai_asr_text_model", text_model)
    monkeypatch.setattr(asr.settings, "asr_keyterms", keyterms)
    monkeypatch.setattr(asr, "_openai_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handle)))
    return requests


def _form(request) -> str:
    return request.read().decode("utf-8", "replace")


def test_pick_backend_knows_the_api():
    from src.pipeline import asr

    assert asr.pick_backend("openai") == "openai"


def test_api_words_get_their_punctuation_back_and_credits_are_dropped(monkeypatch, tmp_path):
    """Слова API приходят без знаков, а режиссёр режет по концам предложений."""
    from src.pipeline import asr

    payload = _api_payload("russian", [
        _api_seg(" Привет, всем! Как дела?", 0.0, 2.0),
        _api_seg(" Субтитры создавал DimaTorzok", 8.0, 10.0),
    ], [("Привет", 0.0, 0.4), ("всем", 0.5, 0.9), ("Как", 1.0, 1.2), ("дела", 1.3, 1.8),
        ("Субтитры", 8.0, 8.5), ("создавал", 8.6, 9.0), ("DimaTorzok", 9.1, 9.8)])
    requests = _fake_api(monkeypatch, [(200, payload)])
    wav = _wav(tmp_path / "a.wav", [(0.0, 2.0)])
    got = asr._transcribe_openai(wav, language="ru", model_name="small")

    assert got.backend == "openai" and got.model == "whisper-1" and got.language == "ru"
    assert [w.text for w in got.words] == ["Привет,", "всем!", "Как", "дела?"]
    assert [w.idx for w in got.words] == [0, 1, 2, 3]
    assert got.dropped_segments == 1
    assert got.meta["cost_usd"] == pytest.approx(0.001)
    assert len(requests) == 1
    form = _form(requests[0])
    assert requests[0].url.path.endswith("/audio/transcriptions")
    assert requests[0].headers["Authorization"] == "Bearer sk-test"
    assert "whisper-1" in form and "verbose_json" in form
    assert form.count('name="timestamp_granularities[]"') == 2
    assert 'name="language"' not in form, "язык не навязывается: API слушает сам"


def test_api_drops_segments_whisper_itself_calls_failed():
    from src.pipeline import asr

    payload = _api_payload("russian", [
        _api_seg("раз два", 0.0, 1.0),
        _api_seg("шум шум", 1.0, 2.0, logprob=-1.4),
        _api_seg("тишина", 2.0, 3.0, logprob=-1.2, no_speech=0.9),
        _api_seg("ля ля ля ля ля ля", 3.0, 4.0, ratio=3.1),
    ], [("раз", 0.0, 0.4), ("два", 0.5, 0.9), ("шум", 1.1, 1.4), ("шум", 1.5, 1.9),
        ("тишина", 2.1, 2.8)] + [("ля", 3.0 + i * 0.15, 3.1 + i * 0.15) for i in range(6)])
    got = asr._parse_openai(payload, model_name="whisper-1")
    assert [w.text for w in got.words] == ["раз", "два"] and got.dropped_segments == 3
    assert 0 < got.words[0].prob <= 1


def test_api_keeps_live_chatter_whose_window_compresses_well():
    """`compression_ratio` у API — число всего окна, а не сегмента. Уличная
    болтовня сжимается как зацикленная фраза, и порог по одному этому числу
    выбросил первые восемь фраз ролика (03.12.2026): бот вырезал половину видео
    как тишину. Повтор должен быть виден в самом сегменте или в его соседях."""
    from src.pipeline import asr

    said = ["Кто-то только что сказал", "Будем пить очень культурно", "Просто давай пиво купим",
            "Без Ягеров", "Без 40 градусов", "Да, да"]
    segments, words, t = [], [], 0.0
    for text in said:
        segments.append(_api_seg(" " + text, t, t + 1.0, ratio=2.7))
        for k, w in enumerate(text.split()):
            words.append((w.strip(","), t + 0.2 * k, t + 0.2 * k + 0.15))
        t += 1.0
    # А настоящая петля в том же окне уходит: одна фраза сегмент за сегментом.
    for _ in range(4):
        segments.append(_api_seg(" Спасибо за просмотр.", t, t + 1.0, ratio=2.7))
        words += [("Спасибо", t, t + 0.3), ("за", t + 0.35, t + 0.5), ("просмотр", t + 0.55, t + 0.9)]
        t += 1.0
    got = asr._parse_openai(_api_payload("russian", segments, words, duration=t), model_name="whisper-1")
    assert got.dropped_segments == 4
    assert " ".join(w.text for w in got.words) == (
        "Кто-то только что сказал Будем пить очень культурно Просто давай пиво купим "
        "Без Ягеров Без 40 градусов Да, да"
    )


def test_api_asks_again_when_it_hears_a_neighbour_of_the_configured_language(monkeypatch, tmp_path):
    """Короткую русскую реплику Whisper принимает за украинскую — переспрашиваем на русском."""
    from src.pipeline import asr

    uk = _api_payload("ukrainian", [_api_seg("Привіт усім", 0.0, 1.0)],
                      [("Привіт", 0.0, 0.4), ("усім", 0.5, 0.9)])
    ru = _api_payload("russian", [_api_seg("Привет всем.", 0.0, 1.0)],
                      [("Привет", 0.0, 0.4), ("всем", 0.5, 0.9)])
    requests = _fake_api(monkeypatch, [(200, uk), (200, ru)])
    got = asr._transcribe_openai(_wav(tmp_path / "a.wav", [(0.0, 1.0)]),
                                 language="ru", model_name="small")
    assert got.language == "ru" and [w.text for w in got.words] == ["Привет", "всем."]
    assert len(requests) == 2 and 'name="language"' in _form(requests[1])


def test_api_keeps_a_foreign_reel_in_its_own_language(monkeypatch, tmp_path):
    """Авария 01-02.12.2026 на API: китайский ролик не переспрашивается по-русски."""
    from src.pipeline import asr

    zh = _api_payload("chinese", [_api_seg("我那万丈的胸心", 0.0, 2.5)], [("我那万丈的胸心", 0.0, 2.5)])
    requests = _fake_api(monkeypatch, [(200, zh)])
    got = asr._transcribe_openai(_wav(tmp_path / "a.wav", [(0.0, 2.5)]),
                                 language="ru", model_name="small")
    assert got.language == "zh" and len(requests) == 1


@pytest.mark.parametrize("key, status", [("sk-test", 500), ("sk-test", 401), ("", None)])
def test_api_failure_falls_back_to_local_faster_whisper(monkeypatch, tmp_path, key, status):
    """Сеть, ключ, деньги, отключённая модель — ролик досчитывается локально."""
    from src.core.edl import Word
    from src.pipeline import asr

    monkeypatch.setattr(asr, "API_RETRY_DELAYS", (0.0, 0.0))
    # 500 повторяется (ещё две попытки), 401 — нет: ключ повтором не лечится.
    tries = 3 if status == 500 else 1
    requests = _fake_api(monkeypatch, [(status, {"error": {"message": "x"}})] * tries if status else [],
                         key=key)
    called: list[str] = []

    def fake_fw(wav, *, language, model_name):
        called.append(model_name)
        return asr.ASRResult(words=[Word(idx=0, text="раз", start=0.0, end=0.5)],
                             language=language or "", backend="faster_whisper", model=model_name)

    monkeypatch.setattr(asr, "_transcribe_faster_whisper", fake_fw)
    got = asr._transcribe_openai(_wav(tmp_path / "a.wav", [(0.0, 1.0)]),
                                 language="ru", model_name="large-v3-turbo")
    assert got.backend == "faster_whisper" and called == ["large-v3-turbo"]
    assert len(requests) == (tries if status else 0)


def test_a_dropped_connection_is_retried_not_sent_to_the_local_model(monkeypatch, tmp_path):
    """Один «Connection reset by peer» отправлял ролик на локальную модель —
    517 с вместо 5. Сетевой сбой повторяется, и ролик распознаёт API."""
    import httpx

    from src.pipeline import asr

    monkeypatch.setattr(asr, "API_RETRY_DELAYS", (0.0, 0.0))
    payload = _api_payload("russian", [_api_seg(" Привет всем", 0.0, 1.0)],
                           [("Привет", 0.0, 0.4), ("всем", 0.5, 0.9)])
    calls: list[int] = []

    def handle(request: httpx.Request) -> httpx.Response:
        request.read()
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("[Errno 104] Connection reset by peer")
        if len(calls) == 2:
            return httpx.Response(503, json={"error": {"message": "busy"}})
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(asr.settings, "openai_api_key", "sk-test")
    monkeypatch.setattr(asr.settings, "openai_asr_api_key", "")
    monkeypatch.setattr(asr.settings, "openai_asr_text_model", "")
    monkeypatch.setattr(asr, "_openai_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(asr, "_transcribe_faster_whisper",
                        lambda *a, **k: pytest.fail("локальная модель не нужна"))
    got = asr._transcribe_openai(_wav(tmp_path / "a.wav", [(0.0, 1.0)]),
                                 language="ru", model_name="large-v3-turbo")
    assert got.backend == "openai" and len(calls) == 3


def test_api_backend_loads_no_model_on_worker_start(monkeypatch):
    """Ради этого API и включают: память воркера свободна от модели."""
    import sys

    from src.pipeline import asr

    monkeypatch.setattr(asr.settings, "asr_backend", "openai")
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    monkeypatch.setitem(sys.modules, "whisperx", None)
    asr.prewarm()  # импорт любой модели упал бы на None в sys.modules


def test_api_language_names_become_codes():
    from src.pipeline.asr import _language_code

    assert _language_code("russian") == "ru"
    assert _language_code("Haitian Creole") == "ht"
    assert _language_code("ru") == "ru"
    assert _language_code(None) == ""


def test_invented_credits_never_reach_the_captions(monkeypatch, tmp_path):
    """Подпись автора субтитров Whisper выдумывает с высокой уверенностью слов —
    порог уверенности её не ловит, поэтому она отбрасывается по тексту."""
    from src.pipeline import asr

    _fake_whisper(monkeypatch, "ru", 0.99, {"ru": [
        _Seg("Привет всем", 0.0, 1.0), _Seg("Субтитры создавал DimaTorzok", 8.1, 11.0),
    ]})
    got = asr._transcribe_faster_whisper(tmp_path / "a.wav", language="ru", model_name="m")
    assert [w.text for w in got.words] == ["Привет", "всем"] and got.dropped_segments == 1


def test_local_recognition_runs_one_at_a_time():
    """Воркер берёт несколько роликов сразу (потоки одного процесса): локальная
    модель не грузится и не гоняется двумя задачами одновременно."""
    import threading
    import time

    from src.pipeline import asr as asr_mod

    inside: list[int] = []
    overlaps: list[bool] = []

    @asr_mod._one_at_a_time
    def fake() -> None:
        inside.append(1)
        overlaps.append(len(inside) > 1)
        time.sleep(0.05)
        inside.pop()

    threads = [threading.Thread(target=fake) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert overlaps == [False] * 4
    # Оба локальных бэкенда под замком, и он повторно входимый (whisperx при
    # сбое сам зовёт faster-whisper).
    assert asr_mod._transcribe_faster_whisper.__wrapped__
    assert asr_mod._transcribe_whisperx.__wrapped__
    with asr_mod._LOCAL_ASR_LOCK:
        with asr_mod._LOCAL_ASR_LOCK:
            pass


# ------------------------------------------------------------------ начало слова по звуку
# ТЗ Cliply 1.0, P0: субтитр появляется вместе со звуком, отклонение до 100 мс.


def test_a_late_word_start_moves_back_to_the_sound(tmp_path):
    """Метка распознавателя опоздала на 0.25 с — слово встаёт на начало звука."""
    from src.core.edl import Word
    from src.pipeline.asr import snap_word_onsets

    wav = _wav(tmp_path / "a.wav", [(0.0, 0.5), (1.5, 2.5)])
    words = [
        Word(idx=0, text="раз", start=0.0, end=0.5),
        Word(idx=1, text="два", start=1.75, end=2.1),
        Word(idx=2, text="три", start=2.1, end=2.5),
    ]
    assert snap_word_onsets(words, wav) == 1
    assert words[1].start == pytest.approx(1.5, abs=0.03)
    assert (words[2].start, words[2].end) == (2.1, 2.5)  # внутри фразы метки не трогаются


def test_an_early_word_start_moves_forward_to_the_sound(tmp_path):
    from src.core.edl import Word
    from src.pipeline.asr import snap_word_onsets

    wav = _wav(tmp_path / "a.wav", [(0.0, 0.5), (1.5, 2.5)])
    words = [
        Word(idx=0, text="раз", start=0.0, end=0.5),
        Word(idx=1, text="два", start=1.38, end=2.5),
    ]
    assert snap_word_onsets(words, wav) == 1
    assert words[1].start == pytest.approx(1.5, abs=0.03)


def test_snap_never_reorders_or_steals_the_neighbours_sound(tmp_path):
    from src.core.edl import Word
    from src.pipeline.asr import snap_word_onsets

    wav = _wav(tmp_path / "a.wav", [(0.0, 0.5), (1.5, 2.5)])
    words = [
        Word(idx=0, text="раз", start=0.0, end=1.6),  # растянуто на паузу и на чужой звук
        Word(idx=1, text="два", start=1.8, end=2.0),  # вход в речь ближе к нему, но занят
        Word(idx=2, text="три", start=2.0, end=2.5),
    ]
    snap_word_onsets(words, wav)
    for a, b in pairwise(words):
        assert a.end <= b.start + 1e-6 and a.end > a.start
    assert words[1].start == 1.8


def test_snap_leaves_far_and_flat_recordings_alone(tmp_path):
    from src.core.edl import Word
    from src.pipeline.asr import snap_word_onsets

    wav = _wav(tmp_path / "a.wav", [(0.0, 0.5), (1.5, 2.5)])
    far = [Word(idx=0, text="раз", start=0.0, end=0.5), Word(idx=1, text="два", start=2.1, end=2.5)]
    assert snap_word_onsets(far, wav) == 0  # 0.6 с до входа в речь — это не его звук
    flat = _wav(tmp_path / "b.wav", [(0.0, 2.5)])
    assert snap_word_onsets([Word(idx=0, text="раз", start=0.7, end=1.0)], flat) == 0
    assert snap_word_onsets([Word(idx=0, text="раз", start=0.7, end=1.0)], tmp_path / "нет.wav") == 0


def test_tajik_goes_straight_to_the_local_model(monkeypatch, tmp_path):
    """Таджикскую речь Whisper называет персидской и пишет вязью, которой в
    шрифтах субтитров нет. Переспросить API таджикским нельзя: «Language 'tg'
    is not supported» (прод 06.12.2026) — ролик сразу распознаётся локально,
    и модель текста его не трогает."""
    from src.core.edl import Word
    from src.pipeline import asr

    fa = _api_payload("persian", [_api_seg("سلام دوستان", 0.0, 1.0)],
                      [("سلام", 0.0, 0.4), ("دوستان", 0.5, 0.9)])
    requests = _fake_api(monkeypatch, [(200, fa)], text_model="gpt-transcribe")
    asked: list[tuple] = []

    def fake_fw(wav, *, language, model_name):
        asked.append((language, model_name))
        return asr.ASRResult(words=[Word(idx=0, text="Салом", start=0.0, end=0.4),
                                    Word(idx=1, text="дӯстон.", start=0.5, end=0.9)],
                             language="tg", backend="faster_whisper", model=model_name)

    monkeypatch.setattr(asr, "_transcribe_faster_whisper", fake_fw)
    got = asr._transcribe_openai(_wav(tmp_path / "a.wav", [(0.0, 1.0)]),
                                 language="ru", model_name="large-v3-turbo")
    assert asked == [("tg", "large-v3-turbo")] and len(requests) == 1
    assert got.language == "tg" and [w.text for w in got.words] == ["Салом", "дӯстон."]
    assert got.meta["cost_usd"] > 0, "первый проход API оплачен — это видно"
    assert asr.unreadable_share(got.words) == 0.0


def test_tajik_heard_as_tajik_needs_no_second_pass(monkeypatch, tmp_path):
    from src.pipeline import asr

    tg = _api_payload("tajik", [_api_seg("Салом дӯстон.", 0.0, 1.0)],
                      [("Салом", 0.0, 0.4), ("дӯстон", 0.5, 0.9)])
    requests = _fake_api(monkeypatch, [(200, tg)])
    got = asr._transcribe_openai(_wav(tmp_path / "a.wav", [(0.0, 1.0)]),
                                 language="ru", model_name="small")
    assert got.language == "tg" and len(requests) == 1


def test_the_local_model_reads_persian_as_tajik_too():
    from src.pipeline.asr import choose_language

    assert choose_language("ru", "fa", 0.95, {"fa": 0.95, "ru": 0.01}) == "tg"
    assert choose_language("", "fa", 0.5, {}) == "tg"
    assert choose_language("ru", "tg", 0.9, {"tg": 0.9}) == "tg"
    # Неуверенный персидский поверх настроенного русского — по-прежнему русский.
    assert choose_language("ru", "fa", 0.5, {"fa": 0.5, "ru": 0.4}) == "ru"


# ------------------------------------------------------------------ текст поверх таймингов


def _w(text, start, end, prob=0.9):
    from src.core.edl import Word

    return Word(idx=0, text=text, start=start, end=end, prob=prob)


def test_text_model_words_take_the_timings_of_their_whisper_pairs():
    from src.pipeline.asr import lay_text

    words = [_w("привет", 0.0, 0.4), _w("всем", 0.5, 0.9), _w("клипли", 1.0, 1.5),
             _w("лучший", 1.6, 2.0), _w("бот", 2.1, 2.4)]
    raw, stats = lay_text(words, "Привет всем! Cliply — лучший бот.", duration=3.0)
    assert [r[0] for r in raw] == ["Привет", "всем!", "Cliply", "лучший", "бот."]
    assert [(r[1], r[2]) for r in raw] == [(0.0, 0.4), (0.5, 0.9), (1.0, 1.5),
                                           (1.6, 2.0), (2.1, 2.4)]
    assert stats["replaced"] == 1 and stats["dropped"] == 0


def test_a_split_word_shares_the_time_of_the_one_it_replaces():
    from src.pipeline.asr import lay_text

    raw, _ = lay_text([_w("раз", 0.0, 0.3), _w("тикток", 0.4, 1.0), _w("два", 1.1, 1.4)],
                      "раз Тик Ток два")
    assert [r[0] for r in raw] == ["раз", "Тик", "Ток", "два"]
    assert (raw[1][1], raw[2][2]) == (0.4, 1.0) and raw[1][2] == pytest.approx(0.7)


def test_a_word_without_room_of_its_own_shares_the_previous_one():
    from src.pipeline.asr import lay_text

    raw, _ = lay_text([_w("раз", 0.0, 0.3), _w("тиктоке", 0.4, 1.0)], "раз в ТикТоке")
    assert [r[0] for r in raw] == ["раз", "в", "ТикТоке"]
    assert raw[0][1] == 0.0 and raw[1][2] == 0.4 and raw[2][1:3] == (0.4, 1.0)


def test_speech_whisper_never_heard_lands_in_the_pause():
    """whisper-1 выбросил сегмент фильтром — фраза пропадала из субтитров."""
    from src.pipeline.asr import lay_text

    raw, stats = lay_text([_w("начало", 0.0, 0.5), _w("конец", 3.0, 3.5)],
                          "начало а тут была речь конец")
    assert [r[0] for r in raw] == ["начало", "а", "тут", "была", "речь", "конец"]
    assert 0.5 <= raw[1][1] and raw[4][2] <= 3.0 and stats["inserted"] == 4


def test_a_passage_the_text_model_skipped_stays_as_whisper_heard_it():
    from src.pipeline.asr import lay_text

    words = [_w(t, i * 0.5, i * 0.5 + 0.4) for i, t in
             enumerate("раз два три четыре пять шесть семь восемь".split())]
    raw, stats = lay_text(words, "Раз, два. Семь, восемь.")
    assert [r[0] for r in raw] == ["Раз,", "два.", "три", "четыре", "пять", "шесть",
                                   "Семь,", "восемь."]
    assert stats["kept"] == 4

    raw, stats = lay_text(words[:4], "Раз, два, четыре.")
    assert [r[0] for r in raw] == ["Раз,", "два,", "четыре."] and stats["dropped"] == 1


def test_unrelated_text_is_not_laid_over_the_timings():
    from src.pipeline.asr import lay_text

    words = [_w(t, i, i + 0.5) for i, t in enumerate("раз два три четыре".split())]
    assert lay_text(words, "Субтитры создавал DimaTorzok") is None
    assert lay_text(words, "совсем другие слова тут") is None


def test_openai_backend_takes_text_from_gpt_transcribe(monkeypatch, tmp_path):
    from src.pipeline import asr

    whisper = _api_payload("russian", [_api_seg(" Привет всем клипли", 0.0, 2.0)],
                           [("Привет", 0.0, 0.4), ("всем", 0.5, 0.9), ("клипли", 1.0, 1.6)],
                           duration=60.0)
    requests = _fake_api(monkeypatch, [(200, whisper), (200, {"text": "Привет всем, Cliply!"})],
                         text_model="gpt-transcribe", keyterms="Cliply, <Reels>")
    got = asr._transcribe_openai(_wav(tmp_path / "a.wav", [(0.0, 2.0)]),
                                 language="ru", model_name="small")

    assert [w.text for w in got.words] == ["Привет", "всем,", "Cliply!"]
    assert got.words[2].start == 1.0 and got.meta["text_model"] == "gpt-transcribe"
    assert got.meta["cost_usd"] == pytest.approx(0.006 + 0.0045)
    assert len(requests) == 2
    form = _form(requests[1])
    assert "gpt-transcribe" in form and 'name="timestamp_granularities[]"' not in form
    assert 'name="languages[]"\r\n\r\nru' in form
    assert form.count('name="keywords[]"') == 2 and "Reels" in form and "<Reels>" not in form


def test_text_model_failure_keeps_the_whisper_text(monkeypatch, tmp_path):
    from src.pipeline import asr

    monkeypatch.setattr(asr, "API_RETRY_DELAYS", (0.0, 0.0))
    whisper = _api_payload("russian", [_api_seg(" Привет всем", 0.0, 1.0)],
                           [("Привет", 0.0, 0.4), ("всем", 0.5, 0.9)])
    _fake_api(monkeypatch, [(200, whisper), (400, {"error": {"message": "bad model"}})],
              text_model="gpt-transcribe")
    got = asr._transcribe_openai(_wav(tmp_path / "a.wav", [(0.0, 1.0)]),
                                 language="ru", model_name="small")
    assert [w.text for w in got.words] == ["Привет", "всем"] and got.backend == "openai"
    assert "text_model" not in got.meta


def test_text_goes_over_local_timings_when_whisper_api_is_gone(monkeypatch, tmp_path):
    """После 26.02.2027 whisper-1 отвечает ошибкой — текст всё равно от gpt-transcribe."""
    from src.core.edl import Word
    from src.pipeline import asr

    _fake_api(monkeypatch, [(404, {"error": {"message": "model not found"}}),
                            (200, {"text": "Привет, Cliply."})], text_model="gpt-transcribe")
    monkeypatch.setattr(asr, "_transcribe_faster_whisper", lambda wav, *, language, model_name:
                        asr.ASRResult(words=[Word(idx=0, text="Привет", start=0.0, end=0.4),
                                             Word(idx=1, text="клипли", start=0.5, end=1.0)],
                                      language="ru", backend="faster_whisper", model=model_name,
                                      duration=2.0))
    got = asr._transcribe_openai(_wav(tmp_path / "a.wav", [(0.0, 1.0)]),
                                 language="ru", model_name="large-v3-turbo")
    assert got.backend == "faster_whisper"
    assert [w.text for w in got.words] == ["Привет,", "Cliply."]


def test_a_squeezed_word_gets_its_time_back_from_the_bloated_preposition():
    """Whisper в слитной речи отдаёт время слова стоящему перед ним предлогу:
    «с» — 0.60 с, «Магой» — 0.06 (ролик владельца 06.12.2026). Главное слово
    вставало на полсекунды позже звука. Конец сжатого слова верен — возвращаем
    границу; порядок слов и внешние края пары не меняются."""
    from src.core.edl import Word
    from src.pipeline.asr import expected_duration, repair_squeezed_words

    ws = [
        Word(idx=0, text="нас", start=3.57, end=3.65),
        Word(idx=1, text="с", start=3.65, end=4.25),
        Word(idx=2, text="Магой", start=4.25, end=4.31),
        Word(idx=3, text="отличная", start=4.31, end=4.87),
    ]
    assert repair_squeezed_words(ws) >= 1
    assert ws[2].end == 4.31 and ws[3].start == 4.31
    assert ws[2].end - ws[2].start >= 0.8 * expected_duration("Магой")
    assert ws[1].end == ws[2].start and ws[1].end - ws[1].start <= 0.3
    assert all(a.end <= b.start and a.start < a.end for a, b in zip(ws, ws[1:]))


def test_a_squeezed_word_after_a_pause_grows_into_the_next_one_or_into_the_pause():
    from src.core.edl import Word
    from src.pipeline.asr import repair_squeezed_words

    # «через» после паузы: начало верно, а время ушло следующему слову.
    ws = [
        Word(idx=0, text="недели,", start=45.9, end=46.24),
        Word(idx=1, text="через", start=46.52, end=46.56),
        Word(idx=2, text="2", start=46.56, end=46.96),
    ]
    repair_squeezed_words(ws)
    assert ws[1].start == 46.52 and ws[1].end - ws[1].start >= 0.2 and ws[2].start == ws[1].end
    # Соседям отдать нечего — слово растёт назад, в паузу, но не в чужое слово.
    ws = [
        Word(idx=0, text="начало,", start=29.42, end=29.98),
        Word(idx=1, text="дальше", start=30.74, end=30.78),
        Word(idx=2, text="будем", start=30.78, end=31.04),
    ]
    repair_squeezed_words(ws)
    assert 29.98 <= ws[1].start < 30.5 and ws[1].end == 30.78


def test_a_preposition_stretched_over_a_pause_moves_next_to_its_word():
    """«с» на 2.7 секунды: в его окне пауза. Предлог произносится слитно со
    своим словом — встаёт перед ним, а не висит на экране один."""
    from src.core.edl import Word
    from src.pipeline.asr import repair_squeezed_words

    ws = [
        Word(idx=0, text="полюбите", start=67.38, end=67.92),
        Word(idx=1, text="с", start=67.92, end=70.66),
        Word(idx=2, text="нами", start=70.66, end=70.80),
        Word(idx=3, text="работать,", start=70.80, end=71.56),
    ]
    repair_squeezed_words(ws)
    assert ws[1].start > 70.0 and ws[1].end == ws[2].start
    assert ws[2].end - ws[2].start >= 0.2
    # Местоимение с паузой после себя — не предлог, его не двигаем.
    ws = [
        Word(idx=0, text="мы", start=16.64, end=17.28),
        Word(idx=1, text="поисках", start=17.28, end=17.62),
    ]
    assert repair_squeezed_words(ws) == 0


def test_healthy_words_are_left_alone():
    from src.core.edl import Word
    from src.pipeline.asr import repair_squeezed_words

    ws = [Word(idx=i, text=t, start=s, end=e) for i, (t, s, e) in enumerate([
        ("Привет", 0.0, 0.4), ("я", 0.4, 0.5), ("в", 0.5, 0.58), ("Москве,", 0.58, 1.1),
        ("а", 1.5, 1.6), ("ты", 1.6, 1.8),
    ])]
    before = [(w.start, w.end) for w in ws]
    assert repair_squeezed_words(ws) == 0 and [(w.start, w.end) for w in ws] == before


def test_speech_without_words_is_reported_and_short_noises_are_not():
    """Детектор голоса слышит речь на любом языке, распознавание — на одном
    (ролик владельца 07.12.2026: узбекский перед русским). Речь без единого
    слова отдаётся режиссёру; смешок или вдох между словами — нет."""
    from src.core.edl import Word
    from src.pipeline.asr import UNHEARD_MIN, unheard_speech

    words = [Word(idx=0, text="если", start=46.3, end=46.6),
             Word(idx=1, text="что", start=46.7, end=47.0),
             Word(idx=2, text="пас", start=50.0, end=50.4)]
    spans = [(0.2, 20.0), (24.0, 47.1), (48.0, 49.0), (49.8, 57.0)]
    got = unheard_speech(words, spans)
    assert got[0] == (0.2, 20.0)
    assert got[1][0] == 24.0 and got[1][1] == pytest.approx(46.05)  # до первого слова
    assert got[2][0] == pytest.approx(50.65) and got[2][1] == 57.0  # речь после слов
    assert len(got) == 3 and all(b - a >= UNHEARD_MIN for a, b in got)
    assert unheard_speech(words, [(46.0, 47.3)]) == []  # всё распознано


def test_a_broken_voice_detector_does_not_break_recognition(monkeypatch, tmp_path):
    from src.pipeline import asr

    def boom(_wav):
        raise RuntimeError("нет модели")

    monkeypatch.setattr(asr, "_speech_spans", boom)
    assert asr.find_unheard_speech([], tmp_path / "a.wav") == []
    monkeypatch.setattr(asr, "_speech_spans", lambda _wav: [(0.0, 9.0)])
    assert asr.find_unheard_speech([], tmp_path / "a.wav") == [(0.0, 9.0)]
    monkeypatch.setenv("KEEP_UNHEARD_SPEECH", "0")
    assert asr.find_unheard_speech([], tmp_path / "a.wav") == []


# ------------------------------------------------------------------ слова на речь без слов


def test_unheard_speech_is_cut_into_chunks_at_pauses():
    """Кусок для второго прохода короткий: текст без границ слов раскладывается
    по куску, и чем он длиннее, тем дальше слово уплывает от своего звука."""
    from src.pipeline.asr import FILL_CHUNK, fill_chunks

    pieces = [(0.5, 5.0), (5.4, 11.0), (11.5, 16.0), (16.3, 21.0), (30.0, 33.0), (50.0, 52.0)]
    chunks = fill_chunks([(0.5, 21.0), (30.0, 33.0)], pieces)
    assert chunks == [[(0.5, 5.0), (5.4, 11.0)], [(11.5, 16.0), (16.3, 21.0)], [(30.0, 33.0)]]
    assert all(c[-1][1] - c[0][0] <= FILL_CHUNK for c in chunks)
    # Речь без единой паузы не дробится, а детектор без отрезков — весь кусок.
    assert fill_chunks([(0.0, 20.0)], [(0.0, 20.0)]) == [[(0.0, 20.0)]]
    assert fill_chunks([(3.0, 9.0)], []) == [[(3.0, 9.0)]]


def test_text_without_word_times_is_laid_on_speech_not_on_pauses():
    from src.pipeline.asr import lay_on_speech

    got = lay_on_speech(["Salom", "do'stlar,", "bugun", "ochilish"], [(1.0, 2.0), (4.0, 5.0)])
    assert [t for t, *_ in got] == ["Salom", "do'stlar,", "bugun", "ochilish"]
    for _, start, end, _ in got:
        assert end > start and not (2.0 < start < 4.0) and not (2.0 < end < 4.0)
    assert got[0][1] == 1.0 and got[-1][2] == 5.0
    assert [s for _, s, _, _ in got] == sorted(s for _, s, _, _ in got)


def _fill_setup(monkeypatch, tmp_path):
    import wave as wave_mod

    from src.pipeline import asr

    wav = tmp_path / "a.wav"
    with wave_mod.open(str(wav), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(16000)
        f.writeframes(b"\x00\x00" * 16000 * 20)
    monkeypatch.delenv("ASR_FILL_UNHEARD", raising=False)
    monkeypatch.setattr(asr.settings, "openai_api_key", "sk-test")
    monkeypatch.setattr(asr.settings, "openai_asr_text_model", "gpt-transcribe")
    monkeypatch.setattr(asr, "_openai_client", lambda: _FakeClient())
    # Речь: 0.5–9 (чужая, две реплики) и 10–13 (русская, слова есть).
    monkeypatch.setattr(asr, "_speech_spans", lambda _wav, join_ms=500: (
        [(0.5, 9.0), (10.0, 13.0)] if join_ms == 500 else [(0.5, 4.0), (4.5, 9.0), (10.0, 13.0)]))
    words = [asr.Word(idx=0, text="если", start=10.1, end=10.6),
             asr.Word(idx=1, text="что", start=10.7, end=11.2),
             asr.Word(idx=2, text="пас", start=12.0, end=12.8)]
    result = asr.ASRResult(words=words, language="ru", duration=20.0,
                           backend="openai", model="whisper-1")
    return asr, wav, result


class _FakeClient:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_speech_in_another_language_gets_its_words_from_the_text_model(monkeypatch, tmp_path):
    """Просьба владельца 08.12.2026: «узбекский всё равно не отображается».
    Речь без слов уходит модели текста куском и БЕЗ подсказки языка (несколько
    языков API отклоняет, а язык куска модель слышит сама); её слова встают на
    отрезки речи этого куска, русские слова остаются на местах, а многоточия —
    пометки «неразборчиво» — в субтитры не идут."""
    asr, wav, result = _fill_setup(monkeypatch, tmp_path)
    asked = []

    def fake_text(audio, mime, *, language, client):
        asked.append((audio.stat().st_size > 44, mime, language))
        return {"text": "Ҳама касам мешинем, ... бозӣ мекунем, doʻstlar… братя."}

    monkeypatch.setattr(asr, "_text_request", fake_text)
    assert asr.fill_unheard(result, wav) == 7
    assert asked == [(True, "audio/wav", None)]
    texts = [w.text for w in result.words]
    assert texts == ["Ҳама", "касам", "мешинем,", "бозӣ", "мекунем,", "do'stlar", "братя.",
                     "если", "что", "пас"]
    assert [w.idx for w in result.words] == list(range(10))
    assert all(0.5 <= w.start and w.end <= 9.0 for w in result.words[:7])
    assert (result.words[7].start, result.words[9].end) == (10.1, 12.8)
    assert result.meta["filled_words"] == 7 and result.meta["cost_usd"] > 0
    assert asr.find_unheard_speech(result.words, wav) == []


def test_invented_or_unreadable_text_is_not_put_on_screen(monkeypatch, tmp_path):
    """Вязь субтитры не нарисуют, а сто слов за три секунды никто не говорил:
    такой кусок остаётся в монтаже без подписи. Сбой модели — то же самое."""
    asr, wav, result = _fill_setup(monkeypatch, tmp_path)
    for text in ("سلام دوستان عزیز", "слово " * 80, "", "..."):
        monkeypatch.setattr(asr, "_text_request", lambda *a, text=text, **k: {"text": text})
        assert asr.fill_unheard(result, wav) == 0 and len(result.words) == 3

    def boom(*a, **k):
        raise RuntimeError("OpenAI 400")

    monkeypatch.setattr(asr, "_text_request", boom)
    assert asr.fill_unheard(result, wav) == 0 and len(result.words) == 3
    monkeypatch.setattr(asr, "_text_request", lambda *a, **k: {"text": "Салом"})
    monkeypatch.setenv("ASR_FILL_UNHEARD", "off")
    assert asr.fill_unheard(result, wav) == 0
    monkeypatch.delenv("ASR_FILL_UNHEARD")
    monkeypatch.setattr(asr.settings, "openai_asr_text_model", "")
    assert asr.fill_unheard(result, wav) == 0


def test_a_recording_heard_as_persian_is_read_by_the_text_model_in_chunks(monkeypatch, tmp_path):
    """Ролик владельца 07.12.2026: таджикский вперемешку с русским, API назвал
    его персидским. Раньше такой ролик шёл локальной модели (семь минут и
    бессмыслица) — теперь модель текста читает его кусками, а локальная модель
    остаётся запасным путём, когда та ничего не дала."""
    asr, wav, _ = _fill_setup(monkeypatch, tmp_path)
    fa = _api_payload("persian", [_api_seg("سلام دوستان", 0.0, 1.0)],
                      [("سلام", 0.0, 0.5), ("دوستان", 0.5, 1.0)], duration=20.0)
    monkeypatch.setattr(asr, "_openai_request", lambda *a, **k: fa)
    monkeypatch.setattr(asr, "_text_request", lambda *a, **k: {"text": "Бародаро, салом алейкум."})
    local = []

    def fake_fw(wav, *, language, model_name):
        local.append(language)
        return asr.ASRResult(words=[], language="tg", backend="faster_whisper", model=model_name)

    monkeypatch.setattr(asr, "_transcribe_faster_whisper", fake_fw)
    got = asr._transcribe_openai(wav, language="ru", model_name="large-v3-turbo")
    assert local == [] and got.language == "tg" and got.meta["heard_language"] == "fa"
    assert [w.text for w in got.words][:3] == ["Бародаро,", "салом", "алейкум."]
    assert got.meta["filled_words"] == len(got.words) and got.meta["cost_usd"] > 0

    monkeypatch.setattr(asr, "_text_request", lambda *a, **k: {"text": ""})
    asr._transcribe_openai(wav, language="ru", model_name="large-v3-turbo")
    assert local == ["tg"]


def test_text_for_unheard_speech_is_left_to_the_chunks():
    """Слова текста, пришедшиеся на речь без слов, общий проход не кладёт: их
    поставят куски, каждое у своего звука, а не размажут по всей паузе."""
    from src.pipeline.asr import lay_text

    words = [_w("если", 46.3, 46.6), _w("что", 46.7, 47.0), _w("пас", 47.2, 47.6)]
    text = "Ҳама касам мешинем бозӣ мекунем. Если что, пас."
    raw, stats = lay_text(words, text, duration=58.0, skip=[(0.6, 46.0)])
    assert [t for t, *_ in raw] == ["Если", "что,", "пас."] and stats["left"] == 5
    raw, stats = lay_text(words, text, duration=58.0)
    assert len(raw) == 8 and stats["inserted"] == 5


def test_the_same_sound_is_not_sent_to_the_text_model_twice(monkeypatch, tmp_path):
    """Кусок, на который модель текста ответила «...», второй запрос не
    разговорит, а стоит он тех же денег. И цена — ровно за отправленные секунды."""
    asr, wav, result = _fill_setup(monkeypatch, tmp_path)
    sent = []
    monkeypatch.setattr(asr, "_text_request",
                        lambda audio, mime, **k: sent.append(audio.name) or {"text": "..."})
    assert asr.fill_unheard(result, wav) == 0 and len(sent) == 1
    assert result.meta["cost_usd"] == pytest.approx((8.5 + 0.3) / 60 * 0.0045, abs=2e-5)
    assert asr.fill_unheard(result, wav) == 0 and len(sent) == 1

    # Запись, услышанная как персидская: модель текста молчит, локальная тоже —
    # общий вход не шлёт тот же звук ещё раз.
    fa = _api_payload("persian", [_api_seg("سلام", 0.0, 1.0)], [("سلام", 0.0, 0.5)], duration=20.0)
    monkeypatch.setattr(asr, "_openai_request", lambda *a, **k: fa)
    monkeypatch.setattr(asr, "_transcribe_faster_whisper", lambda wav, *, language, model_name: (
        asr.ASRResult(words=[], language="tg", backend="faster_whisper", model=model_name)))
    monkeypatch.setattr(asr.settings, "asr_backend", "openai")
    sent.clear()
    got = asr.transcribe(wav, language="ru")
    # Два куска речи — два запроса; повтор дал бы четыре.
    assert len(sent) == 2 and got.words == [] and got.meta["fill_tried"]


def test_local_recognition_does_not_pay_for_the_text_model(monkeypatch, tmp_path):
    """Общий ключ OpenAI есть и у локального распознавания (он нужен режиссёру),
    но платить за модель текста оно не должно."""
    asr, wav, result = _fill_setup(monkeypatch, tmp_path)
    sent = []
    monkeypatch.setattr(asr, "_text_request", lambda *a, **k: sent.append(1) or {"text": "Салом"})
    result.backend = "faster_whisper"
    monkeypatch.setattr(asr, "_transcribe_faster_whisper", lambda *a, **k: result)
    got = asr.transcribe(wav, language="ru", backend="faster_whisper")
    assert sent == [] and len(got.words) == 3 and got.meta["unheard_speech"]


def test_new_words_are_aligned_even_when_there_was_nothing_to_align_before(monkeypatch, tmp_path):
    """Слов первого прохода мало — выравнивать было нечего; после слов модели
    текста выравнивание обязано пройти: они стоят по долям куска."""
    import src.pipeline.align as align

    asr, wav, result = _fill_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(asr, "_text_request",
                        lambda *a, **k: {"text": "Ҳама касам мешинем, бозӣ мекунем."})
    monkeypatch.setattr(asr, "_transcribe_openai", lambda *a, **k: result)
    calls = []

    def fake_align(words, wav, language, *, duration=0.0, stats=None):
        calls.append(len(words))
        return 0 if len(calls) == 1 else len(words)

    monkeypatch.setattr(align, "align_words", fake_align)
    got = asr.transcribe(wav, language="ru", backend="openai")
    assert calls == [3, 8] and got.meta["aligned_words"] == 8 and got.meta["filled_words"] == 5


def test_words_whisper_carried_away_from_their_sound_are_not_added_twice(monkeypatch, tmp_path):
    """Без выравнивания Whisper уносит фразу на 2-3 с раньше речи, и сама речь
    выглядит «речью без слов». Модель текста вернёт те же слова — второй раз
    они в субтитры не идут."""
    asr, wav, result = _fill_setup(monkeypatch, tmp_path)
    result.words = [asr.Word(idx=0, text="Вы", start=9.2, end=9.4),
                    asr.Word(idx=1, text="так", start=9.4, end=9.6),
                    asr.Word(idx=2, text="полюбите", start=9.6, end=9.9)] + result.words
    monkeypatch.setattr(asr, "_speech_spans", lambda _wav, join_ms=500: [(5.0, 8.5), (10.0, 13.0)])
    monkeypatch.setattr(asr, "_text_request", lambda *a, **k: {"text": "Вы так полюбите."})
    assert asr.fill_unheard(result, wav) == 0 and len(result.words) == 6


def test_text_next_to_unheard_speech_is_never_laid_into_the_silence_around_it(monkeypatch, tmp_path):
    """Чужая реплика звучит 4–7 с, вокруг тишина. Её слова из общего текста не
    встают в эту тишину и не дублируются по краям: их ставит кусок, на звук."""
    from src.pipeline.asr import lay_text

    words = [_w("Привет", 0.2, 0.6), _w("друзья", 0.7, 1.2), _w("Пока", 10.0, 10.4), _w("всем", 10.5, 10.9)]
    raw, stats = lay_text(words, "Привет, друзья. Rahmat, katta rahmat sizga. Пока всем.",
                          duration=12.0, skip=[(4.0, 7.0)])
    assert [t for t, *_ in raw] == ["Привет,", "друзья.", "Пока", "всем."] and stats["left"] == 4
    # Длинная чужая речь: крайние слова не остаются в паузе вторым экземпляром.
    words = [_w("если", 46.3, 46.6), _w("что", 46.7, 47.0), _w("пас", 47.2, 47.6)]
    text = " ".join(["Ҳама"] + ["касам"] * 88 + ["братя."]) + " Если что, пас."
    raw, stats = lay_text(words, text, duration=58.0, skip=[(0.6, 46.0)])
    assert [t for t, *_ in raw] == ["Если", "что,", "пас."] and stats["left"] == 90

    # И кусок, оплаченный за эту речь, встаёт на место, а не отклоняется.
    asr, wav, result = _fill_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(asr, "_text_request", lambda *a, **k: {"text": "Rahmat, katta rahmat sizga."})
    assert asr.fill_unheard(result, wav) == 4
    assert all(0.5 <= w.start and w.end <= 9.0 for w in result.words[:4])


def test_foreign_text_is_not_squeezed_into_one_whisper_word():
    """Whisper дал перед русской частью лишнее «Ну», и текст чужой речи лёг бы
    на его 0.2 с вспышкой, а куски поставили бы его второй раз."""
    from src.pipeline.asr import lay_text

    words = [_w("Ну", 46.0, 46.2), _w("если", 46.3, 46.6), _w("что", 46.7, 47.0), _w("пас", 47.2, 47.6)]
    for text, left in (("Ҳама касам мешинем бозӣ мекунем. Если что, пас.", 5),
                       ("Ҳама касам мешинем. Если что, пас.", 3)):
        raw, stats = lay_text(words, text, duration=58.0, skip=[(0.6, 45.8)])
        assert [t for t, *_ in raw] == ["Ну", "Если", "что,", "пас."] and stats["left"] == left, text


def test_a_short_russian_reply_between_foreign_phrases_gets_subtitles(monkeypatch, tmp_path):
    """Владелец 09.12.2026: «когда говорят на одном языке и на русском, то
    русский не показывает субтитры». Реплика в 1.5 с, которую первый проход
    пропустил, теперь тоже уходит модели текста; беречь её от реза монтаж
    по-прежнему начинает только с двух секунд."""
    asr, wav, _ = _fill_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(asr, "_speech_spans", lambda _wav, join_ms=500: [(0.5, 6.0)])
    words = [_w("Салом", 0.5, 1.0), _w("бародар", 1.1, 2.0),
             _w("мешавад", 4.0, 4.6), _w("хуб", 4.7, 6.0)]
    result = asr.ASRResult(words=words, language="tg", duration=20.0,
                           backend="openai", model="whisper-1")
    assert asr.find_unheard_speech(result.words, wav) == [], "кусок 1.5 с монтаж не бережёт"
    monkeypatch.setattr(asr, "_text_request", lambda *a, **k: {"text": "ну давай."})
    assert asr.fill_unheard(result, wav) == 2
    assert [w.text for w in result.words] == ["Салом", "бародар", "ну", "давай.", "мешавад", "хуб"]
    assert all(2.0 <= w.start and w.end <= 4.0 for w in result.words[2:4])


def test_uzbek_heard_where_russian_was_expected_is_read_in_chunks(monkeypatch, tmp_path):
    """Запись, которую whisper-1 назвал узбекской, хотя ждали русский, — у наших
    авторов это узбекский вперемешку с русским. Её читает модель текста кусками,
    каждый на своём языке; ничего не дала — остаётся ответ whisper-1."""
    asr, wav, _ = _fill_setup(monkeypatch, tmp_path)
    uz = _api_payload("uzbek", [_api_seg("Salom do'stlar", 0.5, 2.0)],
                      [("Salom", 0.5, 1.0), ("do'stlar", 1.1, 2.0)], duration=20.0)
    monkeypatch.setattr(asr, "_openai_request", lambda *a, **k: uz)
    monkeypatch.setattr(asr, "_text_request",
                        lambda *a, **k: {"text": "Salom do'stlar, короче смотрите."})
    got = asr._transcribe_openai(wav, language="ru", model_name="large-v3-turbo")
    assert got.meta["heard_language"] == "uz" and got.meta["filled_words"] == len(got.words)
    assert "смотрите." in [w.text for w in got.words]

    monkeypatch.setattr(asr, "_text_request", lambda *a, **k: {"text": ""})
    got = asr._transcribe_openai(wav, language="ru", model_name="large-v3-turbo")
    assert [w.text for w in got.words][:2] == ["Salom", "do'stlar"] and got.meta["fill_tried"]

    # Узбекский там, где русский и не ждали, — обычная запись, без кусков.
    monkeypatch.setattr(asr, "_text_request", lambda *a, **k: {"text": "Salom do'stlar"})
    got = asr._transcribe_openai(wav, language="uz", model_name="large-v3-turbo")
    assert not got.meta.get("filled_words")


# ------------------------------------------------------------------ одно письмо на запись
#
# Ролик владельца 09.12.2026: таджикская речь, куски распознаны независимо —
# часть вышла латиницей («Assalomu alaykum», «Tojikiston so'mdan», «Rost»),
# часть кириллицей («Салом хоҳар», «албатта»), а слово «panҷоҳ» — двумя
# письмами сразу. Таджикский пишется кириллицей: латиница в нём — ошибка.


def _texts(words):
    return [w.text for w in words]


def _ws(*texts):
    return [_w(t, i * 0.5, i * 0.5 + 0.4) for i, t in enumerate(texts)]


def test_tajik_written_in_latin_is_shown_in_cyrillic():
    from src.pipeline.asr import unify_script

    words = _ws("Assalomu", "alaykum.", "Tojikiston", "so'mdan.", "panҷоҳ", "rubl", "mayda",
                "сум", "mayda.", "Rost.", "Салом", "хоҳар.", "албатта", "aga.")
    assert unify_script(words, "tg") == 10
    assert _texts(words) == ["Ассалому", "алайкум.", "Тоҷикистон", "сӯмдан.", "панҷоҳ", "рубл",
                             "майда", "сум", "майда.", "Рост.", "Салом", "хоҳар.", "албатта",
                             "ага."]
    assert unify_script(words, "tg") == 0, "второй проход ничего не находит"


@pytest.mark.parametrize(("latin", "cyrillic"), [
    ("G'arm", "Ғарм"), ("Shahr", "Шаҳр"), ("choy", "чой"), ("dunyo", "дунё"), ("yak", "як"),
    ("ma'no", "маъно"), ("qishloq", "қишлоқ"), ("xona", "хона"), ("tojikiy", "тоҷикӣ"),
    ("erkak", "эркак"), ("Salom", "Салом"), ("oʻzbek", "ӯзбек"), ("Yusuf,", "Юсуф,"),
    ("«hozir»", "«ҳозир»"), ("bale!", "бале!"),
])
def test_latin_spelling_maps_onto_tajik_letters(latin, cyrillic):
    from src.pipeline.asr import unify_script

    words = _ws(latin)
    unify_script(words, "tg")
    assert _texts(words) == [cyrillic]


def test_names_keep_their_latin_spelling():
    """Название посреди кириллической фразы — не ошибка письма: «iPhone»,
    «BMW», «4K» и слово из `ASR_KEYTERMS` остаются как есть."""
    from src.pipeline import asr

    words = _ws("Ман", "дар", "YouTube", "ва", "iPhone", "4K", "BMW", "дорам,", "бо", "Cliply",
                "ва", "Instagram", "ҳам.")
    assert asr.unify_script(words, "tg") == 0
    assert _texts(words)[2:7] == ["YouTube", "ва", "iPhone", "4K", "BMW"]


def test_keyterms_stay_as_written(monkeypatch):
    from src.pipeline import asr

    monkeypatch.setattr(asr.settings, "asr_keyterms", "rost, Coffee Bon")
    words = _ws("Rost", "mayda", "bon.")
    asr.unify_script(words, "tg")
    assert _texts(words) == ["Rost", "майда", "bon."]


def test_other_recordings_keep_their_script():
    """Узбекский пишется латиницей, а в русской речи бывают английские слова:
    без таджикской речи в записи письмо не трогается."""
    from src.pipeline.asr import unify_script

    uzbek = _ws("Salom", "do'stlar,", "короче", "смотрите.")
    assert unify_script(uzbek, "uz") == 0 and _texts(uzbek)[:2] == ["Salom", "do'stlar,"]
    russian = _ws("Это", "просто", "good", "vibes,", "ҳа.")
    assert unify_script(russian, "ru") == 0 and _texts(russian)[2] == "good"


def test_tajik_is_known_by_its_letters_and_by_what_the_model_heard():
    """whisper-1 таджикскую запись называет и узбекской. Таджикскую речь выдают
    буквы ҷ ӣ ӯ (их нет ни в русском, ни в узбекском письме) и язык, который
    модель текста назвала в ответе на кусок."""
    from src.pipeline.asr import unify_script

    words = _ws("Assalomu", "alaykum.", "Панҷоҳ", "рубл.")
    assert unify_script(words, "uz") == 2 and _texts(words)[:2] == ["Ассалому", "алайкум."]
    words = _ws("Assalomu", "alaykum.", "Салом.")
    assert unify_script(words, "uz", heard=["tg"]) == 2
    words = _ws("Assalomu", "alaykum.", "Салом.")
    assert unify_script(words, "uz", heard=["uz", "ru"]) == 0


def test_a_latin_chunk_of_a_tajik_recording_is_asked_again_in_cyrillic(monkeypatch, tmp_path):
    """Кусок, который модель текста записала латиницей, спрашивается ещё раз —
    с подсказкой письма (`prompt`, по документации OpenAI он выбирает письмо
    языка): слова тогда не просто переписаны буквами, а расслышаны заново."""
    asr, wav, result = _fill_setup(monkeypatch, tmp_path)
    result.language = "tg"
    asked = []

    def fake_text(audio, mime, *, language, client, prompt=None):
        asked.append(prompt)
        if prompt:
            return {"text": "Ассалому алейкум, панҷоҳ рубл майда надоред?",
                    "languages": [{"code": "tg"}]}
        return {"text": "Assalomu alaykum, panjoh rubl mayda nadored?",
                "languages": [{"code": "uz"}]}

    monkeypatch.setattr(asr, "_text_request", fake_text)
    assert asr.fill_unheard(result, wav) == 6
    assert asked[0] is None and "тоҷикӣ" in asked[1] and len(asked) == 2
    assert _texts(result.words)[:6] == ["Ассалому", "алейкум,", "панҷоҳ", "рубл", "майда",
                                        "надоред?"]
    assert result.meta["fill_languages"] == ["tg", "uz"]
    # Оба запроса оплачены.
    assert result.meta["cost_usd"] == pytest.approx(2 * (8.5 + 0.3) / 60 * 0.0045, abs=2e-5)


@pytest.mark.parametrize("second", ["latin", "error", "echo"])
def test_a_chunk_that_stays_latin_is_spelled_in_cyrillic_anyway(monkeypatch, tmp_path, second):
    """Подсказка не помогла, API её отклонил или модель вернула саму подсказку —
    кусок не теряется: его слова переписываются кириллицей по буквам."""
    asr, wav, result = _fill_setup(monkeypatch, tmp_path)
    asked = []

    def fake_text(audio, mime, *, language, client, prompt=None):
        asked.append(prompt)
        if not prompt:
            return {"text": "Assalomu alaykum. Панҷоҳ rubl mayda."}
        if second == "error":
            raise RuntimeError("OpenAI gpt-transcribe 400: prompt is not supported")
        return {"text": prompt if second == "echo" else "Assalomu alaykum. Panjoh rubl mayda."}

    monkeypatch.setattr(asr, "_text_request", fake_text)
    assert asr.fill_unheard(result, wav) == 5 and len(asked) == 2
    assert asr.unify_script(result.words, result.language, asr.heard_languages(result)) == 4
    assert _texts(result.words)[:5] == ["Ассалому", "алайкум.", "Панҷоҳ", "рубл", "майда."]
    # Отклонённый запрос не оплачен, выполненный — оплачен.
    paid = 1 if second == "error" else 2
    assert result.meta["cost_usd"] == pytest.approx(paid * (8.5 + 0.3) / 60 * 0.0045, abs=2e-5)


def test_cyrillic_chunks_are_not_asked_twice(monkeypatch, tmp_path):
    """Второй запрос — только куску, записанному латиницей, и только в
    таджикской записи: узбекская речь остаётся латиницей и стоит как раньше."""
    asr, wav, result = _fill_setup(monkeypatch, tmp_path)
    result.language = "tg"
    sent = []
    monkeypatch.setattr(asr, "_text_request",
                        lambda *a, **k: sent.append(k) or {"text": "Салом хоҳар, албатта aga."})
    assert asr.fill_unheard(result, wav) == 4 and len(sent) == 1

    asr, wav, result = _fill_setup(monkeypatch, tmp_path)
    sent.clear()
    monkeypatch.setattr(asr, "_text_request",
                        lambda *a, **k: sent.append(k) or {"text": "Salom do'stlar, qalaysiz?"})
    assert asr.fill_unheard(result, wav) == 3 and len(sent) == 1
    assert _texts(result.words)[:3] == ["Salom", "do'stlar,", "qalaysiz?"]


def test_the_script_hint_is_sent_as_a_prompt(monkeypatch, tmp_path):
    from src.pipeline import asr

    requests = _fake_api(monkeypatch, [(200, {"text": "Салом"}), (200, {"text": "Салом"})],
                         text_model="gpt-transcribe", keyterms="Cliply")
    wav = _wav(tmp_path / "a.wav", [(0.0, 1.0)])
    with asr._openai_client() as client:
        asr._text_request(wav, "audio/wav", language=None, client=client, prompt="Гуфтугӯ")
        asr._text_request(wav, "audio/wav", language=None, client=client)
    first, second = _form(requests[0]), _form(requests[1])
    assert 'name="prompt"' in first and "Гуфтугӯ" in first and 'name="keywords[]"' in first
    assert 'name="prompt"' not in second


def test_the_script_is_put_right_after_any_backend(monkeypatch, tmp_path):
    """Письмо выправляется и на выходе распознавания любым бэкендом."""
    from src.pipeline import asr

    wav = _wav(tmp_path / "a.wav", [(0.0, 2.0)])
    monkeypatch.setattr(asr.settings, "asr_backend", "faster_whisper")
    monkeypatch.setattr(asr, "_transcribe_faster_whisper", lambda wav, *, language, model_name: (
        asr.ASRResult(words=_ws("Salom", "бародар,", "panҷоҳ", "rubl."), language="tg",
                      backend="faster_whisper", model=model_name, duration=2.0)))
    got = asr.transcribe(wav, language="ru")
    assert _texts(got.words) == ["Салом", "бародар,", "панҷоҳ", "рубл."]
    assert got.meta["script_fixed"] == 3


# ------------------------------------------------------------------ песня: текст прямо по звуку


def test_inserted_words_without_room_borrow_time_instead_of_flashing():
    """Песня 15.12.2026: 14 слов вставки делили 0.06 с одного соседа и мелькали
    одним кадром. Теперь к ним отходят предыдущие слова — на слово не меньше
    `_GAP_PER_WORD`."""
    from src.pipeline.asr import _GAP_PER_WORD, lay_text

    words = [_w("дай", 39.44, 45.15), _w("мне", 45.15, 45.35), _w("ответ", 45.35, 45.46),
             _w("милашка", 45.46, 45.47), _w("на", 45.52, 45.66), _w("закате", 45.66, 46.02),
             _w("мы", 46.02, 46.38), _w("с", 46.51, 46.70), _w("тобою", 46.70, 47.24)]
    text = ("Дай мне ответ, милашка, дай мне ответ, милашка. Если всё решено, милашка, "
            "одень кольцо. На закате мы с тобою.")
    raw, stats = lay_text(words, text, duration=50.0)
    assert [r[0] for r in raw][:4] == ["Дай", "мне", "ответ,", "милашка,"]
    assert stats["inserted"] == 10
    respread = raw[: [r[0] for r in raw].index("На")]
    squeezed = [r for r in respread if r[2] - r[1] < _GAP_PER_WORD - 1e-6]
    assert not squeezed, squeezed
    assert all(a[2] <= b[1] + 1e-6 for a, b in zip(raw, raw[1:])), "слова встали не по порядку"
    assert raw[-5][0] == "На" and raw[-5][1] == 45.52, "слова после вставки сдвинулись"


def _song_setup(monkeypatch, tmp_path, aligned, spans):
    from src.pipeline import align

    asr, wav, result = _fill_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(asr, "_speech_spans", lambda _wav, join_ms=500: spans)
    monkeypatch.setattr(align, "run_alignment", lambda texts, *a, **k: aligned[: len(texts)])
    return asr, wav, result


def test_a_song_takes_the_text_model_words_aligned_straight_to_the_sound(monkeypatch, tmp_path):
    """Тайминги whisper-1 на пении врут — текст модели текста выравнивается по
    звуку сам. Фраза над проигрышем без голоса («сауди, сауди») выбрасывается."""
    text = "Я быть хочу с тобою. Сауди, сауди, сауди. Дай мне ответ, милашка."
    aligned = [[1.7, 1.8, 0.7], [2.0, 2.2, 0.3], [2.3, 2.7, 0.1], [2.8, 2.9, 0.9], [3.1, 3.6, 0.6],
               [9.4, 10.2, 0.4], [10.6, 11.1, 0.0], [11.9, 13.4, 0.2],
               [17.2, 17.4, 0.5], [17.5, 17.6, 0.3], [17.8, 18.1, 0.1], [18.2, 19.0, 0.7]]
    asr, wav, result = _song_setup(monkeypatch, tmp_path, aligned,
                                   [(1.6, 4.0), (11.85, 12.2), (17.0, 19.2)])
    result.meta["text_model_text"] = text
    assert asr.align_text_first(result, wav, beat=0.46)
    assert [w.text for w in result.words] == ["Я", "быть", "хочу", "с", "тобою.",
                                              "Дай", "мне", "ответ,", "милашка."]
    assert [w.idx for w in result.words] == list(range(9))
    assert (result.words[0].start, result.words[-1].end) == (1.7, 19.0)
    assert result.meta["text_first"]["dropped"] == ["Сауди, сауди, сауди."]
    assert result.raw_text == text


def _chorus_setup(monkeypatch, tmp_path, heard, table):
    """Припев, потом подменённая фраза над пением, потом куплет. `table` —
    ответ выравнивания по числу слов: после замены слов больше."""
    from src.pipeline import align

    asr, wav, result = _song_setup(monkeypatch, tmp_path, [], [(0.5, 12.5)])
    calls = []

    def fake_run(texts, *a, **k):
        calls.append(list(texts))
        return table.get(len(texts))

    monkeypatch.setattr(align, "run_alignment", fake_run)
    result.meta["text_model_text"] = "Дай мне ответ, милашка. Сауди, сауди, сауди. На закате мы."
    result.meta["heard_words"] = heard
    return asr, wav, result, calls


_CHORUS = [[1.0, 1.4, 0.6], [1.5, 1.9, 0.5], [2.0, 2.4, 0.7], [2.5, 3.0, 0.4]]
_VERSE = [[10.0, 10.4, 0.6], [10.5, 11.2, 0.5], [11.3, 12.0, 0.4]]


def test_a_sentence_the_recognizer_did_not_hear_there_becomes_the_repeat_it_heard(
        monkeypatch, tmp_path):
    """Песня 15.12.2026, второй прогон: gpt-transcribe схлопнул второй проход
    припева и написал там «сауди» по пению. whisper-1 на том месте слышал
    припев, а он в тексте есть — фраза заменяется им и выравнивается заново,
    только на своём куске, и берётся, раз слова встали там же, где у whisper-1."""
    heard = [("дай", 1.0, 1.4), ("мне", 1.5, 1.9), ("ответ", 2.0, 2.4), ("милашка", 2.5, 3.0),
             ("Дай", 5.0, 5.5), ("мне", 5.6, 6.0), ("ответ", 6.1, 6.6), ("милашка", 6.8, 7.9),
             ("на", 10.0, 10.4), ("закате", 10.5, 11.2)]
    sung = [[5.2, 5.9, 0.9], [6.0, 6.9, 0.8], [7.0, 7.9, 0.9]]
    # Время куска — от его начала (5.2); уверенность на пении низкая — не помеха.
    again = [[0.0, 0.4, 0.1], [0.5, 0.9, 0.2], [1.1, 1.6, 0.1], [1.8, 2.7, 0.2]]
    asr, wav, result, calls = _chorus_setup(
        monkeypatch, tmp_path, heard, {10: _CHORUS + sung + _VERSE, 4: again})
    assert asr.align_text_first(result, wav, beat=0.4)
    assert [w.text for w in result.words] == ["Дай", "мне", "ответ,", "милашка.",
                                              "Дай", "мне", "ответ,", "милашка.", "На", "закате", "мы."]
    assert [(w.start, w.end) for w in result.words[4:8]] == [(5.2, 5.6), (5.7, 6.1), (6.3, 6.8), (7.0, 7.9)]
    assert (result.words[3].end, result.words[8].start) == (3.0, 10.0), "соседи остались на месте"
    assert calls[1] == ["Дай", "мне", "ответ,", "милашка."]
    assert result.meta["text_first"]["replaced"] == ["Сауди, сауди, сауди."]
    assert result.meta["text_first"]["dropped"] == []


def test_a_sentence_the_recognizer_did_not_hear_and_nothing_to_put_there_is_dropped(
        monkeypatch, tmp_path):
    heard = [("раз", 5.0, 5.5), ("два", 5.6, 6.0), ("три", 6.1, 6.6), ("четыре", 6.8, 7.9)]
    sung = [[5.0, 5.9, 0.9], [6.0, 6.9, 0.8], [7.0, 7.9, 0.9]]
    asr, wav, result, calls = _chorus_setup(monkeypatch, tmp_path, heard,
                                            {10: _CHORUS + sung + _VERSE})
    assert asr.align_text_first(result, wav)
    assert [w.text for w in result.words] == ["Дай", "мне", "ответ,", "милашка.", "На", "закате", "мы."]
    assert result.meta["text_first"]["dropped"] == ["Сауди, сауди, сауди."]
    assert len(calls) == 1, "заменять нечем — второе выравнивание не нужно"


def test_a_repeat_that_does_not_fit_the_sound_leaves_the_sentence_out(monkeypatch, tmp_path):
    heard = [("Дай", 5.0, 5.5), ("мне", 5.6, 6.0), ("ответ", 6.1, 6.6), ("милашка", 6.8, 7.9)]
    sung = [[5.0, 5.9, 0.9], [6.0, 6.9, 0.8], [7.0, 7.9, 0.9]]
    # Копия встала в конец куска — не там, где её слова слышал whisper-1.
    lost = [[2.0, 2.1, 0.9], [2.1, 2.2, 0.9], [2.2, 2.3, 0.9], [2.3, 2.7, 0.9]]
    asr, wav, result, calls = _chorus_setup(
        monkeypatch, tmp_path, heard, {10: _CHORUS + sung + _VERSE, 4: lost})
    assert asr.align_text_first(result, wav)
    assert [w.text for w in result.words] == ["Дай", "мне", "ответ,", "милашка.", "На", "закате", "мы."]
    assert result.meta["text_first"]["dropped"] == ["Сауди, сауди, сауди."]
    assert result.meta["text_first"]["replaced"] == []


def test_a_sentence_the_recognizer_heard_alike_stays(monkeypatch, tmp_path):
    """Совпало со словами whisper-1 хоть отчасти, или им сравнивать не с чем, —
    фраза остаётся как есть."""
    heard = [("сауди", 5.0, 5.5), ("сауди", 5.6, 6.0), ("да", 6.1, 6.6), ("ну", 6.8, 7.9),
             ("на", 10.0, 10.4), ("закате", 10.5, 11.2)]
    sung = [[5.0, 5.9, 0.9], [6.0, 6.9, 0.8], [7.0, 7.9, 0.9]]
    asr, wav, result, calls = _chorus_setup(monkeypatch, tmp_path, heard,
                                            {10: _CHORUS + sung + _VERSE})
    assert asr.align_text_first(result, wav)
    assert [w.text for w in result.words][4:7] == ["Сауди,", "сауди,", "сауди."]
    assert result.meta["text_first"] == {"sure": 1.0, "dropped": [], "replaced": []}
    assert len(calls) == 1


def test_the_text_model_words_lose_to_words_that_fit_the_sound_better(monkeypatch, tmp_path):
    aligned = [[1.0 + i, 1.5 + i, 0.4 if i % 3 == 0 else 0.1] for i in range(6)]
    asr, wav, result = _song_setup(monkeypatch, tmp_path, aligned, [(0.0, 10.0)])
    result.meta["text_model_text"] = "раз два три четыре пять шесть"
    before = [w.text for w in result.words]
    assert not asr.align_text_first(result, wav), "уверенных треть — ниже планки пения"
    aligned[:] = [[1.0 + i, 1.5 + i, 0.4 if i else 0.1] for i in range(6)]  # 5 из 6
    assert not asr.align_text_first(result, wav, beat=0.9), "распознавание сошлось лучше"
    assert [w.text for w in result.words] == before
    result.meta.pop("text_model_text")
    assert not asr.align_text_first(result, wav), "без текста модели текста пути нет"


def test_transcribe_falls_back_to_the_text_when_the_words_do_not_fit(monkeypatch, tmp_path):
    import src.pipeline.align as align

    asr, wav, result = _fill_setup(monkeypatch, tmp_path)
    result.meta["text_model_text"] = "Если что, пас."
    monkeypatch.setattr(asr, "_transcribe_openai", lambda *a, **k: result)
    monkeypatch.setattr(asr, "fill_unheard", lambda *a, **k: 0)

    def fake_align(words, wav, language, *, duration=0.0, stats=None):
        stats["sure"] = 0.4
        return 0

    seen = []

    def fake_first(res, wav, *, beat=None):
        seen.append(beat)
        return True

    monkeypatch.setattr(align, "align_words", fake_align)
    monkeypatch.setattr(asr, "align_text_first", fake_first)
    got = asr.transcribe(wav, language="ru", backend="openai")
    assert seen == [0.4] and got.meta["aligned_words"] == len(got.words)
    assert "trimmed_words" not in got.meta, "эвристики Whisper поверх выравнивания не нужны"
