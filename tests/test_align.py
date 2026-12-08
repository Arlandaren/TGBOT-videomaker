"""Выравнивание слов по звуку: что делается с ответом модели (сама модель —
отдельный процесс со своим окружением, здесь он подменён)."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.core.edl import Word
from src.pipeline import align

_real_room = align.room_for_worker


@pytest.fixture(autouse=True)
def _room(monkeypatch):
    """Память машины, на которой идут тесты, на их исход не влияет."""
    monkeypatch.setattr(align, "room_for_worker", lambda *a, **k: True)


def ws(spec):
    return [Word(idx=i, text=t, start=s, end=e) for i, (t, s, e) in enumerate(spec)]


def test_words_take_their_time_from_the_sound():
    """Ролик владельца 06.12.2026: Whisper поставил «Это только» на 1.2 с раньше
    звука. Слова встают на время своих букв, порядок и текст не меняются."""
    words = ws([("нами.", 27.78, 27.84), ("Это", 27.84, 28.10), ("только", 28.10, 29.42),
                ("начало,", 29.42, 30.0)])
    moved = align.apply_alignment(words, [[27.52, 27.78, 0.99], [29.0, 29.1, 1.0],
                                          [29.18, 29.42, 0.99], [29.46, 29.9, 1.0]])
    assert moved == 4
    assert [(w.start, w.end) for w in words] == [(27.52, 27.78), (29.0, 29.1), (29.18, 29.42),
                                                 (29.46, 29.9)]
    assert [w.text for w in words] == ["нами.", "Это", "только", "начало,"]


def test_a_word_the_model_cannot_spell_stays_between_its_neighbours():
    """Цифры и латиница модели не по буквам: такое слово держит своё время, но
    не вылезает за выровненных соседей. Предлог в один кадр получает пол."""
    words = ws([("через", 12.0, 12.3), ("2", 12.9, 13.5), ("3", 13.5, 13.7), ("недели", 13.7, 14.2),
                ("с", 14.2, 14.8), ("нами", 14.8, 14.86)])
    align.apply_alignment(words, [[12.1, 12.4, 1.0], None, None, [13.3, 13.9, 1.0],
                                  [14.5, 14.52, 0.9], [14.56, 14.9, 1.0]])
    starts = [w.start for w in words]
    assert starts == sorted(starts)
    assert words[0].end <= words[1].start and words[2].end <= words[3].start == 13.3
    assert all(w.end > w.start for w in words)
    # Предлог «с» модель нашла на один кадр (20 мс): он получает пол длительности,
    # но не дальше начала следующего слова.
    assert words[4].end - words[4].start == pytest.approx(0.06) and words[4].end <= words[5].start


def test_alignment_of_a_text_the_sound_does_not_contain_is_refused():
    """Чужой язык или выдумка распознавания: буквы «находятся» где попало, с
    нулевой уверенностью. Такое выравнивание хуже таймингов Whisper."""
    words = ws([("раз", 0.0, 0.4), ("два", 0.5, 0.9), ("три", 1.0, 1.4), ("пять", 1.5, 1.9)])
    before = [(w.start, w.end) for w in words]
    bad = [[5.0, 5.1, 0.01], [5.2, 5.3, 0.02], [5.4, 5.5, 0.9], [5.6, 5.7, 0.0]]
    assert align.apply_alignment(words, bad) == 0
    assert align.apply_alignment(words, bad[:2]) == 0  # ответ не той длины
    assert [(w.start, w.end) for w in words] == before


def test_no_environment_or_a_crash_leaves_the_recognised_times(monkeypatch, tmp_path):
    words = ws([("раз", 0.0, 0.4), ("два", 0.5, 0.9), ("три", 1.0, 1.4)])
    before = [(w.start, w.end) for w in words]
    wav = tmp_path / "a.wav"
    monkeypatch.setattr(align, "align_python", lambda: None)
    assert align.align_words(words, wav, "ru") == 0
    monkeypatch.setattr(align, "align_python", lambda: "python")

    def boom(*a, **k):
        raise RuntimeError("нет модели")

    monkeypatch.setattr(align, "_run_worker", boom)
    assert align.align_words(words, wav, "ru") == 0
    assert align.align_words(words, wav, "uz") == 0  # модели для языка нет
    assert [(w.start, w.end) for w in words] == before

    monkeypatch.setattr(align, "_run_worker",
                        lambda *a, **k: [[0.1, 0.3, 1.0], [0.6, 0.8, 1.0], [1.2, 1.5, 0.9]])
    assert align.align_words(words, wav, "ru") == 3
    assert words[2].start == 1.2
    monkeypatch.setenv("ALIGN_WORDS", "0")
    assert align.align_words(words, wav, "ru") == 0


def test_the_worker_script_spells_words_with_the_model_alphabet():
    from src.pipeline.align_worker import targets_of

    vocab = {c: i for i, c in enumerate("|абвгдежзийклмнопрстуфхцчшщъыьэюя")}
    targets, owner = targets_of(["Ёж,", "2", "Welcome", "в", "лесу!"], vocab, vocab["|"])
    spelled = "".join("|абвгдежзийклмнопрстуфхцчшщъыьэюя"[t] for t in targets)
    assert spelled == "еж|в|лесу"
    assert owner == [0, 0, -1, 3, -1, 4, 4, 4, 4]
    assert Path(align.__file__).with_name("align_worker.py").exists()


def test_a_run_of_unaligned_words_keeps_its_order_when_squeezed():
    """«стоит 2 3 500 рублей»: цифры выравнивание не находит, а Whisper унёс их
    на семь секунд раньше. Серия встаёт между соседями по порядку, без наложений."""
    from src.pipeline.align import apply_alignment

    words = [Word(idx=0, text="это", start=19.0, end=19.4), Word(idx=1, text="стоит", start=19.5, end=20.0),
             Word(idx=2, text="2", start=12.9, end=13.5), Word(idx=3, text="3", start=13.5, end=13.51),
             Word(idx=4, text="500", start=13.6, end=14.2), Word(idx=5, text="рублей", start=20.3, end=20.8),
             Word(idx=6, text="всего", start=20.9, end=21.3)]
    aligned = [[19.0, 19.4, 0.9], [19.5, 20.0, 0.9], None, None, None, [20.3, 20.8, 0.9], [20.9, 21.3, 0.9]]
    assert apply_alignment(words, aligned) == 0  # выровненные стояли на месте
    aligned[0] = [19.1, 19.4, 0.9]
    assert apply_alignment(words, aligned) == 1
    starts = [w.start for w in words]
    assert starts == sorted(starts), starts
    assert all(20.0 <= w.start and w.end <= 20.3 for w in words[2:5]), words[2:5]
    assert all(a.end <= b.start + 1e-6 for a, b in zip(words[2:5], words[3:6])), words[2:6]


def test_unaligned_words_at_the_end_do_not_run_past_the_clip():
    from src.pipeline.align import apply_alignment

    words = [Word(idx=0, text="всё", start=9.0, end=9.3), Word(idx=1, text="будет", start=9.3, end=9.6),
             Word(idx=2, text="хорошо", start=9.6, end=9.95), Word(idx=3, text="OK", start=3.0, end=3.4),
             Word(idx=4, text="go", start=3.4, end=3.8)]
    aligned = [[9.05, 9.3, 0.9], [9.3, 9.6, 0.9], [9.6, 9.95, 0.9], None, None]
    assert apply_alignment(words, aligned, duration=10.0) == 1
    assert words[3].start >= 9.95 and words[4].end <= 10.03 and words[3].start <= words[4].start


def test_garbage_from_the_worker_leaves_the_words_alone(monkeypatch, tmp_path):
    import src.pipeline.align as align

    words = [Word(idx=i, text=t, start=float(i), end=i + 0.5) for i, t in enumerate("раз два три четыре".split())]
    before = [(w.start, w.end) for w in words]
    monkeypatch.setattr(align, "align_python", lambda: "python")
    for junk in (None, [[0.1], [0.2], [0.3], [0.4]], [["a", "b", "c"]] * 4, "нет"):
        monkeypatch.setattr(align, "_run_worker", lambda *a, junk=junk, **k: junk)
        assert align.align_words(words, tmp_path / "a.wav", "ru", duration=5.0) == 0
        assert [(w.start, w.end) for w in words] == before


def test_alignment_waits_for_room_in_the_service_memory(monkeypatch, tmp_path):
    """Не хватило памяти службе — systemd остановит её со всеми роликами в работе."""
    import src.pipeline.align as align

    words = [Word(idx=i, text=t, start=float(i), end=i + 0.5) for i, t in enumerate("раз два три".split())]
    ran = []
    assert _real_room(str(tmp_path / "нет-такого")) is True
    monkeypatch.setattr(align, "align_python", lambda: "python")
    monkeypatch.setattr(align, "_run_worker", lambda *a, **k: ran.append(1) or [None] * 3)
    monkeypatch.setattr(align, "room_for_worker", lambda: False)
    assert align.align_words(words, tmp_path / "a.wav", "ru", duration=5.0) == 0 and ran == []


def test_an_unaligned_word_that_only_touches_its_neighbour_stays_at_its_sound():
    """Наезд на соседа в пару кадров — не повод уносить слово: «5 причин» после
    десяти секунд музыки вставало в ноль, а «iPhone» после паузы — на пять секунд
    раньше звука."""
    from src.pipeline.align import apply_alignment

    words = [Word(idx=0, text="5", start=10.2, end=10.5), Word(idx=1, text="причин", start=10.5, end=11.0),
             Word(idx=2, text="купить", start=11.0, end=11.4), Word(idx=3, text="дом", start=11.4, end=11.8)]
    assert apply_alignment(words, [None, [10.48, 11.0, 0.9], [11.02, 11.4, 0.9], [11.45, 11.8, 0.9]])
    assert (words[0].start, words[0].end) == (10.2, 10.48)

    words = [Word(idx=0, text="вот", start=4.2, end=4.5), Word(idx=1, text="так.", start=4.6, end=5.0),
             Word(idx=2, text="iPhone", start=10.2, end=10.75), Word(idx=3, text="стоит", start=10.75, end=11.2),
             Word(idx=4, text="дорого", start=11.2, end=11.8)]
    assert apply_alignment(words, [[4.25, 4.5, 0.9], [4.6, 5.0, 0.9], None, [10.7, 11.2, 0.9], [11.2, 11.8, 0.9]])
    assert (words[2].start, words[2].end) == (10.2, 10.7)

    # Первое слово ролика, которое Whisper унёс ЗА соседа, встаёт перед ним, а не в ноль.
    words = [Word(idx=0, text="5", start=12.0, end=12.3), Word(idx=1, text="причин", start=10.5, end=11.0),
             Word(idx=2, text="купить", start=11.0, end=11.4), Word(idx=3, text="дом", start=11.4, end=11.8)]
    assert apply_alignment(words, [None, [10.48, 11.0, 0.9], [11.02, 11.4, 0.9], [11.45, 11.8, 0.9]])
    assert (words[0].start, words[0].end) == (10.18, 10.48)


def test_a_word_squeezed_between_touching_neighbours_still_has_a_length():
    from src.pipeline.align import apply_alignment

    words = [Word(idx=0, text="в", start=1.0, end=1.5), Word(idx=1, text="5", start=3.0, end=3.2),
             Word(idx=2, text="доме", start=1.55, end=2.0), Word(idx=3, text="живут", start=2.0, end=2.5)]
    assert apply_alignment(words, [[1.1, 1.55, 0.9], None, [1.55, 2.0, 0.9], [2.05, 2.5, 0.9]])
    assert words[1].end - words[1].start >= 0.05 and words[1].end <= words[2].start
    assert [w.start for w in words] == sorted(w.start for w in words)


def test_the_memory_limit_of_the_service_is_read_from_its_cgroup(tmp_path):
    from src.pipeline.align import ALIGN_NEEDS_BYTES

    room_for_worker = _real_room
    unit = tmp_path / "sys" / "user.slice" / "app.slice" / "reelbot-worker.service"
    unit.mkdir(parents=True)
    (tmp_path / "cgroup").write_text("0::/user.slice/app.slice/reelbot-worker.service\n")
    (unit / "memory.max").write_text(f"{4 * 1024**3}\n")
    (unit / "memory.stat").write_text(f"anon {2 * 1024**3}\nfile {10 * 1024**3}\nshmem 0\n")
    args = (str(tmp_path / "cgroup"), str(tmp_path / "sys"))
    assert room_for_worker(*args) is False  # 4 ГБ лимита, 2 ГБ занято: под модель места нет
    (unit / "memory.stat").write_text(f"anon {100 * 1024**2}\nfile {10 * 1024**3}\nshmem 0\n")
    assert room_for_worker(*args) is True  # файловый кеш не в счёт
    (unit / "memory.max").write_text("max\n")
    (unit.parent / "memory.max").write_text(f"{ALIGN_NEEDS_BYTES - 1}\n")
    (unit.parent / "memory.stat").write_text("anon 0\nshmem 0\n")
    assert room_for_worker(*args) is False  # лимит стоит выше по дереву
