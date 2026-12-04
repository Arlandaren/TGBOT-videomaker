"""Стеклянная карточка: вставка-вырезка на прозрачном фоне в прозрачной рамке.

Образец владельца (ролик Brandly, 04.12.2026): карточка — не фото с фоном, а
стекло с тонкой рамкой, внутри вырезанный предмет, сквозь рамку виден размытый
кадр. Картинку просит `broll.fetch_glass`, «стекло» плану говорит `has_alpha`.
"""

from __future__ import annotations

import io

from PIL import Image

from src.core.config import Settings
from src.core.edl import Broll, BrollAnim
from src.core.render_plan import PlanBroll, RenderPlan, has_alpha
from src.pipeline import broll


def png(size=(200, 300), box=(50, 50, 150, 250), alpha=True) -> bytes:
    im = Image.new("RGBA" if alpha else "RGB", size, (0, 0, 0, 0) if alpha else (20, 20, 20))
    im.paste((200, 30, 30, 255) if alpha else (200, 30, 30), box)
    out = io.BytesIO()
    im.save(out, format="PNG")
    return out.getvalue()


def cfg(**kw) -> Settings:
    base = dict(_env_file=None, bot_token="x", image_provider="openai", openai_api_key="k")
    base.update(kw)
    return Settings(**base)


def card(anchor: str = "card") -> Broll:
    return Broll(word_idx=0, duration=2.0, query="rose", anim=BrollAnim.POP_IN, anchor=anchor)


def test_a_cutout_is_trimmed_to_the_subject_with_a_small_margin():
    cut = Image.open(io.BytesIO(broll.trim_cutout(png())))
    assert cut.mode == "RGBA"
    assert 100 <= cut.width <= 120 and 200 <= cut.height <= 220
    assert cut.getpixel((1, 1))[3] == 0 and cut.getpixel((cut.width // 2, cut.height // 2))[3] == 255


def test_an_opaque_or_empty_or_sliver_picture_is_not_a_cutout():
    assert broll.trim_cutout(png(alpha=False)) is None  # модель фон не убрала
    assert broll.trim_cutout(png(box=(0, 0, 0, 0))) is None  # пусто
    assert broll.trim_cutout(png(box=(95, 10, 105, 290))) is None  # полоска
    assert broll.trim_cutout(b"not a picture") is None


def test_only_a_card_with_openai_gets_a_cutout():
    assert broll.glass_wanted(card(), cfg())
    assert not broll.glass_wanted(card("fullscreen"), cfg())
    assert not broll.glass_wanted(card(), cfg(broll_glass_cards=False))
    assert not broll.glass_wanted(card(), cfg(image_provider="gemini", gemini_api_key="g"))
    assert not broll.glass_wanted(card(), cfg(openai_api_key=""))


def test_the_plan_knows_glass_by_the_file(tmp_path):
    clear, solid, photo = tmp_path / "a.png", tmp_path / "b.png", tmp_path / "c.jpg"
    clear.write_bytes(png())
    solid.write_bytes(png(alpha=False))
    Image.new("RGB", (20, 30)).save(photo)
    assert has_alpha(str(clear))
    assert not has_alpha(str(solid)) and not has_alpha(str(photo))
    assert not has_alpha(None) and not has_alpha(str(tmp_path / "нет.png"))


def test_glass_survives_the_plan_round_trip():
    item = PlanBroll(start=1.0, end=3.0, anim="pop_in", anchor="card", asset="a.png",
                     query="rose", glass=True)
    plan = RenderPlan(version=1, fps=30, width=1080, height=1920, duration=5.0, video="v.mp4",
                      audio=None, preset={}, blocks=[], broll=[item], meta={})
    again = RenderPlan.from_dict(plan.to_dict())
    assert again.broll[0].glass is True
    old = plan.to_dict()
    del old["broll"][0]["glass"]  # план, собранный до появления поля
    assert RenderPlan.from_dict(old).broll[0].glass is False
