"""Урезанные начертания для ленты выбора: наличие, полнота, вес.

Лента показывает восемнадцать образцов сразу. Полными файлами это 1406 КБ в
gzip и 25.1 с по туннелю (замер на живом адресе 3 ноября 2026) — и всё это
время образцы рисуются одним системным шрифтом, то есть выглядят одинаково.
Поэтому для ленты рядом лежат урезанные файлы, а браузер выбирает между ними и
полными по `unicode-range`.

Проверять приходится не вид, а три вещи, каждая из которых ломается молча:
файла нет → браузер тянет полный; в файле нет буквы → браузер тянет полный ради
одной буквы; диапазон разошёлся со списком символов → то же самое.
"""

from __future__ import annotations

import re

import pytest
from fontTools.ttLib import TTFont

from src.core.config import REPO_ROOT
from src.core.options import FONTS
from src.core.preset import available, load_preset
from src.core.ui_font import UI_CHARS, unicode_range

UI_DIR = REPO_ROOT / "assets" / "fonts" / "ui"
FILES = sorted(
    {choice.file for _, choice in FONTS.values() if choice}
    | {load_preset(n).font.file for n in available()}
)


def test_the_set_of_files_is_not_empty():
    assert len(FILES) >= 17, "каталог шрифтов опустел — остальные проверки стали бы пустыми"


@pytest.mark.parametrize("name", FILES)
def test_every_font_has_a_slice_for_the_picker(name: str):
    """Нет урезанного — браузер молча возьмёт полный, и лента снова встанет."""
    assert (UI_DIR / name).is_file(), (
        f"нет {name} в {UI_DIR}; выгрузите: python tools/font_subset.py"
    )


@pytest.mark.parametrize("name", FILES)
def test_a_slice_holds_every_character_the_picker_shows(name: str):
    """В урезанном должны быть ВСЕ символы ленты.

    Нехватка одной буквы не видна глазом: браузер дотянет полный файл ради неё
    одной, и вся экономия пропадёт — при этом на экране всё будет правильно.
    """
    cmap = TTFont(UI_DIR / name).getBestCmap()
    missing = [c for c in UI_CHARS if ord(c) not in cmap]
    assert not missing, f"{name}: в урезанном нет {''.join(missing)!r}"


@pytest.mark.parametrize("name", FILES)
def test_a_slice_is_much_lighter_than_the_whole_font(name: str):
    """Урезанный обязан быть именно урезанным.

    Проверка на случай, когда в `assets/fonts/ui` попадает копия полного файла:
    всё работает, тесты выше зелёные, а лента едет те же мегабайты.
    """
    whole = (REPO_ROOT / "assets" / "fonts" / name).stat().st_size
    slice_ = (UI_DIR / name).stat().st_size
    assert slice_ < whole * 0.6, (
        f"{name}: {slice_ // 1024} КБ против {whole // 1024} КБ — это не подмножество"
    )


def test_the_declared_range_matches_the_characters_that_were_cut():
    """`unicode-range` в CSS и список символов нарезки — одно и то же.

    Разойдись они — браузер считает, что буквы в урезанном нет, и тянет полный
    файл. Или наоборот: считает, что есть, и рисует пустой прямоугольник.
    """
    declared: set[int] = set()
    for part in unicode_range().split(","):
        m = re.fullmatch(r"\s*U\+([0-9A-F]+)(?:-([0-9A-F]+))?\s*", part)
        assert m, f"кусок диапазона не разбирается: {part!r}"
        lo = int(m.group(1), 16)
        hi = int(m.group(2), 16) if m.group(2) else lo
        declared |= set(range(lo, hi + 1))
    assert declared == {ord(c) for c in UI_CHARS}


@pytest.mark.parametrize("name", FILES)
def test_a_slice_keeps_the_very_same_letters(name: str):
    """Буквы урезанного — те же, что у полного, вплоть до ширины.

    Нарезка выкидывает из шрифта таблицы (`GSUB`, `GPOS`) и лишние глифы. Если
    бы она заодно меняла метрики, лента показывала бы НЕ тот рисунок, которым
    соберётся ролик, — а именно ради честного образца она и существует.
    """
    whole = TTFont(REPO_ROOT / "assets" / "fonts" / name)
    sliced = TTFont(UI_DIR / name)
    assert sliced["head"].unitsPerEm == whole["head"].unitsPerEm, name

    cmap_whole, cmap_slice = whole.getBestCmap(), sliced.getBestCmap()
    hmtx_whole, hmtx_slice = whole["hmtx"], sliced["hmtx"]
    for char in UI_CHARS:
        code = ord(char)
        if code not in cmap_whole:
            continue  # чего нет в полном, того и в урезанном взяться неоткуда
        was = hmtx_whole[cmap_whole[code]][0]
        now = hmtx_slice[cmap_slice[code]][0]
        assert was == now, f"{name}: ширина {char!r} уехала с {was} на {now}"
