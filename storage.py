"""sqlite: лоты которые уже видели и таблица users с ролями и фильтрами."""

from __future__ import annotations

import time
from pathlib import Path

import aiosqlite

import config
from filters import ROLE_ADMIN, ROLE_SUPERADMIN, ROLE_USER, UserRecord


class Storage:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.seen: set[str] = set()
        self._db: aiosqlite.Connection | None = None

    async def open(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.db_path)
        await self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_lots (
                lot_id TEXT PRIMARY KEY,
                seen_at REAL NOT NULL
            )
            """
        )
        await self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        # главная таблица людей. один ряд = один telegram-аккаунт.
        await self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                role TEXT NOT NULL DEFAULT 'user',
                is_active INTEGER NOT NULL DEFAULT 1,
                filter_model TEXT,
                filter_backdrop TEXT,
                max_price REAL NOT NULL DEFAULT 0,
                currency TEXT NOT NULL DEFAULT 'ton'
            )
            """
        )
        await self._ensure_user_columns()
        await self._migrate_old_filters()
        await self._db.execute(
            "UPDATE users SET role = ? WHERE role = ? AND user_id != ?",
            (ROLE_USER, ROLE_SUPERADMIN, config.SUPERADMIN_ID),
        )
        await self._db.commit()

        async with self._db.execute("SELECT lot_id FROM seen_lots") as cur:
            rows = await cur.fetchall()
        self.seen = {row[0] for row in rows}

        # владелец из .env всегда супер-админ, даже если ещё не жал /start.
        if config.SUPERADMIN_ID:
            await self.ensure_user(config.SUPERADMIN_ID, default_role=ROLE_SUPERADMIN)
        # остальные id из ADMIN_IDS сразу получают админку.
        for admin_id in config.ADMIN_IDS:
            if admin_id == config.SUPERADMIN_ID:
                continue
            person = await self.ensure_user(admin_id)
            if person.role == ROLE_USER:
                person.role = ROLE_ADMIN
                await self.save_user(person)

    async def _ensure_user_columns(self) -> None:
        assert self._db is not None
        async with self._db.execute("PRAGMA table_info(users)") as cur:
            cols = {row[1] for row in await cur.fetchall()}
        if "currency" not in cols:
            await self._db.execute(
                "ALTER TABLE users ADD COLUMN currency TEXT NOT NULL DEFAULT 'ton'"
            )

    async def _migrate_old_filters(self) -> None:
        """если осталась старая таблица user_filters — переносим людей в users."""
        assert self._db is not None
        async with self._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='user_filters'"
        ) as cur:
            if not await cur.fetchone():
                return
        async with self._db.execute(
            "SELECT user_id, gift_name, backdrop, max_price, currency FROM user_filters"
        ) as cur:
            rows = await cur.fetchall()
        for user_id, gift_name, backdrop, max_price, currency in rows:
            role = ROLE_SUPERADMIN if int(user_id) == config.SUPERADMIN_ID else ROLE_USER
            await self._db.execute(
                """
                INSERT OR IGNORE INTO users
                (user_id, role, is_active, filter_model, filter_backdrop, max_price, currency)
                VALUES (?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    int(user_id),
                    role,
                    gift_name or None,
                    backdrop or None,
                    float(max_price or 0),
                    currency or "ton",
                ),
            )
        await self._db.execute("DROP TABLE user_filters")

    async def close(self) -> None:
        if self._db:
            await self._db.close()
            self._db = None

    def is_new(self, lot_id: str) -> bool:
        return lot_id not in self.seen

    async def mark_seen(self, lot_id: str) -> None:
        if lot_id in self.seen:
            return
        self.seen.add(lot_id)
        assert self._db is not None
        await self._db.execute(
            "INSERT OR IGNORE INTO seen_lots(lot_id, seen_at) VALUES (?, ?)",
            (lot_id, time.time()),
        )
        await self._db.commit()

    async def mark_many(self, lot_ids: list[str]) -> None:
        fresh = [x for x in lot_ids if x not in self.seen]
        if not fresh:
            return
        now = time.time()
        self.seen.update(fresh)
        assert self._db is not None
        await self._db.executemany(
            "INSERT OR IGNORE INTO seen_lots(lot_id, seen_at) VALUES (?, ?)",
            [(x, now) for x in fresh],
        )
        await self._db.commit()

    async def get_setting(self, key: str, default: str | None = None) -> str | None:
        assert self._db is not None
        async with self._db.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ) as cur:
            row = await cur.fetchone()
        return row[0] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        assert self._db is not None
        await self._db.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await self._db.commit()

    def _row_to_user(self, row: tuple) -> UserRecord:
        return UserRecord(
            user_id=int(row[0]),
            role=row[1] or ROLE_USER,
            is_active=bool(row[2]),
            filter_model=row[3],
            filter_backdrop=row[4],
            max_price=float(row[5] or 0),
            currency=row[6] if len(row) > 6 and row[6] else "ton",
        )

    async def get_user(self, user_id: int) -> UserRecord | None:
        assert self._db is not None
        async with self._db.execute(
            "SELECT user_id, role, is_active, filter_model, filter_backdrop, max_price, currency "
            "FROM users WHERE user_id = ?",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
        return self._row_to_user(row) if row else None

    async def ensure_user(self, user_id: int, default_role: str = ROLE_USER) -> UserRecord:
        """первый /start создаёт обычного user. владелец сразу становится superadmin."""
        if user_id == config.SUPERADMIN_ID:
            default_role = ROLE_SUPERADMIN
        existing = await self.get_user(user_id)
        if existing:
            if user_id == config.SUPERADMIN_ID and existing.role != ROLE_SUPERADMIN:
                existing.role = ROLE_SUPERADMIN
                await self.save_user(existing)
            return existing
        user = UserRecord(user_id=user_id, role=default_role, is_active=True)
        await self.save_user(user)
        return user

    async def save_user(self, user: UserRecord) -> None:
        assert self._db is not None
        await self._db.execute(
            """
            INSERT INTO users
            (user_id, role, is_active, filter_model, filter_backdrop, max_price, currency)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                role = excluded.role,
                is_active = excluded.is_active,
                filter_model = excluded.filter_model,
                filter_backdrop = excluded.filter_backdrop,
                max_price = excluded.max_price,
                currency = excluded.currency
            """,
            (
                user.user_id,
                user.role,
                1 if user.is_active else 0,
                user.filter_model,
                user.filter_backdrop,
                user.max_price,
                user.currency,
            ),
        )
        await self._db.commit()

    # короткие имена, как раньше вызывали фильтры.
    async def get_filter(self, user_id: int) -> UserRecord | None:
        return await self.get_user(user_id)

    async def ensure_filter(self, user_id: int) -> UserRecord:
        return await self.ensure_user(user_id)

    async def save_filter(self, filt: UserRecord) -> None:
        await self.save_user(filt)

    async def list_active_users(self) -> list[UserRecord]:
        """кому слать алерты: только с включённым is_active."""
        assert self._db is not None
        async with self._db.execute(
            "SELECT user_id, role, is_active, filter_model, filter_backdrop, max_price, currency "
            "FROM users WHERE is_active = 1"
        ) as cur:
            rows = await cur.fetchall()
        return [self._row_to_user(row) for row in rows]

    async def list_user_ids(self) -> list[int]:
        assert self._db is not None
        async with self._db.execute("SELECT user_id FROM users") as cur:
            rows = await cur.fetchall()
        return [int(row[0]) for row in rows]

    async def set_role(self, user_id: int, role: str) -> UserRecord:
        user = await self.ensure_user(user_id)
        if user.role == ROLE_SUPERADMIN and user_id == config.SUPERADMIN_ID:
            return user
        user.role = role
        await self.save_user(user)
        return user

    async def set_active(self, user_id: int, is_active: bool) -> UserRecord:
        user = await self.ensure_user(user_id)
        user.is_active = is_active
        await self.save_user(user)
        return user

    async def stats(self) -> dict[str, int]:
        assert self._db is not None
        async with self._db.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active,
                SUM(CASE WHEN role IN ('admin', 'superadmin') THEN 1 ELSE 0 END) AS admins,
                SUM(
                    CASE WHEN (
                        (filter_model IS NOT NULL AND filter_model != '')
                        OR (filter_backdrop IS NOT NULL AND filter_backdrop != '')
                        OR max_price > 0
                    ) THEN 1 ELSE 0 END
                ) AS filters
            FROM users
            """
        ) as cur:
            row = await cur.fetchone()
        return {
            "total": int(row[0] or 0),
            "active": int(row[1] or 0),
            "admins": int(row[2] or 0),
            "filters": int(row[3] or 0),
        }
