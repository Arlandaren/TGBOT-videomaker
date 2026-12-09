"""Новогодний режим Mini App: снег, гирлянда и праздничные цвета по переключателю.

Режим — украшение поверх обычной темы (тёмной или светлой), а не третья тема:
он включается кнопкой-снежинкой в шапке или строкой в профиле, помнится на
устройстве и предлагается только в сезон (декабрь и январь по часам телефона).
По умолчанию выключен. Снег и гирлянда — на всех экранах, монтаж, редактор
сцен и обложка тоже (просьба владельца 09.12.2026: «на всех страницах»).
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "src" / "webapp" / "static"
APP = (STATIC / "app.js").read_text(encoding="utf-8")
CSS = (STATIC / "app.css").read_text(encoding="utf-8")
HTML = (STATIC / "index.html").read_text(encoding="utf-8")


def body_of(name: str) -> str:
    start = APP.index(f"function {name}(")
    end = APP.find("\nfunction ", start + 1)
    return APP[start:] if end < 0 else APP[start:end]


def run_js(functions: list[str], expr: str):
    """Исполняет чистые функции app.js в node и возвращает значение выражения."""
    code = "\n".join(body_of(f) for f in functions)
    out = subprocess.run(
        ["node", "-e", f"{code}\nconsole.log(JSON.stringify({expr}));"],
        capture_output=True, text=True, check=True,
    )
    return json.loads(out.stdout)


# ------------------------------------------------------------------ когда режим есть


@pytest.mark.parametrize(
    "date,expected",
    [("2026-12-01", True), ("2026-12-31", True), ("2027-01-15", True), ("2027-01-31", True),
     ("2027-02-01", False), ("2026-11-30", False), ("2026-07-10", False)],
)
def test_the_mode_is_offered_only_in_december_and_january(date, expected):
    y, m, d = (int(x) for x in date.split("-"))
    assert run_js(["inSeason"], f"inSeason(new Date({y}, {m - 1}, {d}))") is expected


@pytest.mark.parametrize(
    "saved,date,expected",
    [(None, "2026-12-20", False),      # по умолчанию выключен
     ("on", "2026-12-20", True),
     ("off", "2026-12-20", False),
     ("on", "2027-03-01", False)],     # включённый в январе сам гаснет весной
)
def test_the_mode_is_on_only_when_chosen_and_in_season(saved, date, expected):
    y, m, d = (int(x) for x in date.split("-"))
    arg = json.dumps(saved)
    got = run_js(["inSeason", "seasonWanted"], f"seasonWanted({arg}, new Date({y}, {m - 1}, {d}))")
    assert got is expected


def test_the_choice_is_remembered_on_the_device():
    assert 'const SEASON_KEY = "reel-season"' in APP
    assert "localStorage.setItem(SEASON_KEY" in body_of("setSeason")
    assert "localStorage.getItem(SEASON_KEY)" in body_of("initSeason")
    # Включается до проверки Telegram: шапка и фон крашены с первого кадра.
    main = body_of("main")
    assert main.index("initSeason()") < main.index("tg.initData")


# ------------------------------------------------------------------ переключатели


def test_the_toggle_sits_in_the_top_bar_next_to_the_theme_button():
    toggle = re.search(r"<button[^>]*data-season-toggle[^>]*>", HTML)
    assert toggle, "в шапке есть кнопка-снежинка"
    tag = toggle.group(0)
    assert "data-root-only" in tag, "как и тема — только на вкладках"
    assert 'data-i18n-aria="season"' in tag
    assert "hidden" in tag, "вне сезона кнопки нет; показывает её JS"
    topbar = HTML[HTML.index('<header class="topbar">'):HTML.index("</header>")]
    assert topbar.index("data-season-toggle") < topbar.index("data-theme-toggle")


def test_the_profile_has_a_switch_for_the_mode():
    assert 'id="season-row"' in HTML and 'id="season-switch"' in HTML
    assert 'data-i18n="profile.season"' in HTML and 'data-i18n="profile.season_sub"' in HTML


def test_root_only_buttons_do_not_show_the_toggle_out_of_season():
    """renderHeader открывает [data-root-only] на вкладках — снежинку только в сезон."""
    header = body_of("renderHeader")
    assert "data-season-toggle" in header or "seasonAvailable" in header


def test_both_switches_say_whether_the_mode_is_on():
    apply = body_of("applySeason")
    assert "aria-pressed" in apply and "#season-switch" in apply
    assert "dataset.season" in apply


def test_telegram_bars_follow_the_holiday_colours():
    """Шапка Telegram крашится в --bg; у праздничного режима свой фон."""
    assert "paintTelegram()" in body_of("applyTheme")
    assert "paintTelegram()" in body_of("applySeason")
    assert "tg.setHeaderColor" in body_of("paintTelegram")


# ------------------------------------------------------------------ снег и гирлянда


def test_snowflakes_stay_inside_the_screen_and_vary():
    flakes = run_js(["snowflakes"], "snowflakes(30, Math.random)")
    assert len(flakes) == 30
    for f in flakes:
        assert 0 <= f["left"] <= 100
        assert 3 <= f["size"] <= 12
        assert 7 <= f["dur"] <= 18
        assert -f["dur"] <= f["delay"] <= 0, "отрицательная задержка: снег уже идёт с первого кадра"
        assert 0.3 <= f["alpha"] <= 1
    assert len({f["left"] for f in flakes}) > 20


def test_the_garland_fits_its_width():
    counts = run_js(["garlandBulbs"], "[160, 360, 430, 900].map(garlandBulbs)")
    assert counts == sorted(counts) and counts[0] >= 4
    assert counts[1] == round(360 / 44)


def test_the_snow_does_not_catch_taps_and_sits_under_the_bars():
    rule = re.search(r"\.snow\s*\{[^}]*\}", CSS).group(0)
    assert "pointer-events: none" in rule
    assert "position: fixed" in rule
    assert re.search(r"z-index:\s*[1-5];", rule), "ниже шапки (6) и нижней панели (10)"
    assert 'aria-hidden="true"' in re.search(r'<div class="snow"[^>]*>', HTML).group(0)


def test_snow_falls_on_every_screen():
    """Снег и гирлянда не прячутся ни на одном экране: ни на монтаже, ни в
    редакторе сцен, ни на обложке."""
    for rule in re.findall(r"[^{}]*\{[^}]*\}", CSS):
        selector, body = rule.split("{", 1)
        if re.search(r"\.(snow|garland)\b", selector) and "data-screen" in selector:
            assert "display: none" not in body, selector.strip()
    # Показ зависит только от режима.
    assert re.search(r':root\[data-season="ny"\] \.snow\s*\{\s*display: block', CSS)

def test_still_snow_for_people_who_turn_motion_off():
    blocks = re.findall(r"@media \(prefers-reduced-motion: reduce\)\s*\{(.*?)\n\}", CSS, re.S)
    assert any(".snow" in b and "animation: none" in b for b in blocks)


def test_the_decoration_exists_only_in_the_mode():
    assert ':root:not([data-season="ny"]) .ny-only' in CSS
    assert ':root[data-season="ny"] .ny-hide' in CSS
    # Светлая тема тоже празднична: свои токены поверх светлых.
    assert ':root[data-season="ny"][data-theme="light"]' in CSS


def test_the_top_bar_still_fits_with_the_extra_button():
    """Четыре кнопки и баланс не влезали в шапку на 390 px: баланс уезжал за край.

    В сезон шапка на телефоне компактнее, а где не влезает и так — снежинка
    уходит из шапки (переключатель остаётся в профиле)."""
    assert 'classList.toggle("has-season"' in body_of("initSeason")
    compact = re.search(r"@media \(max-width: 4\d\d\.98px\)\s*\{\s*html\.has-season[^@]*", CSS)
    assert compact and ".icon-btn--top" in compact.group(0) and ".logo" in compact.group(0)
    fit = body_of("fitSeasonToggle")
    assert "scrollWidth" in fit and "clientWidth" in fit
    assert "fitSeasonToggle()" in body_of("renderHeader")
