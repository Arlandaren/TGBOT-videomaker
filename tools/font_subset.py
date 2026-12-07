#!/usr/bin/env python3
"""Урезанные начертания для ЛЕНТЫ ВЫБОРА в Mini App.

Зачем. Приложение показывает восемнадцать образцов сразу — чип «Аа» и плитку
темы, набранную её же шрифтом. Полные файлы весят 3.1 МБ (1.4 МБ в gzip), и по
туннелю они едут секунды: замер 3 ноября 2026 на живом адресе — 17 файлов,
1406 КБ, 25.1 с последовательно. Всё это время лента рисуется ОДНИМ запасным
шрифтом, то есть выглядит так, будто шрифты не отличаются друг от друга.

А нужно ленте немного: две буквы в чипе и латинское название темы на плитке.
Подмножество из этих символов весит единицы килобайт.

    python tools/font_subset.py            # все шрифты из assets/fonts
    python tools/font_subset.py assets/fonts/Forum-Regular.ttf

Результат — `assets/fonts/ui/<то же имя>.ttf`, и он КОММИТИТСЯ: это такой же
выведенный артефакт, как метрики, и собирать его на сервере нечем.

⚠ Подмножество — только для интерфейса. Субтитр в превью и в кадре рисуется
полным файлом: там произвольная русская речь, и урезанный шрифт молча подменил
бы недостающие буквы запасным, а заодно разъехался бы с метриками, по которым
Python считает перенос строк.

⚠ Папка намеренно ОТДЕЛЬНАЯ, а не суффикс в `assets/fonts`: сверка раскладки с
Chromium (`tests/test_geometry.py`) перебирает `assets/fonts/*.ttf` и потребовала
бы метрик на каждый урезанный файл.
"""

from __future__ import annotations

import sys
from pathlib import Path

from fontTools import subset
from fontTools.ttLib import TTFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.core.ui_font import UI_CHARS  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
FONTS_DIR = REPO_ROOT / "assets" / "fonts"
OUT_DIR = FONTS_DIR / "ui"

# Список символов — один на нарезку, сервер и CSS (`src/core/ui_font.py`).
# Держать его здесь копией значило бы, что подмножество и объявленный
# `unicode-range` однажды разойдутся, и браузер запросит полный файл на
# символ, которого в урезанном нет.
CHARS = sorted(UI_CHARS)


def shrink(src: Path, out_dir: Path = OUT_DIR) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    font = TTFont(src)
    options = subset.Options()
    # Лигатуры и кернинг интерфейсу не нужны, а `layout_features` по умолчанию
    # тянет половину GSUB/GPOS и раздувает файл втрое.
    options.layout_features = []
    options.desubroutinize = True
    options.drop_tables += ["GSUB", "GPOS"]
    options.name_IDs = ["*"]  # имя семейства остаётся прежним: его ищет CSS
    options.notdef_outline = False
    subsetter = subset.Subsetter(options=options)
    subsetter.populate(text="".join(CHARS))
    subsetter.subset(font)
    out = out_dir / src.name
    font.save(out)
    font.close()
    return out


def main(argv: list[str]) -> int:
    targets = [Path(a) for a in argv] or sorted(FONTS_DIR.glob("*.ttf"))
    if not targets:
        print(f"нет шрифтов в {FONTS_DIR}")
        return 1
    saved = 0
    for src in targets:
        out = shrink(src)
        was, now = src.stat().st_size, out.stat().st_size
        saved += was - now
        print(f"{src.name:32} {was // 1024:>4} КБ → {now / 1024:>5.1f} КБ  ({now / was:.1%})")
    print(f"лента выбора стала легче на {saved / 1024 / 1024:.2f} МБ")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
