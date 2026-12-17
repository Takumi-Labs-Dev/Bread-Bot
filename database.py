"""SQLite access layer and schema for Bread.

All timestamps are Unix seconds (UTC). All access goes through one connection,
serialized by a lock, so a transaction can never interleave with other queries.
"""

import asyncio
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS catalog (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    parent_id  INTEGER REFERENCES catalog(id) ON DELETE CASCADE,
    kind       TEXT    NOT NULL CHECK (kind IN ('category', 'subcategory', 'item')),
    name       TEXT    NOT NULL COLLATE NOCASE CHECK (length(name) BETWEEN 1 AND 100),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    CHECK ((kind = 'category') = (parent_id IS NULL))
);
-- IFNULL because SQLite treats NULLs as distinct in unique indexes.
CREATE UNIQUE INDEX IF NOT EXISTS catalog_unique_name
    ON catalog (guild_id, IFNULL(parent_id, 0), name);

CREATE TABLE IF NOT EXISTS trades (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     INTEGER NOT NULL,
    poster_id    INTEGER NOT NULL,
    status       TEXT    NOT NULL DEFAULT 'OPEN'
                 CHECK (status IN ('OPEN', 'IN_TICKET', 'COMPLETED', 'DELETED', 'EXPIRED')),
    note         TEXT    CHECK (note IS NULL OR length(note) <= 300),
    channel_id   INTEGER,
    message_id   INTEGER,
    created_at   INTEGER NOT NULL DEFAULT (unixepoch()),
    expires_at   INTEGER NOT NULL,
    completed_at INTEGER
);
CREATE INDEX IF NOT EXISTS trades_by_poster ON trades (guild_id, poster_id, status);
CREATE INDEX IF NOT EXISTS trades_by_expiry ON trades (status, expires_at);

CREATE TABLE IF NOT EXISTS trade_items (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id   INTEGER NOT NULL REFERENCES trades(id) ON DELETE CASCADE,
    side       TEXT    NOT NULL CHECK (side IN ('OFFER', 'REQUEST')),
    position   INTEGER NOT NULL CHECK (position BETWEEN 0 AND 9),
    catalog_id INTEGER REFERENCES catalog(id) ON DELETE SET NULL,
    name       TEXT    NOT NULL COLLATE NOCASE CHECK (length(name) BETWEEN 1 AND 100),
    quantity   INTEGER NOT NULL
               CHECK (typeof(quantity) = 'integer' AND quantity BETWEEN 1 AND 1000000),
    UNIQUE (trade_id, side, position)
);
CREATE INDEX IF NOT EXISTS trade_items_by_name ON trade_items (name);

-- One row per accept. A cancelled ticket stays as history while its trade reopens.
CREATE TABLE IF NOT EXISTS tickets (
    id                        INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id                  INTEGER NOT NULL REFERENCES trades(id) ON DELETE CASCADE,
    guild_id                  INTEGER NOT NULL,
    channel_id                INTEGER UNIQUE,
    poster_id                 INTEGER NOT NULL,
    accepter_id               INTEGER NOT NULL CHECK (accepter_id != poster_id),
    status                    TEXT    NOT NULL DEFAULT 'ACTIVE'
                              CHECK (status IN ('ACTIVE', 'COMPLETED', 'CANCELLED')),
    poster_cancel_confirmed   INTEGER NOT NULL DEFAULT 0
                              CHECK (poster_cancel_confirmed IN (0, 1)),
    accepter_cancel_confirmed INTEGER NOT NULL DEFAULT 0
                              CHECK (accepter_cancel_confirmed IN (0, 1)),
    created_at                INTEGER NOT NULL DEFAULT (unixepoch()),
    ended_at                  INTEGER,
    closed_at                 INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS tickets_one_active_per_trade
    ON tickets (trade_id) WHERE status = 'ACTIVE';

-- One vouch per person per trade. Vouches count only once the trade is COMPLETED,
-- and pending vouches must be deleted when a ticket is cancelled.
CREATE TABLE IF NOT EXISTS vouches (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id   INTEGER NOT NULL REFERENCES trades(id) ON DELETE CASCADE,
    ticket_id  INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    guild_id   INTEGER NOT NULL,
    voucher_id INTEGER NOT NULL,
    target_id  INTEGER NOT NULL CHECK (target_id != voucher_id),
    rating     INTEGER NOT NULL CHECK (typeof(rating) = 'integer' AND rating BETWEEN 1 AND 5),
    comment    TEXT    NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE (trade_id, voucher_id)
);
CREATE INDEX IF NOT EXISTS vouches_by_target ON vouches (guild_id, target_id);

CREATE TABLE IF NOT EXISTS wishlists (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    item_name  TEXT    NOT NULL COLLATE NOCASE CHECK (length(item_name) BETWEEN 1 AND 100),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE (guild_id, user_id, item_name)
);

CREATE TABLE IF NOT EXISTS bans (
    guild_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    banned_by  INTEGER NOT NULL,
    reason     TEXT    NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS settings (
    guild_id INTEGER NOT NULL,
    key      TEXT    NOT NULL,
    value    TEXT    NOT NULL,
    PRIMARY KEY (guild_id, key)
);

CREATE TABLE IF NOT EXISTS cooldowns (
    guild_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    action     TEXT    NOT NULL,
    expires_at INTEGER NOT NULL,
    PRIMARY KEY (guild_id, user_id, action)
);
"""


class Database:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path, isolation_level=None)
        try:
            self._conn.row_factory = aiosqlite.Row
            await self._conn.execute("PRAGMA foreign_keys = ON")
            await self._conn.execute("PRAGMA busy_timeout = 5000")
            await self._conn.executescript(SCHEMA)
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        if self._conn is not None:
            conn, self._conn = self._conn, None
            await conn.close()

    async def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        """Run one write statement and return the number of affected rows."""
        async with self._lock:
            async with self.conn.execute(sql, tuple(params)) as cursor:
                return cursor.rowcount

    async def fetchone(self, sql: str, params: Iterable[Any] = ()) -> aiosqlite.Row | None:
        async with self._lock:
            async with self.conn.execute(sql, tuple(params)) as cursor:
                return await cursor.fetchone()

    async def fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[aiosqlite.Row]:
        async with self._lock:
            async with self.conn.execute(sql, tuple(params)) as cursor:
                return list(await cursor.fetchall())

    # Catalog

    async def catalog_children(
        self, guild_id: int, parent_id: int | None
    ) -> list[aiosqlite.Row]:
        """Entries directly under parent_id, or the categories if parent_id is None."""
        return await self.fetchall(
            "SELECT * FROM catalog WHERE guild_id = ? AND parent_id IS ? ORDER BY name",
            (guild_id, parent_id),
        )

    async def catalog_find(
        self, guild_id: int, names: Sequence[str]
    ) -> aiosqlite.Row | None:
        """The entry at a path such as ("Weapons", "Assault", "M4A1"), or None."""
        row = None
        for name in names:
            row = await self.fetchone(
                "SELECT * FROM catalog WHERE guild_id = ? AND parent_id IS ? AND name = ?",
                (guild_id, row["id"] if row else None, name),
            )
            if row is None:
                return None
        return row

    async def catalog_add_paths(
        self, guild_id: int, paths: Iterable[Sequence[str]]
    ) -> list[int]:
        """Create every missing entry along each path, in one transaction.

        Returns the number of entries created for each path (0 = already existed).
        """
        kinds = ("category", "subcategory", "item")
        results: list[int] = []
        async with self.transaction() as conn:
            for path in paths:
                parent_id: int | None = None
                created = 0
                for kind, name in zip(kinds, path):
                    async with conn.execute(
                        "SELECT id FROM catalog "
                        "WHERE guild_id = ? AND parent_id IS ? AND name = ?",
                        (guild_id, parent_id, name),
                    ) as cursor:
                        row = await cursor.fetchone()
                    if row is None:
                        async with conn.execute(
                            "INSERT INTO catalog (guild_id, parent_id, kind, name) "
                            "VALUES (?, ?, ?, ?)",
                            (guild_id, parent_id, kind, name),
                        ) as cursor:
                            parent_id = cursor.lastrowid
                        created += 1
                    else:
                        parent_id = row["id"]
                results.append(created)
        return results

    async def catalog_rename(self, guild_id: int, entry_id: int, name: str) -> bool:
        """Rename an entry. Raises sqlite3.IntegrityError if a sibling has that name."""
        return bool(
            await self.execute(
                "UPDATE catalog SET name = ? WHERE guild_id = ? AND id = ?",
                (name, guild_id, entry_id),
            )
        )

    async def catalog_remove(self, guild_id: int, entry_id: int) -> bool:
        """Delete an entry and, by cascade, everything under it."""
        return bool(
            await self.execute(
                "DELETE FROM catalog WHERE guild_id = ? AND id = ?", (guild_id, entry_id)
            )
        )

    async def catalog_descendant_count(self, entry_id: int) -> int:
        row = await self.fetchone(
            "WITH RECURSIVE tree(id) AS ("
            "  SELECT id FROM catalog WHERE parent_id = ?"
            "  UNION ALL SELECT c.id FROM catalog c JOIN tree t ON c.parent_id = t.id"
            ") SELECT COUNT(*) FROM tree",
            (entry_id,),
        )
        return row[0]

    # Settings

    async def get_setting(self, guild_id: int, key: str) -> str | None:
        row = await self.fetchone(
            "SELECT value FROM settings WHERE guild_id = ? AND key = ?", (guild_id, key)
        )
        return row["value"] if row else None

    async def set_setting(self, guild_id: int, key: str, value: str) -> None:
        await self.execute(
            "INSERT INTO settings (guild_id, key, value) VALUES (?, ?, ?) "
            "ON CONFLICT (guild_id, key) DO UPDATE SET value = excluded.value",
            (guild_id, key, value),
        )

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """Run several statements atomically.

        Use the yielded connection inside the block. Calling execute/fetchone/fetchall
        on this Database from inside the block would deadlock on the lock.
        """
        async with self._lock:
            conn = self.conn
            await conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise
