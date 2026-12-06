import asyncio
import sqlite3

import config
import database as db


def test_init_creates_tables_treasury_and_month(tmp_db):
    with sqlite3.connect(tmp_db) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        treasury = conn.execute("SELECT points FROM finances WHERE user_id = ?", (str(config.GUILD_MASTER_ID),)).fetchone()
        month = conn.execute("SELECT value FROM bot_meta WHERE key = 'current_month'").fetchone()
    assert {"members", "attendance_logs", "processed_msgs", "finances", "finance_logs", "bot_meta"} <= tables
    assert treasury == (0,)
    assert month is not None


def test_init_adds_columns_for_new_activity_channels(tmp_db, monkeypatch):
    channels = dict(config.CHANNELS_CONFIG)
    channels[999] = {"name": "raid", "label": "РЕЙД", "points": 4}
    monkeypatch.setattr(config, "CHANNELS_CONFIG", channels)
    assert db.init_db_sync() == ["raid"]
    assert db.init_db_sync() == []  # idempotent


def test_backup_is_verified_and_complete(tmp_db, tmp_path):
    with sqlite3.connect(tmp_db) as conn:
        conn.executemany("INSERT INTO processed_msgs VALUES (?)", [(str(i),) for i in range(50)])
    counts = db.backup_db_sync(tmp_db, str(tmp_path / "copy" / "backup.db"))
    assert counts["processed_msgs"] == 50
    assert not (tmp_path / "copy" / "backup.db.tmp").exists()


def test_balance_can_never_go_negative(tmp_db):
    async def scenario():
        await db.add_points(1, 100)
        first = await db.spend_points(1, 80)
        second = await db.spend_points(1, 80)  # e.g. a double click
        return first, second, await db.get_balance(1)

    assert asyncio.run(scenario()) == (True, False, 20)


def test_concurrent_debits_are_serialised(tmp_db):
    async def scenario():
        await db.add_points(1, 100)
        results = await asyncio.gather(*(db.spend_points(1, 30) for _ in range(5)))
        return results.count(True), await db.get_balance(1)

    assert asyncio.run(scenario()) == (3, 10)


def test_transfer_moves_money_and_commission_atomically(tmp_db):
    async def scenario():
        await db.add_points("a", 1000)
        ok = await db.transfer_points("a", "b", 1000, 50, "2026-09-01 12:00", "alice", "bob")
        return ok, [await db.get_balance(u) for u in ("a", "b")], await db.get_guild_balance()

    ok, (alice, bob), treasury = asyncio.run(scenario())
    assert ok and (alice, bob, treasury) == (0, 950, 50)
    with sqlite3.connect(tmp_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM finance_logs").fetchone()[0] == 3


def test_failed_transfer_changes_nothing(tmp_db):
    async def scenario():
        await db.add_points("a", 10)
        ok = await db.transfer_points("a", "b", 1000, 50, "2026-09-01 12:00")
        return ok, await db.get_balance("a"), await db.get_balance("b"), await db.get_guild_balance()

    assert asyncio.run(scenario()) == (False, 10, 0, 0)
    with sqlite3.connect(tmp_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM finance_logs").fetchone()[0] == 0


def test_month_closure_journal(tmp_db):
    async def scenario():
        await db.set_closure("2026-09", status="done", closed_at="2026-10-01 00:05")
        await db.set_closure("2026-09", recheck_count=2)
        return await db.get_closure("2026-09")

    status, closed_at, _, rechecks, _ = asyncio.run(scenario())
    assert (status, closed_at, rechecks) == ("done", "2026-10-01 00:05", 2)
