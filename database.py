"""SQLite access layer and schema for Bread.

All timestamps are Unix seconds (UTC). All access goes through one connection,
serialized by a lock, so a transaction can never interleave with other queries.
"""

import asyncio
import time
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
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
    message_id                INTEGER,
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
    closed_at                 INTEGER,
    transcript_saved          INTEGER NOT NULL DEFAULT 0
                              CHECK (transcript_saved IN (0, 1))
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


class PostRefused(Exception):
    """A trade can't be posted. reason is 'banned', 'limit' or 'cooldown'."""

    def __init__(self, reason: str, retry_after: int = 0) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


# Statuses that count against a user's listing limit.
ACTIVE_STATUSES = ("OPEN", "IN_TICKET")

MAX_VOUCH_COMMENT = 300


def like_pattern(term: str) -> str:
    """A LIKE pattern matching term anywhere, with %, _ and \\ in term taken literally.

    Use with ESCAPE '\\'."""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


@dataclass(frozen=True)
class VouchResult:
    """What happened to a vouch attempt.

    status is one of:
      recorded   saved; the other trader hasn't vouched yet
      completed  saved, and it was the second vouch, so the trade is now COMPLETED
      duplicate  this person already vouched on this trade
      not_trader the voucher is not one of the ticket's two traders
      ended      the ticket is no longer active (cancelled or already completed)
    target_id is who was vouched for, when the vouch was saved.
    """

    status: str
    target_id: int | None = None

    @property
    def saved(self) -> bool:
        return self.status in ("recorded", "completed")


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
            await self._migrate()
        except BaseException:
            await self.close()
            raise

    async def _migrate(self) -> None:
        """Bring databases created by earlier stages up to date."""
        async with self.conn.execute("PRAGMA table_info(tickets)") as cursor:
            columns = {row["name"] for row in await cursor.fetchall()}
        if "message_id" not in columns:
            await self.conn.execute("ALTER TABLE tickets ADD COLUMN message_id INTEGER")
        if "transcript_saved" not in columns:
            await self.conn.execute(
                "ALTER TABLE tickets ADD COLUMN transcript_saved INTEGER NOT NULL DEFAULT 0 "
                "CHECK (transcript_saved IN (0, 1))"
            )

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

    async def all_settings(self) -> dict[int, dict[str, str]]:
        """Every server's settings, as {guild_id: {key: value}}."""
        result: dict[int, dict[str, str]] = {}
        for row in await self.fetchall("SELECT guild_id, key, value FROM settings"):
            result.setdefault(row["guild_id"], {})[row["key"]] = row["value"]
        return result

    async def set_settings(self, guild_id: int, values: dict[str, str]) -> None:
        """Save several settings in one transaction."""
        async with self.transaction() as conn:
            for key, value in values.items():
                await conn.execute(
                    "INSERT INTO settings (guild_id, key, value) VALUES (?, ?, ?) "
                    "ON CONFLICT (guild_id, key) DO UPDATE SET value = excluded.value",
                    (guild_id, key, value),
                )

    async def catalog_get(self, guild_id: int, entry_id: int) -> aiosqlite.Row | None:
        return await self.fetchone(
            "SELECT * FROM catalog WHERE guild_id = ? AND id = ?", (guild_id, entry_id)
        )

    # Bans and cooldowns

    async def is_banned(self, guild_id: int, user_id: int) -> bool:
        row = await self.fetchone(
            "SELECT 1 FROM bans WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )
        return row is not None

    async def cooldown_remaining(self, guild_id: int, user_id: int, action: str) -> int:
        row = await self.fetchone(
            "SELECT expires_at FROM cooldowns WHERE guild_id = ? AND user_id = ? AND action = ?",
            (guild_id, user_id, action),
        )
        return max(0, row["expires_at"] - int(time.time())) if row else 0

    async def clear_cooldown(self, guild_id: int, user_id: int, action: str) -> None:
        await self.execute(
            "DELETE FROM cooldowns WHERE guild_id = ? AND user_id = ? AND action = ?",
            (guild_id, user_id, action),
        )

    # Trades

    async def count_active_listings(self, guild_id: int, user_id: int) -> int:
        row = await self.fetchone(
            "SELECT COUNT(*) FROM trades WHERE guild_id = ? AND poster_id = ? "
            "AND status IN ('OPEN', 'IN_TICKET')",
            (guild_id, user_id),
        )
        return row[0]

    async def create_trade(
        self,
        guild_id: int,
        poster_id: int,
        note: str | None,
        offer: Sequence[tuple[str, int, int | None]],
        request: Sequence[tuple[str, int, int | None]],
        *,
        max_active: int,
        cooldown_seconds: int,
        lifetime_seconds: int,
    ) -> int:
        """Check the ban, listing limit and cooldown, then insert the trade and its items.

        Everything happens in one transaction, so two clicks at the same moment
        can't both get past the limits. Items are (name, quantity, catalog_id).
        Raises PostRefused. Returns the new trade ID.
        """
        now = int(time.time())
        async with self.transaction() as conn:
            async with conn.execute(
                "SELECT 1 FROM bans WHERE guild_id = ? AND user_id = ?", (guild_id, poster_id)
            ) as cursor:
                if await cursor.fetchone():
                    raise PostRefused("banned")
            async with conn.execute(
                "SELECT COUNT(*) FROM trades WHERE guild_id = ? AND poster_id = ? "
                "AND status IN ('OPEN', 'IN_TICKET')",
                (guild_id, poster_id),
            ) as cursor:
                if (await cursor.fetchone())[0] >= max_active:
                    raise PostRefused("limit")
            async with conn.execute(
                "SELECT expires_at FROM cooldowns "
                "WHERE guild_id = ? AND user_id = ? AND action = 'post'",
                (guild_id, poster_id),
            ) as cursor:
                row = await cursor.fetchone()
                if row and row["expires_at"] > now:
                    raise PostRefused("cooldown", row["expires_at"] - now)

            async with conn.execute(
                "INSERT INTO trades (guild_id, poster_id, note, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (guild_id, poster_id, note, now, now + lifetime_seconds),
            ) as cursor:
                trade_id = cursor.lastrowid
            for side, items in (("OFFER", offer), ("REQUEST", request)):
                for position, (name, quantity, catalog_id) in enumerate(items):
                    if catalog_id is not None:
                        # The entry may have been removed while the user was building.
                        async with conn.execute(
                            "SELECT 1 FROM catalog WHERE id = ?", (catalog_id,)
                        ) as cursor:
                            if not await cursor.fetchone():
                                catalog_id = None
                    await conn.execute(
                        "INSERT INTO trade_items (trade_id, side, position, catalog_id, name, quantity) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (trade_id, side, position, catalog_id, name, quantity),
                    )
            await conn.execute(
                "INSERT INTO cooldowns (guild_id, user_id, action, expires_at) "
                "VALUES (?, ?, 'post', ?) "
                "ON CONFLICT (guild_id, user_id, action) DO UPDATE SET expires_at = excluded.expires_at",
                (guild_id, poster_id, now + cooldown_seconds),
            )
        return trade_id

    async def get_trade(self, trade_id: int) -> aiosqlite.Row | None:
        return await self.fetchone("SELECT * FROM trades WHERE id = ?", (trade_id,))

    async def get_trade_items(self, trade_id: int) -> list[aiosqlite.Row]:
        return await self.fetchall(
            "SELECT * FROM trade_items WHERE trade_id = ? ORDER BY side, position", (trade_id,)
        )

    async def set_trade_message(self, trade_id: int, channel_id: int, message_id: int) -> None:
        await self.execute(
            "UPDATE trades SET channel_id = ?, message_id = ? WHERE id = ?",
            (channel_id, message_id, trade_id),
        )

    async def transition_trade(
        self, trade_id: int, expected: str, new: str, *, poster_id: int | None = None
    ) -> bool:
        """Atomically move a trade from one status to another.

        Returns False if the trade wasn't in the expected status (or isn't the
        given poster's), so of two simultaneous callers only one gets True.
        """
        sql = (
            "UPDATE trades SET status = ?, "
            "completed_at = CASE WHEN ? = 'COMPLETED' THEN unixepoch() ELSE completed_at END "
            "WHERE id = ? AND status = ?"
        )
        params: list[Any] = [new, new, trade_id, expected]
        if poster_id is not None:
            sql += " AND poster_id = ?"
            params.append(poster_id)
        return await self.execute(sql, params) == 1

    async def open_trades_by_poster(self, guild_id: int, user_id: int) -> list[aiosqlite.Row]:
        return await self.fetchall(
            "SELECT * FROM trades WHERE guild_id = ? AND poster_id = ? AND status = 'OPEN'",
            (guild_id, user_id),
        )

    async def stranded_trades(self, guild_id: int) -> list[aiosqlite.Row]:
        """Trades marked IN_TICKET that have no active ticket (e.g. a crash mid-accept)."""
        return await self.fetchall(
            "SELECT * FROM trades t WHERE t.guild_id = ? AND t.status = 'IN_TICKET' "
            "AND NOT EXISTS (SELECT 1 FROM tickets k WHERE k.trade_id = t.id AND k.status = 'ACTIVE')",
            (guild_id,),
        )

    # Tickets

    async def open_ticket(self, trade_id: int, accepter_id: int) -> int | None:
        """Atomically accept a trade: OPEN -> IN_TICKET and create the ticket row.

        Of any number of simultaneous callers exactly one gets a ticket ID; the rest
        get None. Also None if the accepter is the poster, or if the listing is past its
        expiry (it may not have been swept yet, for example right after the bot was offline).
        """
        async with self.transaction() as conn:
            async with conn.execute(
                "UPDATE trades SET status = 'IN_TICKET' "
                "WHERE id = ? AND status = 'OPEN' AND poster_id != ? AND expires_at > ?",
                (trade_id, accepter_id, int(time.time())),
            ) as cursor:
                if cursor.rowcount != 1:
                    return None
            async with conn.execute(
                "INSERT INTO tickets (trade_id, guild_id, poster_id, accepter_id) "
                "SELECT id, guild_id, poster_id, ? FROM trades WHERE id = ?",
                (accepter_id, trade_id),
            ) as cursor:
                return cursor.lastrowid

    async def get_ticket(self, ticket_id: int) -> aiosqlite.Row | None:
        return await self.fetchone("SELECT * FROM tickets WHERE id = ?", (ticket_id,))

    async def get_ticket_by_channel(self, channel_id: int) -> aiosqlite.Row | None:
        return await self.fetchone("SELECT * FROM tickets WHERE channel_id = ?", (channel_id,))

    async def active_tickets_for_user(self, guild_id: int, user_id: int) -> list[aiosqlite.Row]:
        return await self.fetchall(
            "SELECT * FROM tickets WHERE guild_id = ? AND status = 'ACTIVE' "
            "AND (poster_id = ? OR accepter_id = ?)",
            (guild_id, user_id, user_id),
        )

    async def unclosed_tickets(self, guild_id: int) -> list[aiosqlite.Row]:
        return await self.fetchall(
            "SELECT * FROM tickets WHERE guild_id = ? AND closed_at IS NULL", (guild_id,)
        )

    async def set_ticket_channel(self, ticket_id: int, channel_id: int) -> None:
        await self.execute(
            "UPDATE tickets SET channel_id = ? WHERE id = ?", (channel_id, ticket_id)
        )

    async def set_ticket_message(self, ticket_id: int, message_id: int) -> None:
        await self.execute(
            "UPDATE tickets SET message_id = ? WHERE id = ?", (message_id, ticket_id)
        )

    async def mark_ticket_closed(self, ticket_id: int) -> bool:
        """True only for the first caller."""
        return (
            await self.execute(
                "UPDATE tickets SET closed_at = unixepoch() WHERE id = ? AND closed_at IS NULL",
                (ticket_id,),
            )
            == 1
        )

    async def confirm_cancel(self, ticket_id: int, user_id: int) -> aiosqlite.Row | None:
        """Record one trader's agreement to cancel. None if the ticket isn't active
        or the user isn't one of its traders."""
        async with self.transaction() as conn:
            async with conn.execute(
                "UPDATE tickets SET "
                "poster_cancel_confirmed = CASE WHEN poster_id = ? THEN 1 ELSE poster_cancel_confirmed END, "
                "accepter_cancel_confirmed = CASE WHEN accepter_id = ? THEN 1 ELSE accepter_cancel_confirmed END "
                "WHERE id = ? AND status = 'ACTIVE' AND (poster_id = ? OR accepter_id = ?)",
                (user_id, user_id, ticket_id, user_id, user_id),
            ) as cursor:
                if cursor.rowcount != 1:
                    return None
            async with conn.execute(
                "SELECT * FROM tickets WHERE id = ?", (ticket_id,)
            ) as cursor:
                return await cursor.fetchone()

    async def cancel_ticket(self, ticket_id: int, *, reopen: bool) -> bool:
        """Cancel an active ticket and discard its pending vouches.

        The trade goes back to OPEN if reopen, otherwise to DELETED. Returns False if
        the ticket was no longer active, so only one of several callers succeeds.
        """
        async with self.transaction() as conn:
            async with conn.execute(
                "UPDATE tickets SET status = 'CANCELLED', ended_at = unixepoch() "
                "WHERE id = ? AND status = 'ACTIVE'",
                (ticket_id,),
            ) as cursor:
                if cursor.rowcount != 1:
                    return False
            await conn.execute("DELETE FROM vouches WHERE ticket_id = ?", (ticket_id,))
            await conn.execute(
                "UPDATE trades SET status = ? WHERE status = 'IN_TICKET' "
                "AND id = (SELECT trade_id FROM tickets WHERE id = ?)",
                ("OPEN" if reopen else "DELETED", ticket_id),
            )
        return True

    async def acquire_cooldown(
        self, guild_id: int, user_id: int, action: str, seconds: int
    ) -> int:
        """Start a cooldown if none is running. Returns 0 if started, else seconds left."""
        now = int(time.time())
        started = await self.execute(
            "INSERT INTO cooldowns (guild_id, user_id, action, expires_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (guild_id, user_id, action) DO UPDATE SET expires_at = excluded.expires_at "
            "WHERE cooldowns.expires_at <= ?",
            (guild_id, user_id, action, now + seconds, now),
        )
        if started:
            return 0
        return max(1, await self.cooldown_remaining(guild_id, user_id, action))

    async def vouch_count(self, guild_id: int, user_id: int) -> int:
        """Vouches received on completed trades."""
        row = await self.fetchone(
            "SELECT COUNT(*) FROM vouches v JOIN trades t ON t.id = v.trade_id "
            "WHERE v.guild_id = ? AND v.target_id = ? AND t.status = 'COMPLETED'",
            (guild_id, user_id),
        )
        return row[0]

    # Vouches

    async def ticket_vouches(self, ticket_id: int) -> list[aiosqlite.Row]:
        """Every vouch left in a ticket, oldest first. Pending vouches included."""
        return await self.fetchall(
            "SELECT * FROM vouches WHERE ticket_id = ? ORDER BY id", (ticket_id,)
        )

    async def add_vouch(
        self, ticket_id: int, voucher_id: int, rating: int, comment: str
    ) -> VouchResult:
        """Record a vouch and, if it is the second one, complete the trade.

        The ticket check, the trader check, the duplicate check, the insert and the
        completion all happen in one transaction. So two clicks at once save one
        vouch, a vouch racing a cancel is either saved before the cancel (and then
        deleted by it) or refused, and of two vouches at once exactly one completes
        the trade. The target is always the other trader; it can't be chosen.
        """
        async with self.transaction() as conn:
            ticket = await self._active_ticket(conn, ticket_id)
            if ticket is None:
                return VouchResult("ended")
            if voucher_id == ticket["poster_id"]:
                target_id = ticket["accepter_id"]
            elif voucher_id == ticket["accepter_id"]:
                target_id = ticket["poster_id"]
            else:
                return VouchResult("not_trader")
            async with conn.execute(
                "INSERT INTO vouches "
                "(trade_id, ticket_id, guild_id, voucher_id, target_id, rating, comment) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (trade_id, voucher_id) DO NOTHING",
                (
                    ticket["trade_id"],
                    ticket_id,
                    ticket["guild_id"],
                    voucher_id,
                    target_id,
                    rating,
                    comment,
                ),
            ) as cursor:
                if cursor.rowcount != 1:
                    return VouchResult("duplicate")
            async with conn.execute(
                "SELECT COUNT(*) FROM vouches WHERE ticket_id = ?", (ticket_id,)
            ) as cursor:
                vouched = (await cursor.fetchone())[0]
            if vouched >= 2:
                await self._complete(conn, ticket)
                return VouchResult("completed", target_id)
        return VouchResult("recorded", target_id)

    async def resolve_ticket(self, ticket_id: int) -> str:
        """Staff completes a trade where one trader never vouched.

        Needs at least one vouch, since a vouch is the only evidence the exchange
        happened. Only the vouches already given count. Returns 'completed',
        'no_vouches' or 'ended' (the ticket wasn't active).
        """
        async with self.transaction() as conn:
            ticket = await self._active_ticket(conn, ticket_id)
            if ticket is None:
                return "ended"
            async with conn.execute(
                "SELECT COUNT(*) FROM vouches WHERE ticket_id = ?", (ticket_id,)
            ) as cursor:
                if (await cursor.fetchone())[0] == 0:
                    return "no_vouches"
            await self._complete(conn, ticket)
        return "completed"

    async def mark_transcript_saved(self, ticket_id: int) -> None:
        await self.execute("UPDATE tickets SET transcript_saved = 1 WHERE id = ?", (ticket_id,))

    # Profiles and leaderboard. Vouches count only on COMPLETED trades, everywhere.

    async def profile_stats(self, guild_id: int, user_id: int) -> dict[str, Any]:
        """Everything /profile shows except the comments. Zeros for a user with no data."""
        vouches = await self.fetchone(
            "SELECT COUNT(*) AS n, AVG(v.rating) AS avg FROM vouches v "
            "JOIN trades t ON t.id = v.trade_id AND t.status = 'COMPLETED' "
            "WHERE v.guild_id = ? AND v.target_id = ?",
            (guild_id, user_id),
        )
        tickets = await self.fetchone(
            "SELECT COALESCE(SUM(status = 'COMPLETED'), 0) AS completed, "
            "COALESCE(SUM(status = 'CANCELLED'), 0) AS cancelled FROM tickets "
            "WHERE guild_id = ? AND (poster_id = ? OR accepter_id = ?)",
            (guild_id, user_id, user_id),
        )
        return {
            "vouches": vouches["n"],
            "avg_rating": vouches["avg"],
            "completed": tickets["completed"],
            "cancelled": tickets["cancelled"],
            "active_listings": await self.count_active_listings(guild_id, user_id),
        }

    async def recent_vouches(
        self, guild_id: int, user_id: int, limit: int = 5
    ) -> list[aiosqlite.Row]:
        """The newest vouches a user received on completed trades."""
        return await self.fetchall(
            "SELECT v.voucher_id, v.rating, v.comment, v.created_at FROM vouches v "
            "JOIN trades t ON t.id = v.trade_id AND t.status = 'COMPLETED' "
            "WHERE v.guild_id = ? AND v.target_id = ? ORDER BY v.created_at DESC, v.id DESC LIMIT ?",
            (guild_id, user_id, limit),
        )

    async def leaderboard(self, guild_id: int, limit: int, offset: int) -> list[aiosqlite.Row]:
        """Members by vouches received, best first. Ties go to the higher average, then
        the lower user ID, so the order never shuffles between pages."""
        return await self.fetchall(
            "SELECT v.target_id AS user_id, COUNT(*) AS vouches, AVG(v.rating) AS avg_rating "
            "FROM vouches v JOIN trades t ON t.id = v.trade_id AND t.status = 'COMPLETED' "
            "WHERE v.guild_id = ? GROUP BY v.target_id "
            "ORDER BY vouches DESC, avg_rating DESC, v.target_id ASC LIMIT ? OFFSET ?",
            (guild_id, limit, offset),
        )

    async def leaderboard_size(self, guild_id: int) -> int:
        row = await self.fetchone(
            "SELECT COUNT(DISTINCT v.target_id) FROM vouches v "
            "JOIN trades t ON t.id = v.trade_id AND t.status = 'COMPLETED' WHERE v.guild_id = ?",
            (guild_id,),
        )
        return row[0]

    # Search and /mytrades

    async def search_open_trades(
        self, guild_id: int, term: str, limit: int, offset: int
    ) -> tuple[list[aiosqlite.Row], int]:
        """Open, unexpired trades offering or requesting an item whose name contains term.

        Returns (one page of trades, total matches), newest first.
        """
        where = (
            "t.guild_id = ? AND t.status = 'OPEN' AND t.expires_at > ? AND EXISTS ("
            "SELECT 1 FROM trade_items i WHERE i.trade_id = t.id AND i.name LIKE ? ESCAPE '\\')"
        )
        params = (guild_id, int(time.time()), like_pattern(term))
        total = (await self.fetchone(f"SELECT COUNT(*) FROM trades t WHERE {where}", params))[0]
        rows = await self.fetchall(
            f"SELECT t.* FROM trades t WHERE {where} "
            "ORDER BY t.created_at DESC, t.id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )
        return rows, total

    async def user_trades(
        self, guild_id: int, user_id: int, limit: int, offset: int
    ) -> tuple[list[aiosqlite.Row], int]:
        """A user's trades: ones they posted and ones they accepted (still active or
        completed). Deleted listings are left out. Live trades first, then newest.
        Returns (one page, total)."""
        where = (
            "t.guild_id = ? AND t.status != 'DELETED' AND (t.poster_id = ? OR EXISTS ("
            "SELECT 1 FROM tickets k WHERE k.trade_id = t.id AND k.accepter_id = ? "
            "AND k.status IN ('ACTIVE', 'COMPLETED')))"
        )
        params = (guild_id, user_id, user_id)
        total = (await self.fetchone(f"SELECT COUNT(*) FROM trades t WHERE {where}", params))[0]
        rows = await self.fetchall(
            f"SELECT t.* FROM trades t WHERE {where} "
            "ORDER BY (t.status IN ('OPEN', 'IN_TICKET')) DESC, t.created_at DESC, t.id DESC "
            "LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )
        return rows, total

    async def items_for_trades(self, trade_ids: Sequence[int]) -> dict[int, list[aiosqlite.Row]]:
        if not trade_ids:
            return {}
        marks = ",".join("?" * len(trade_ids))
        rows = await self.fetchall(
            f"SELECT * FROM trade_items WHERE trade_id IN ({marks}) ORDER BY side, position",
            tuple(trade_ids),
        )
        grouped: dict[int, list[aiosqlite.Row]] = {trade_id: [] for trade_id in trade_ids}
        for row in rows:
            grouped[row["trade_id"]].append(row)
        return grouped

    async def item_name_suggestions(
        self, guild_id: int, current: str, limit: int = 25
    ) -> list[str]:
        """Catalog items and items in open trades whose name contains current."""
        rows = await self.fetchall(
            "SELECT name FROM ("
            "  SELECT name FROM catalog WHERE guild_id = ? AND kind = 'item'"
            "  UNION"
            "  SELECT i.name FROM trade_items i JOIN trades t ON t.id = i.trade_id "
            "  WHERE t.guild_id = ? AND t.status = 'OPEN'"
            ") WHERE name LIKE ? ESCAPE '\\' ORDER BY name LIMIT ?",
            (guild_id, guild_id, like_pattern(current), limit),
        )
        return [row["name"] for row in rows]

    # Wishlists

    async def wishlist_add(self, guild_id: int, user_id: int, name: str, max_items: int) -> str:
        """'added', 'exists' or 'full'. The count and the insert are one transaction."""
        async with self.transaction() as conn:
            async with conn.execute(
                "SELECT 1 FROM wishlists WHERE guild_id = ? AND user_id = ? AND item_name = ?",
                (guild_id, user_id, name),
            ) as cursor:
                if await cursor.fetchone():
                    return "exists"
            async with conn.execute(
                "SELECT COUNT(*) FROM wishlists WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ) as cursor:
                if (await cursor.fetchone())[0] >= max_items:
                    return "full"
            await conn.execute(
                "INSERT INTO wishlists (guild_id, user_id, item_name) VALUES (?, ?, ?)",
                (guild_id, user_id, name),
            )
        return "added"

    async def wishlist_remove(self, guild_id: int, user_id: int, name: str) -> bool:
        return bool(
            await self.execute(
                "DELETE FROM wishlists WHERE guild_id = ? AND user_id = ? AND item_name = ?",
                (guild_id, user_id, name),
            )
        )

    async def wishlist_list(self, guild_id: int, user_id: int) -> list[aiosqlite.Row]:
        return await self.fetchall(
            "SELECT * FROM wishlists WHERE guild_id = ? AND user_id = ? ORDER BY item_name",
            (guild_id, user_id),
        )

    async def wishlist_suggestions(
        self, guild_id: int, user_id: int, current: str, limit: int = 25
    ) -> list[str]:
        rows = await self.fetchall(
            "SELECT item_name FROM wishlists WHERE guild_id = ? AND user_id = ? "
            "AND item_name LIKE ? ESCAPE '\\' ORDER BY item_name LIMIT ?",
            (guild_id, user_id, like_pattern(current), limit),
        )
        return [row["item_name"] for row in rows]

    async def wishlist_matches(self, trade_id: int) -> list[aiosqlite.Row]:
        """(user_id, name) for every wishlisted item the trade offers. Never the poster
        and never someone who is banned from trading."""
        return await self.fetchall(
            "SELECT w.user_id, i.name FROM trade_items i "
            "JOIN trades t ON t.id = i.trade_id "
            "JOIN wishlists w ON w.guild_id = t.guild_id AND w.item_name = i.name "
            "WHERE i.trade_id = ? AND i.side = 'OFFER' AND w.user_id != t.poster_id "
            "AND NOT EXISTS (SELECT 1 FROM bans b WHERE b.guild_id = t.guild_id "
            "AND b.user_id = w.user_id) "
            "ORDER BY w.user_id, i.position",
            (trade_id,),
        )

    # Bans

    async def ban_user(self, guild_id: int, user_id: int, banned_by: int, reason: str) -> bool:
        """False if they were already banned (the original ban is kept)."""
        return (
            await self.execute(
                "INSERT INTO bans (guild_id, user_id, banned_by, reason) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (guild_id, user_id) DO NOTHING",
                (guild_id, user_id, banned_by, reason),
            )
            == 1
        )

    async def unban_user(self, guild_id: int, user_id: int) -> bool:
        return bool(
            await self.execute(
                "DELETE FROM bans WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
            )
        )

    # Expiry and stats

    async def expire_due_trades(self, now: int | None = None) -> list[int]:
        """OPEN -> EXPIRED for every open trade past its expiry. Returns their IDs.

        Trades in a ticket are left alone. Each change is conditional on the trade still
        being OPEN, so it can't undo an accept that got in first.
        """
        now = int(time.time()) if now is None else now
        expired: list[int] = []
        async with self.transaction() as conn:
            async with conn.execute(
                "SELECT id FROM trades WHERE status = 'OPEN' AND expires_at <= ? ORDER BY id",
                (now,),
            ) as cursor:
                due = [row["id"] for row in await cursor.fetchall()]
            for trade_id in due:
                async with conn.execute(
                    "UPDATE trades SET status = 'EXPIRED' WHERE id = ? AND status = 'OPEN'",
                    (trade_id,),
                ) as cursor:
                    if cursor.rowcount == 1:
                        expired.append(trade_id)
        return expired

    async def server_stats(self, guild_id: int) -> dict[str, Any]:
        by_status = {
            row["status"]: row["n"]
            for row in await self.fetchall(
                "SELECT status, COUNT(*) AS n FROM trades WHERE guild_id = ? GROUP BY status",
                (guild_id,),
            )
        }
        week_ago = int(time.time()) - 7 * 24 * 3600
        recent = await self.fetchone(
            "SELECT COUNT(*) FROM trades WHERE guild_id = ? AND status = 'COMPLETED' "
            "AND completed_at >= ?",
            (guild_id, week_ago),
        )
        vouches = await self.fetchone(
            "SELECT COUNT(*) AS n, AVG(v.rating) AS avg FROM vouches v "
            "JOIN trades t ON t.id = v.trade_id AND t.status = 'COMPLETED' WHERE v.guild_id = ?",
            (guild_id,),
        )
        tickets = await self.fetchone(
            "SELECT COALESCE(SUM(status = 'COMPLETED'), 0) AS completed, "
            "COALESCE(SUM(status = 'CANCELLED'), 0) AS cancelled FROM tickets WHERE guild_id = ?",
            (guild_id,),
        )
        traders = await self.fetchone(
            "SELECT COUNT(*) FROM ("
            "  SELECT poster_id AS user_id FROM tickets WHERE guild_id = ? AND status = 'COMPLETED'"
            "  UNION"
            "  SELECT accepter_id FROM tickets WHERE guild_id = ? AND status = 'COMPLETED')",
            (guild_id, guild_id),
        )
        return {
            "posted": sum(by_status.values()),
            "open": by_status.get("OPEN", 0),
            "in_ticket": by_status.get("IN_TICKET", 0),
            "completed": by_status.get("COMPLETED", 0),
            "deleted": by_status.get("DELETED", 0),
            "expired": by_status.get("EXPIRED", 0),
            "completed_this_week": recent[0],
            "vouches": vouches["n"],
            "avg_rating": vouches["avg"],
            "tickets_completed": tickets["completed"],
            "tickets_cancelled": tickets["cancelled"],
            "traders": traders[0],
        }

    @staticmethod
    async def _active_ticket(
        conn: aiosqlite.Connection, ticket_id: int
    ) -> aiosqlite.Row | None:
        async with conn.execute(
            "SELECT * FROM tickets WHERE id = ? AND status = 'ACTIVE'", (ticket_id,)
        ) as cursor:
            return await cursor.fetchone()

    @staticmethod
    async def _complete(conn: aiosqlite.Connection, ticket: aiosqlite.Row) -> None:
        """ACTIVE -> COMPLETED for the ticket and its trade. Call inside a transaction.

        Raises if either was not in the expected state, which rolls everything back
        rather than leaving a ticket and a trade that disagree.
        """
        async with conn.execute(
            "UPDATE tickets SET status = 'COMPLETED', ended_at = unixepoch() "
            "WHERE id = ? AND status = 'ACTIVE'",
            (ticket["id"],),
        ) as cursor:
            ticket_done = cursor.rowcount == 1
        async with conn.execute(
            "UPDATE trades SET status = 'COMPLETED', completed_at = unixepoch() "
            "WHERE id = ? AND status = 'IN_TICKET'",
            (ticket["trade_id"],),
        ) as cursor:
            trade_done = cursor.rowcount == 1
        if not (ticket_done and trade_done):
            raise RuntimeError(
                f"Can't complete ticket {ticket['id']}: ticket and trade {ticket['trade_id']} "
                "are not both active"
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
