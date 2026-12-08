"""Щелчок клавиши на появлении слов субтитра (просьба владельца 08.12.2026).

Проверяется расстановка (где щёлкает и где нет), время щелчка в ролике и
сведение: все щелчки уходят в микс одной дорожкой, а не входом на каждый.
Сам звук меряется по файлу — длина, пик, доли энергии по полосам.
"""

from __future__ import annotations

import wave

import numpy as np
import pytest

from src.core.config import settings as default_settings
from src.core.edl import EDL, Broll, BrollAnim, CaptionBlock, CaptionWord, Cut, Emphasis, Word
from src.core.overlay_models import Scene, Visuals
from src.core.preset import load_preset
from src.core.proc import ffmpeg
from src.core.render_plan import word_reveals
from src.pipeline import audio_post
from src.pipeline.audio_post import (
    KEY_MIN_GAP_S,
    KEY_TRIM_DB,
    SAMPLE_RATE,
    SFX_KEYS,
    SFX_PROFILES,
    SFX_SWISH,
    build_audio,
    plan_sfx,
    sfx_marks,
    synth_sfx,
)

PRESET = load_preset("spotlight")
GAIN = PRESET.audio.sfx_gain_db


def cfg_with(tmp_path, **kw):
    base = dict(sfx_dir=tmp_path / "sfx", music_dir=tmp_path / "music")
    base.update(kw)
    return default_settings.model_copy(update=base)


def talk(*, n_words: int = 15, step: float = 0.5, loud=(), **kw) -> EDL:
    """Речь по слову раз в `step` секунд, блоки по три слова."""
    ws = [Word(idx=i, text=f"w{i}", start=i * step, end=i * step + step * 0.8)
          for i in range(n_words)]
    blocks = [
        CaptionBlock(words=[
            CaptionWord(word_idx=i, emphasis=Emphasis.ACCENT if i in loud else Emphasis.NONE)
            for i in range(start, min(start + 3, n_words))
        ])
        for start in range(0, n_words, 3)
    ]
    kw.setdefault("cuts", [])
    return EDL(source_duration=ws[-1].end + 0.2, words=ws, captions=blocks, **kw)


def picture(word_idx: int, duration: float = 1.5) -> Broll:
    return Broll(word_idx=word_idx, duration=duration, query="car", anim=BrollAnim.POP_IN,
                 anchor="card")


def clicks(edl: EDL, **kw) -> list[int]:
    """Номера слов, на которых щёлкает клавиша."""
    got = plan_sfx(edl, preset=PRESET, key_clicks=True, **kw)
    return [s.at_word_idx for s in got if s.name in SFX_KEYS]


def read(path) -> np.ndarray:
    with wave.open(str(path), "rb") as f:
        assert f.getframerate() == SAMPLE_RATE and f.getnchannels() == 2
        pcm = np.frombuffer(f.readframes(f.getnframes()), dtype="<i2")
    return pcm.reshape(-1, 2).astype(np.float64) / 32768.0


# ------------------------------------------------------------------ расстановка


def test_the_hook_block_clicks_on_every_word_and_the_rest_once():
    assert clicks(talk()) == [0, 1, 2, 3, 6, 9, 12]


def test_a_plain_block_clicks_on_its_big_word():
    """Один щелчок — на главном слове блока; нет главного — на первом."""
    assert clicks(talk(loud={4, 8})) == [0, 1, 2, 4, 8, 9, 12]


def test_blocks_over_a_picture_click_on_every_word():
    """Картинка стоит с 6-го слова полторы секунды: блок 6-8 идёт поверх неё."""
    assert clicks(talk(broll=[picture(6)])) == [0, 1, 2, 3, 6, 7, 8, 9, 12]


def test_a_block_that_only_touches_a_picture_clicks_once():
    """Картинка накрыла одно слово блока из трёх — блок не стрекочет целиком."""
    assert clicks(talk(broll=[picture(8, duration=0.8)])) == [0, 1, 2, 3, 6, 9, 12]


def test_blocks_over_a_scene_click_on_every_word():
    edl = talk(n_words=30, visuals=Visuals(scenes=[Scene(layout="phone", word_from=9, word_to=14)]))
    got = clicks(edl)
    assert {9, 10, 11, 12, 13, 14} <= set(got)
    assert 16 not in got and 17 not in got  # после сцены снова по одному


def test_fast_speech_does_not_rattle():
    """Слова чаще зазора: лишние щелчки пропускаются, а не сливаются в стрекот."""
    edl = talk(n_words=9, step=0.05)
    got = plan_sfx(edl, preset=PRESET, key_clicks=True)
    shown = {idx: at for block in word_reveals(edl, preset=PRESET) for idx, at in block}
    times = [shown[s.at_word_idx] for s in got if s.name in SFX_KEYS]
    assert len(times) >= 2
    assert all(b - a >= KEY_MIN_GAP_S - 1e-6 for a, b in zip(times, times[1:]))
    assert len(times) < 3 + 2  # в хуке три слова, и не каждое получило щелчок


def test_a_word_cut_out_of_the_reel_does_not_click():
    edl = talk(cuts=[Cut(src_in=0.0, src_out=0.45, reason="keep"),
                     Cut(src_in=0.95, src_out=7.6, reason="keep")])
    assert 1 not in clicks(edl)  # слово 1 (0.5-0.9 с) вырезано
    assert clicks(edl)[:2] == [0, 2]


def test_clicks_are_deterministic_and_never_repeat_the_same_sample_in_a_row():
    edl = talk(n_words=30, broll=[picture(6), picture(15)])
    first = plan_sfx(edl, preset=PRESET, key_clicks=True)
    again = plan_sfx(edl, preset=PRESET, key_clicks=True)
    assert first == again
    names = [s.name for s in first if s.name in SFX_KEYS]
    assert all(a != b for a, b in zip(names, names[1:]))
    assert len(set(names)) == len(SFX_KEYS)  # в ходу все варианты


def test_clicks_sit_far_below_the_other_accents():
    got = [s for s in plan_sfx(talk(), preset=PRESET, key_clicks=True) if s.name in SFX_KEYS]
    assert got
    for s in got:
        assert GAIN - KEY_TRIM_DB - 1.0 <= s.gain_db <= GAIN - KEY_TRIM_DB + 1.0
    # эффект нормирован на −3 dBFS: пик щелчка в миксе — от −26 до −22 dBFS
    assert all(-26.0 <= -3.0 + s.gain_db <= -22.0 for s in got)


def test_clicks_do_not_push_out_the_other_accents():
    """Рез с укрупнением звучит как раньше: щелчки живут своим зазором."""
    edl = talk(cuts=[Cut(src_in=0.0, src_out=2.9, reason="keep"),
                     Cut(src_in=3.0, src_out=7.6, reason="keep", framing="tight")])
    without = plan_sfx(edl, preset=PRESET, key_clicks=False)
    with_keys = plan_sfx(edl, preset=PRESET, key_clicks=True)
    assert [s for s in with_keys if s.name not in SFX_KEYS] == without
    assert [s.name for s in without] == [SFX_SWISH]


# ------------------------------------------------------------------ выключатели


def test_key_clicks_are_on_by_default():
    assert any(s.name in SFX_KEYS for s in plan_sfx(talk(), preset=PRESET))


def test_the_environment_switch_turns_only_the_clicks_off(monkeypatch):
    edl = talk(cuts=[Cut(src_in=0.0, src_out=2.9, reason="keep"),
                     Cut(src_in=3.0, src_out=7.6, reason="keep", framing="tight")])
    monkeypatch.setenv("KEY_CLICKS", "0")
    assert [s.name for s in plan_sfx(edl, preset=PRESET)] == [SFX_SWISH]


def test_the_constant_turns_the_clicks_off(monkeypatch):
    monkeypatch.setattr(audio_post, "KEY_CLICKS", False)
    assert plan_sfx(talk(), preset=PRESET) == []


# ------------------------------------------------------------------ время


def test_the_sound_file_is_looked_up_once_per_name_not_per_click(tmp_path, monkeypatch):
    """Щелчков десятки, файлов четыре: проверка файла (`ffprobe`) — раз на имя."""
    asked: list[str] = []
    real = audio_post.sfx_path

    def counted(name, **kw):
        asked.append(name)
        return real(name, **kw)

    monkeypatch.setattr(audio_post, "sfx_path", counted)
    edl = talk(n_words=30, broll=[picture(6), picture(15)])
    sfx = plan_sfx(edl, preset=PRESET, key_clicks=True)
    marks = sfx_marks(edl, sfx, cfg=cfg_with(tmp_path), preset=PRESET)
    assert len(marks) == len(sfx) > len(SFX_KEYS)
    assert sorted(asked) == sorted(set(asked)) and set(asked) <= set(SFX_KEYS)


def test_a_click_lands_on_the_word_coming_into_view_not_on_its_sound(tmp_path):
    """Слово встаёт раньше своего звука (опережение темы, лесенка хвоста), и
    щелчок идёт за словом в кадре: удар — ровно на появлении."""
    edl = talk()
    sfx = plan_sfx(edl, preset=PRESET, key_clicks=True)
    marks = sfx_marks(edl, sfx, cfg=cfg_with(tmp_path), preset=PRESET)
    shown = {idx: at for block in word_reveals(edl, preset=PRESET) for idx, at in block}
    assert len(marks) == len(sfx) and all(m.baked for m in marks)
    hits = sorted(m.at - m.head_trim + SFX_PROFILES[m.path.stem].peak_at for m in marks)
    assert hits == pytest.approx(sorted(shown[s.at_word_idx] for s in sfx), abs=1e-6)
    # и это НЕ время звука: хвостовые слова хука встают раньше, чем звучат
    heard = {w.idx: w.start for w in edl.words}
    assert any(abs(shown[i] - heard[i]) > 0.02 for i in (1, 2))


def test_clicks_follow_the_cuts_to_the_reel_timeline(tmp_path):
    """Первая секунда вырезана: щелчок слова 3 (1.5 с исходника) — на 0.5 с ролика."""
    edl = talk(cuts=[Cut(src_in=1.0, src_out=7.6, reason="keep")])
    sfx = [s for s in plan_sfx(edl, preset=PRESET, key_clicks=True) if s.at_word_idx == 3]
    assert len(sfx) == 1
    [mark] = sfx_marks(edl, sfx, cfg=cfg_with(tmp_path), preset=PRESET)
    hit = mark.at + SFX_PROFILES[mark.path.stem].peak_at
    assert hit == pytest.approx(0.5, abs=0.16)  # 0.5 с минус опережение показа
    assert hit < 1.0, "щелчок остался на времени исходника"


# ------------------------------------------------------------------ звук


@pytest.mark.parametrize("name", SFX_KEYS)
def test_the_click_is_short_and_shaped_like_a_key(tmp_path, name):
    """20-40 мс, удар в начале, низ корпуса + верх клика, без середины и шипа."""
    x = read(synth_sfx(tmp_path / f"{name}.wav", kind=name))
    mono = x.mean(axis=1)
    assert 0.020 <= len(mono) / SAMPLE_RATE <= 0.040
    assert 20 * np.log10(np.abs(x).max()) == pytest.approx(-3.0, abs=0.3)
    assert np.argmax(np.abs(mono)) / SAMPLE_RATE < 0.004  # удар сразу, а не нарастание
    late = np.abs(mono[int(0.015 * SAMPLE_RATE):]).max()
    assert late < np.abs(mono).max() * 0.2  # быстрый спад: через 15 мс тише на 14+ дБ
    spectrum = np.abs(np.fft.rfft(mono, 8192)) ** 2
    freqs = np.fft.rfftfreq(8192, 1 / SAMPLE_RATE)

    def share(low: float, high: float) -> float:
        return float(spectrum[(freqs >= low) & (freqs < high)].sum() / spectrum.sum())

    assert 0.15 <= share(0, 500) <= 0.35  # «ток» корпуса
    assert 0.20 <= share(3000, 6000) <= 0.45
    assert 0.30 <= share(6000, 10000) <= 0.52
    assert share(500, 3000) < 0.06  # форманты речи свободны
    assert share(10000, 24000) < 0.02  # шипа нет


def test_the_variants_differ_but_are_equally_loud(tmp_path):
    made = [read(synth_sfx(tmp_path / f"{n}.wav", kind=n)) for n in SFX_KEYS]
    assert len({len(x) for x in made}) == len(made)  # разная длина — разные сэмплы
    energy = [10 * np.log10((x ** 2).sum()) for x in made]
    assert max(energy) - min(energy) < 1.0


def test_the_same_recipe_gives_the_same_file(tmp_path):
    a = read(synth_sfx(tmp_path / "a.wav", kind=SFX_KEYS[0]))
    b = read(synth_sfx(tmp_path / "b.wav", kind=SFX_KEYS[0]))
    assert np.array_equal(a, b)


# ------------------------------------------------------------------ сведение


@pytest.fixture(scope="module")
def quiet_video(tmp_path_factory):
    """Восемь секунд почти тишины: на таком фоне щелчки видны по сэмплам."""
    path = tmp_path_factory.mktemp("keys") / "quiet.mp4"
    ffmpeg(
        ["-f", "lavfi", "-i", "color=c=black:s=64x64:r=10:d=8",
         "-f", "lavfi", "-i", "sine=frequency=220:duration=8:sample_rate=48000,volume=0.0005",
         "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "128k", str(path)],
        timeout=120,
    )
    return path


def test_all_clicks_go_into_the_mix_as_one_input(tmp_path, quiet_video, monkeypatch):
    """Десятки щелчков — один вход ffmpeg, а не вход с `adelay` на каждый."""
    calls: list[list[str]] = []
    real = audio_post.ffmpeg

    def spy(args, **kw):
        calls.append(list(args))
        return real(args, **kw)

    monkeypatch.setattr(audio_post, "ffmpeg", spy)
    edl = talk(broll=[picture(6), picture(12)])
    out = tmp_path / "audio.wav"
    track = build_audio(edl, quiet_video, out, preset=PRESET, cfg=cfg_with(tmp_path))
    keys = [s for s in edl.sfx if s.name in SFX_KEYS]
    assert len(keys) >= 9 and track.sfx == len(edl.sfx)
    mix = next(c for c in calls if str(out) in c)
    assert mix.count("-i") == 2  # видео и дорожка щелчков
    graph = mix[mix.index("-filter_complex") + 1]
    assert "adelay" not in graph and "[keys]" in graph
    assert not list(tmp_path.glob("*.keys.wav")), "дорожка щелчков осталась в папке задания"


def test_clicks_are_heard_where_the_words_come_into_view(tmp_path, quiet_video):
    edl = talk()
    out = tmp_path / "audio.wav"
    build_audio(edl, quiet_video, out, preset=PRESET, cfg=cfg_with(tmp_path))
    mono = np.abs(read(out).mean(axis=1))
    shown = {idx: at for block in word_reveals(edl, preset=PRESET) for idx, at in block}
    keys = [s for s in edl.sfx if s.name in SFX_KEYS]
    assert keys
    peaks = []
    for s in keys:
        at = round(shown[s.at_word_idx] * SAMPLE_RATE)
        peaks.append(mono[max(0, at - 240): at + 480].max())  # −5…+10 мс от появления слова
    # пик щелчка в миксе — от −27 до −23 dBFS: слышно, но далеко под голосом
    assert all(-27.0 <= 20 * np.log10(p) <= -23.0 for p in peaks), peaks
    # между щелчками тихо: щелчок не размазан и не сдвинут
    first, second = (round(shown[s.at_word_idx] * SAMPLE_RATE) for s in keys[:2])
    quiet = mono[first + round(0.06 * SAMPLE_RATE): second - round(0.02 * SAMPLE_RATE)]
    assert len(quiet) > 0 and quiet.max() < min(peaks) / 20


def test_the_job_switch_takes_the_clicks_away_with_the_rest(tmp_path, quiet_video):
    edl = talk()
    track = build_audio(
        edl, quiet_video, tmp_path / "audio.wav", preset=PRESET, sfx=False, cfg=cfg_with(tmp_path)
    )
    assert edl.sfx == [] and track.sfx == 0


def test_the_switch_also_silences_clicks_saved_in_an_old_sheet(tmp_path, quiet_video, monkeypatch):
    """Лист перерендеривается с готовой расстановкой: выключатель действует и тут."""
    edl = talk()
    edl.sfx = plan_sfx(edl, preset=PRESET, key_clicks=True)
    assert edl.sfx
    monkeypatch.setenv("KEY_CLICKS", "0")
    track = build_audio(edl, quiet_video, tmp_path / "audio.wav", preset=PRESET,
                        cfg=cfg_with(tmp_path))
    assert not any(s.name in SFX_KEYS for s in edl.sfx) and track.sfx == 0


def test_a_broken_click_track_costs_only_the_clicks(tmp_path, quiet_video, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("диск полон")

    monkeypatch.setattr(audio_post, "_bake_marks", boom)
    edl = talk()
    out = tmp_path / "audio.wav"
    track = build_audio(edl, quiet_video, out, preset=PRESET, cfg=cfg_with(tmp_path))
    assert track is not None and out.exists()
    assert not any(s.name in SFX_KEYS for s in edl.sfx) and track.sfx == 0
