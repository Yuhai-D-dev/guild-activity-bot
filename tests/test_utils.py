import sqlite3
from datetime import datetime

import discord
import pytest

import config
import database as db
from utils import (MemberInfo, calculate_min_points, chunk_text, member_statements, parse_request_description,
                   parse_request_fields, role_str_from_ids)

SEPT = datetime(2026, 9, 10, tzinfo=config.TZ)


# --- monthly norm ---

def test_regular_member_has_the_full_norm():
    assert calculate_min_points("2026-01-15", "MEMBER", SEPT) == config.BASE_PASS_MARK


@pytest.mark.parametrize("role", ["RENTOR", "RECRUITER"])
def test_roles_without_norm(role):
    assert calculate_min_points("2026-01-15", role, SEPT) == 0


def test_norm_is_proportional_when_joining_mid_month():
    # September has 30 days; joining on the 16th leaves 15 active days.
    assert calculate_min_points("2026-09-16", "MEMBER", SEPT) == int(config.BASE_PASS_MARK / 30 * 15)
    # Joining on the last day still requires at least one day.
    assert calculate_min_points("2026-09-30", "MEMBER", SEPT) == int(config.BASE_PASS_MARK / 30)


@pytest.mark.parametrize("join", [None, "", "15.09.2026", "garbage"])
def test_unknown_join_date_falls_back_to_the_full_norm(join):
    assert calculate_min_points(join, "MEMBER", SEPT) == config.BASE_PASS_MARK


# --- roles ---

def test_role_priority():
    assert role_str_from_ids([config.ROLE_MEMBER_ID, config.OFFICER_ROLE_ID]) == "OFFICER"
    assert role_str_from_ids([config.OFFICER_ROLE_ID, config.ROLE_RENTOR_ID]) == "RENTOR"
    assert role_str_from_ids([123]) == "OTHER"


# --- member statements ---

@pytest.fixture
def conn():
    connection = sqlite3.connect(":memory:")
    for stmt in db.schema_statements():
        connection.execute(stmt)
    yield connection
    connection.close()


def _apply(conn, stmts):
    for sql, params in stmts:
        conn.execute(sql, params)


def test_member_is_created_once_and_points_accumulate(conn, channels):
    (cid, ch), _ = channels
    info = MemberInfo("42", "Tester", "2026-01-01", "MEMBER")
    for msg_id in ("1001", "1002"):
        _apply(conn, member_statements(info, col_name=ch["name"], pts=ch["points"],
                                       attendance=(msg_id, config.GUILD_ID, cid)))
    row = conn.execute(f"SELECT current_points, [{ch['name']}], leads FROM members").fetchone()
    assert conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 1
    assert row == (2 * ch["points"], 2, 0)
    assert conn.execute("SELECT COUNT(*) FROM attendance_logs").fetchone()[0] == 2


def test_the_same_post_is_logged_only_once(conn, channels):
    (cid, ch), _ = channels
    info = MemberInfo("42", "Tester", "2026-01-01", "MEMBER")
    stmts = member_statements(info, col_name=ch["name"], is_lead=True, attendance=("1001", 1, cid))
    _apply(conn, stmts)
    _apply(conn, stmts)
    assert conn.execute("SELECT COUNT(*) FROM attendance_logs").fetchone()[0] == 1


def test_profile_update_keeps_points(conn):
    _apply(conn, member_statements(MemberInfo("42", "Old", "2026-01-01", "MEMBER"), add_points=7))
    _apply(conn, member_statements(MemberInfo("42", "New", "2026-01-01", "OFFICER")))
    assert conn.execute("SELECT nickname, role, current_points FROM members").fetchone() == ("New", "OFFICER", 7)


def test_unknown_column_is_rejected():
    # The column name goes into SQL, so it must come from the configuration only.
    with pytest.raises(ValueError):
        member_statements(MemberInfo("1", "x", "2026-01-01", "MEMBER"), col_name="pvp]; DROP TABLE members; --", pts=1)


# --- request embeds ---

def test_parse_request_fields():
    embed = discord.Embed()
    embed.add_field(name="Игрок", value="<@123456789>")
    embed.add_field(name="Сумма", value="**1,500,000** 💰")
    embed.add_field(name="ID запроса", value="`123_1700000000`")
    assert parse_request_fields(embed) == (123456789, 1_500_000, "123_1700000000")


def test_parse_request_fields_with_missing_data():
    embed = discord.Embed()
    embed.add_field(name="Игрок", value="<@1>")
    assert parse_request_fields(embed) is None
    assert parse_request_fields(None) is None


def test_parse_request_description():
    embed = discord.Embed(description="**Игрок:** <@!77>\n**Сумма:** 250,000 💰\n**ID запроса:** `77_1`")
    assert parse_request_description(embed) == (77, 250_000, "77_1")


# --- message splitting ---

def test_chunk_text_respects_the_limit_and_keeps_everything():
    text = "".join(f"line {i} " + "x" * (i % 50) + "\n" for i in range(300)) + "y" * 4500
    chunks = chunk_text(text, limit=1900)
    assert all(len(c) <= 1900 for c in chunks)
    assert "".join(chunks) == text
