"""
SQLite access layer – the single entry point for every database operation.

Rule: no other module opens its own connection.

* Async code uses :func:`execute`, :func:`execute_script` or
  :func:`transaction`; all of them take the global :data:`db_lock`.
* Synchronous code (archives, month recalculation in a worker thread) uses
  :func:`open_sync` and must be started through :func:`run_locked`, which
  holds the same lock while the worker thread runs.

The lock is what prevents "database is locked" errors when scans, buttons and
scheduled tasks write at the same time.
"""

import asyncio
import os
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone

import aiosqlite

import config

# NOT re-entrant: never call execute()/transaction() while already holding it,
# that would deadlock immediately.
db_lock = asyncio.Lock()


# === Connections ====================================================================

@asynccontextmanager
async def transaction(path: str | None = None):
    """Lock + connection; commits on success and rolls back on any error."""
    async with db_lock:
        async with aiosqlite.connect(path or config.DB_NAME) as conn:
            try:
                yield conn
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise


@contextmanager
def open_sync(path: str, rows: bool = False):
    """
    Blocking sqlite3 connection for code that runs in a worker thread.
    Commits on success, rolls back on error. The caller must hold db_lock
    (use run_locked) unless it only reads a finished archive file.
    """
    conn = sqlite3.connect(path)
    if rows:
        conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


async def run_locked(func, *args, **kwargs):
    """Run a blocking database function in a worker thread while holding db_lock."""
    async with db_lock:
        return await asyncio.to_thread(func, *args, **kwargs)


async def execute(query: str, params: tuple = (), fetch: str | None = None):
    """Run one query. fetch="one" / "all" returns rows, otherwise the row count."""
    async with transaction() as conn:
        cursor = await conn.execute(query, params)
        if fetch == "one":
            return await cursor.fetchone()
        if fetch == "all":
            return await cursor.fetchall()
        return cursor.rowcount


async def execute_script(statements: list[tuple[str, tuple]]):
    """Run several (query, params) pairs atomically in one transaction."""
    async with transaction() as conn:
        for query, params in statements:
            await conn.execute(query, params)


# === Schema ======================================================================

def schema_statements() -> list[str]:
    """CREATE statements shared by the main database and freshly created archives."""
    activity_cols = ", ".join(f"[{ch['name']}] INTEGER DEFAULT 0" for ch in config.CHANNELS_CONFIG.values())
    return [
        # current_points = activity points of the CURRENT month (checked against
        # min_points). Not to be confused with finances.points (loyalty balance).
        f"""CREATE TABLE IF NOT EXISTS members
              (user_id TEXT PRIMARY KEY, nickname TEXT, current_points INTEGER DEFAULT 0,
               min_points INTEGER DEFAULT 45, join_date TEXT, leads INTEGER DEFAULT 0, role TEXT,
               {activity_cols})""",
        # One row per (player, event post): protects against counting a post twice.
        """CREATE TABLE IF NOT EXISTS attendance_logs
              (user_id TEXT, message_id TEXT, guild_id TEXT, channel_id TEXT,
               event_type TEXT, is_lead INTEGER, UNIQUE(user_id, message_id))""",
        "CREATE TABLE IF NOT EXISTS processed_msgs (msg_id TEXT PRIMARY KEY)",
        # Loyalty balance. The guild treasury is the row of GUILD_MASTER_ID.
        "CREATE TABLE IF NOT EXISTS finances (user_id TEXT PRIMARY KEY, points INTEGER DEFAULT 0)",
        """CREATE TABLE IF NOT EXISTS finance_logs
              (log_id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT, user_id TEXT,
               action TEXT, amount INTEGER, officer_id TEXT)""",
        # current_month = "YYYY-MM" of the data now stored in members/attendance_logs.
        # Lets the bot notice a month change even if it was offline at midnight.
        "CREATE TABLE IF NOT EXISTS bot_meta (key TEXT PRIMARY KEY, value TEXT)",
        """CREATE TABLE IF NOT EXISTS month_closures
              (month_key TEXT PRIMARY KEY, status TEXT, closed_at TEXT,
               last_recheck_at TEXT, recheck_count INTEGER DEFAULT 0, note TEXT)""",
    ]


def add_missing_activity_columns(conn: sqlite3.Connection) -> list[str]:
    """New entries in CHANNELS_CONFIG need new columns (CREATE IF NOT EXISTS won't add them)."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(members)")}
    added = []
    for ch in config.CHANNELS_CONFIG.values():
        if ch["name"] not in existing:
            conn.execute(f"ALTER TABLE members ADD COLUMN [{ch['name']}] INTEGER DEFAULT 0")
            added.append(ch["name"])
    return added


def create_schema_sync(path: str):
    """Create an empty database with all tables (for an archive that does not exist yet)."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open_sync(path) as conn:
        for stmt in schema_statements():
            conn.execute(stmt)


def snowflake_to_month(msg_id) -> str:
    """Discord message ID -> "YYYY-MM" in the bot's timezone."""
    ts = ((int(msg_id) >> 22) + 1420070400000) / 1000
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(config.TZ).strftime("%Y-%m")


def init_db_sync(path: str | None = None) -> list[str]:
    """Create/upgrade all tables. Returns the activity columns that were added."""
    path = path or config.DB_NAME
    with open_sync(path) as conn:
        for stmt in schema_statements():
            conn.execute(stmt)
        added = add_missing_activity_columns(conn)
        # The treasury row must exist so balance commands work on an empty database.
        conn.execute("INSERT OR IGNORE INTO finances (user_id) VALUES (?)", (str(config.GUILD_MASTER_ID),))
        # First start: derive the stored month from the newest counted event post.
        if not conn.execute("SELECT 1 FROM bot_meta WHERE key = 'current_month'").fetchone():
            last = conn.execute("SELECT MAX(CAST(message_id AS INTEGER)) FROM attendance_logs").fetchone()[0]
            month = snowflake_to_month(last) if last else datetime.now(config.TZ).strftime("%Y-%m")
            conn.execute("INSERT INTO bot_meta (key, value) VALUES ('current_month', ?)", (month,))
    return added


async def init_db() -> list[str]:
    return await run_locked(init_db_sync)


# === Bot metadata and month journal =========================================================

async def get_meta(key: str, default=None):
    row = await execute("SELECT value FROM bot_meta WHERE key = ?", (key,), fetch="one")
    return row[0] if row else default


async def set_meta(key: str, value: str):
    await execute("INSERT OR REPLACE INTO bot_meta (key, value) VALUES (?, ?)", (key, str(value)))


async def get_closure(month_key: str):
    """(status, closed_at, last_recheck_at, recheck_count, note) or None."""
    return await execute(
        "SELECT status, closed_at, last_recheck_at, recheck_count, note FROM month_closures WHERE month_key = ?",
        (month_key,), fetch="one")


async def set_closure(month_key: str, **fields):
    """Create or update a month-closure journal entry (status, closed_at, note, ...)."""
    statements = [("INSERT OR IGNORE INTO month_closures (month_key, recheck_count) VALUES (?, 0)", (month_key,))]
    if fields:
        sets = ", ".join(f"{k} = ?" for k in fields)
        statements.append((f"UPDATE month_closures SET {sets} WHERE month_key = ?", (*fields.values(), month_key)))
    await execute_script(statements)


# === Backups =======================================================================

def backup_db_sync(src: str, dst: str) -> dict:
    """
    Consistent copy through SQLite's backup API (unlike a file copy it can never
    capture half a write). The copy is verified with PRAGMA integrity_check and
    row counts, and only then atomically moved to ``dst``.
    Returns the row counts of the key tables.
    """
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    tmp = dst + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    src_conn, dst_conn = sqlite3.connect(src), sqlite3.connect(tmp)
    try:
        src_conn.backup(dst_conn)
        result = dst_conn.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError(f"integrity_check of the copy: {result}")
        counts = {}
        for table in ("members", "attendance_logs", "processed_msgs"):
            n_src = src_conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            n_dst = dst_conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            if n_src != n_dst:
                raise RuntimeError(f"{table}: {n_src} rows in the source, {n_dst} in the copy")
            counts[table] = n_dst
    finally:
        src_conn.close()
        dst_conn.close()
    os.replace(tmp, dst)
    return counts


async def backup_db(src: str, dst: str) -> dict:
    return await run_locked(backup_db_sync, src, dst)


# === Loyalty balance ===================================================================

async def get_balance(user_id) -> int:
    row = await execute("SELECT points FROM finances WHERE user_id = ?", (str(user_id),), fetch="one")
    return row[0] if row else 0


async def add_finance_log(date: str, user_id, action: str, amount: int, officer_id):
    await execute(
        "INSERT INTO finance_logs (date, user_id, action, amount, officer_id) VALUES (?, ?, ?, ?, ?)",
        (date, str(user_id), action, amount, str(officer_id)))


async def add_points(user_id, amount: int):
    """Credit loyalty points (creates the finance row if needed)."""
    uid = str(user_id)
    await execute_script([
        ("INSERT OR IGNORE INTO finances (user_id) VALUES (?)", (uid,)),
        ("UPDATE finances SET points = points + ? WHERE user_id = ?", (amount, uid)),
    ])


async def spend_points(user_id, amount: int) -> bool:
    """
    Debit loyalty points only if the balance is sufficient (WHERE points >= ?).
    Returns True if the debit happened. The check in SQL makes a double click
    or a race unable to push a balance below zero.
    """
    uid = str(user_id)
    async with transaction() as conn:
        await conn.execute("INSERT OR IGNORE INTO finances (user_id) VALUES (?)", (uid,))
        cursor = await conn.execute(
            "UPDATE finances SET points = points - ? WHERE user_id = ? AND points >= ?", (amount, uid, amount))
        return cursor.rowcount > 0


async def transfer_points(sender_id, receiver_id, amount: int, commission: int, date: str,
                          sender_name: str = "", receiver_name: str = "") -> bool:
    """
    Move ``amount`` from sender to receiver; ``commission`` of it goes to the
    guild treasury. Debit, credits and log entries form ONE transaction:
    either everything is written or nothing. Returns False if the balance is too low.
    """
    s, r, t = str(sender_id), str(receiver_id), str(config.GUILD_MASTER_ID)
    received = amount - commission
    async with transaction() as conn:
        debit = await conn.execute(
            "UPDATE finances SET points = points - ? WHERE user_id = ? AND points >= ?", (amount, s, amount))
        if debit.rowcount == 0:
            return False
        for uid in (r, t):
            await conn.execute("INSERT OR IGNORE INTO finances (user_id) VALUES (?)", (uid,))
        await conn.execute("UPDATE finances SET points = points + ? WHERE user_id = ?", (received, r))
        log_sql = "INSERT INTO finance_logs (date, user_id, action, amount, officer_id) VALUES (?, ?, ?, ?, ?)"
        await conn.execute(log_sql, (date, s, f"TRANSFER_OUT_to_{receiver_name}", amount, r))
        await conn.execute(log_sql, (date, r, f"TRANSFER_IN_from_{sender_name}", received, s))
        if commission > 0:
            await conn.execute("UPDATE finances SET points = points + ? WHERE user_id = ?", (commission, t))
            await conn.execute(log_sql, (date, t, f"GUILD_TAX_{sender_name}_to_{receiver_name}", commission, "SYSTEM"))
    return True


async def get_guild_balance() -> int:
    """Balance of the guild treasury (the guild master's finance row)."""
    return await get_balance(config.GUILD_MASTER_ID)


async def get_players_total() -> int:
    """Sum of all player balances, treasury excluded."""
    row = await execute("SELECT COALESCE(SUM(points), 0) FROM finances WHERE user_id != ?",
                        (str(config.GUILD_MASTER_ID),), fetch="one")
    return row[0]
