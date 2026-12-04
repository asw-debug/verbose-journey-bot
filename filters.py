"""проверка лота по личным фильтрам пользователя."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import config

ANY_WORDS = {"", "любой", "любая", "любое", "any", "*", "все", "-"}

ROLE_SUPERADMIN = "superadmin"
ROLE_ADMIN = "admin"
ROLE_USER = "user"


def _is_any(value: str | None) -> bool:
    return (value or "").strip().lower() in ANY_WORDS


def _norm(value: str) -> str:
    """одно и то же имя: без лишних пробелов и без разницы в регистре."""
    return " ".join(value.split()).casefold().replace("ё", "е")


def _exact(needle: str, *fields: str) -> bool:
    """целиком равно одному из полей. «black» не подходит к «onyx black»."""
    want = _norm(needle)
    if not want:
        return False
    for field in fields:
        if field and _norm(str(field)) == want:
            return True
    return False


def _parts(text: str) -> list[str]:
    """несколько имён через запятую, каждое проверяется целиком."""
    return [part.strip() for part in text.replace(";", ",").split(",") if part.strip()]


@dataclass
class UserRecord:
    """один человек в базе: роль, алерты и его фильтры."""

    user_id: int
    role: str = ROLE_USER
    is_active: bool = True
    filter_model: str | None = None
    filter_backdrop: str | None = None
    max_price: float = 0.0
    currency: str = "ton"

    @property
    def gift_name(self) -> str:
        return self.filter_model or ""

    @gift_name.setter
    def gift_name(self, value: str) -> None:
        text = (value or "").strip()
        self.filter_model = None if _is_any(text) else text

    @property
    def backdrop(self) -> str:
        return self.filter_backdrop or ""

    @backdrop.setter
    def backdrop(self, value: str) -> None:
        text = (value or "").strip()
        self.filter_backdrop = None if _is_any(text) else text

    def is_staff(self) -> bool:
        return self.role in {ROLE_SUPERADMIN, ROLE_ADMIN}

    def gift_label(self) -> str:
        return "любой" if _is_any(self.filter_model or "") else str(self.filter_model)

    def backdrop_label(self) -> str:
        return "любой" if _is_any(self.filter_backdrop or "") else str(self.filter_backdrop)

    def price_label(self) -> str:
        if self.max_price <= 0:
            return "без лимита"
        # currency "ton" в базе — это цена маркета. у Portals она в GRAM
        unit = "⭐" if self.currency == "stars" else config.PRICE_UNIT
        return f"{self.max_price:g} {unit}"

    def matches(self, lot: Any) -> bool:
        """лот подходит этому человеку? смотрим модель, фон и цену."""
        if not _is_any(self.filter_model or ""):
            # имя подарка и имя модели сравниваются отдельно, не куском текста
            names = _parts(self.filter_model or "")
            rarity = (
                f"{lot.model_rarity:.1f}" if getattr(lot, "model_rarity", None) is not None else ""
            )
            if not any(
                _exact(name, lot.model, lot.title, lot.collection, rarity) for name in names
            ):
                return False

        if not _is_any(self.filter_backdrop or ""):
            names = _parts(self.filter_backdrop or "")
            rarity = (
                f"{lot.backdrop_rarity:.1f}" if lot.backdrop_rarity is not None else ""
            )
            rarity_whole = (
                f"{lot.backdrop_rarity:.0f}" if lot.backdrop_rarity is not None else ""
            )
            if not any(_exact(name, lot.backdrop, rarity, rarity_whole) for name in names):
                return False

        if self.max_price > 0:
            if self.currency == "stars":
                if lot.price_stars is None or lot.price_stars > self.max_price:
                    return False
            else:
                if lot.price_ton is None or lot.price_ton > self.max_price:
                    return False
        return True


# старое имя, чтобы не ломать импорты в хендлерах.
UserFilter = UserRecord
