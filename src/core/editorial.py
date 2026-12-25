"""Restricted original editorial overlay data (no generated HTML or animation code)."""
from __future__ import annotations

import re
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Template = Literal["hero", "cards", "chart", "compare", "cta"]
Accent = Literal["rose", "plum", "blue", "amber", "mono"]
Placement = Literal["top", "left", "right", "bottom"]
MIN_SCENE_SECONDS = 1.8
MAX_SCENE_SECONDS = 5.5
MAX_SCENES = 3
MAX_HEADLINE = 64
MAX_SUBTITLE = 88
MAX_ITEM = 42

# Only readable text, never markup, links, handles, code, or control characters.
_UNSAFE = re.compile(r"(?:https?\s*[:/]|www\.|\b[\w-]+\.(?:com|ru|net|org|io|pro|рф|me|app|ai|co)\b|"
                     r"\b[a-z][a-z0-9+.-]*://|[@<>{}\[\]`\\])", re.IGNORECASE)
_NUMBER = re.compile(r"(?<!\w)[+-]?\d+(?:[.,]\d+)?(?:\s*[%‰])?(?!\w)")


def plain_text(value: str, *, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError("editorial text must be a string")
    normalized = unicodedata.normalize("NFC", value)
    if any(unicodedata.category(ch).startswith("C") for ch in normalized):
        raise ValueError("editorial text contains controls")
    value = " ".join(normalized.split())
    if not value or len(value) > limit or _UNSAFE.search(value):
        raise ValueError("invalid editorial plain text")
    return value


def numeric_item(value: str) -> bool:
    return bool(_NUMBER.search(value))


class EditorialScene(BaseModel):
    """Finite original graphic templates only, on the rendered timeline."""
    model_config = ConfigDict(extra="forbid")

    start: float = Field(ge=0, allow_inf_nan=False)
    end: float = Field(gt=0, allow_inf_nan=False)
    template: Template
    headline: str
    subtitle: str | None = None
    items: list[str] = Field(default_factory=list, max_length=3)
    accent: Accent = "rose"
    placement: Placement = "top"
    behind: Literal[False] = False

    @field_validator("headline")
    @classmethod
    def _headline(cls, v: str) -> str:
        return plain_text(v, limit=MAX_HEADLINE)

    @field_validator("subtitle")
    @classmethod
    def _subtitle(cls, v: str | None) -> str | None:
        return plain_text(v, limit=MAX_SUBTITLE) if v is not None else None

    @field_validator("items")
    @classmethod
    def _items(cls, values: list[str]) -> list[str]:
        out = [plain_text(v, limit=MAX_ITEM) for v in values]
        if len({v.casefold() for v in out}) != len(out):
            raise ValueError("duplicate editorial items")
        return out

    @model_validator(mode="after")
    def _bounds(self) -> "EditorialScene":
        if self.end <= self.start:
            raise ValueError("editorial end must follow start")
        if self.template == "chart" and (len(self.items) < 2 or not all(numeric_item(v) for v in self.items)):
            raise ValueError("chart requires explicit numeric evidence")
        if self.template == "compare" and len(self.items) < 2:
            raise ValueError("compare requires two items")
        return self


class EditorialRepair(BaseModel):
    """At most one safe change, without regenerating new text."""
    model_config = ConfigDict(extra="forbid")

    scene_index: int = Field(ge=0, lt=MAX_SCENES, strict=True)
    problem: Literal["readability", "overflow", "face_overlap"]
    action: Literal["drop", "placement"]
    placement: Placement | None = None

    @model_validator(mode="after")
    def _placement_consistency(self) -> "EditorialRepair":
        if (self.action == "placement") != (self.placement is not None):
            raise ValueError("placement action needs a placement")
        return self
