"""простые проверки: кто админ, кто обычный пользователь."""

from __future__ import annotations

import config
from filters import ROLE_ADMIN, UserRecord
from storage import Storage


async def load_user(storage: Storage, user_id: int | None) -> UserRecord | None:
    if not user_id:
        return None
    return await storage.ensure_user(user_id)


def is_superadmin(user: UserRecord | None) -> bool:
    if not user:
        return False
    return user.user_id == config.SUPERADMIN_ID


def is_staff(user: UserRecord | None) -> bool:
    if not user:
        return False
    return is_superadmin(user) or user.role == ROLE_ADMIN
