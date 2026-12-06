import sqlite3

import openpyxl
import pytest

import config
import reports


@pytest.mark.parametrize("points, norm, status", [
    (45, 45, reports.STATUS_GREEN),
    (18, 45, reports.STATUS_YELLOW),   # 40 % of the norm
    (17, 45, reports.STATUS_RED),
    (0, 0, reports.STATUS_NONE),
])
def test_norm_status(points, norm, status):
    assert reports.norm_status(points, norm) == status


def _row(uid, nick, role, points, norm=45):
    return {"user_id": str(uid), "nickname": nick, "role": role, "current_points": points, "min_points": norm}


class Row(dict):
    """Mimics sqlite3.Row (keys() + item access)."""


def test_groups_are_ordered_and_sorted():
    users = [Row(r) for r in (
        _row(1, "red", "MEMBER", 5), _row(2, "green", "MEMBER", 50), _row(3, "yellow", "MEMBER", 20),
        _row(config.GUILD_MASTER_ID, "gm", "OFFICER", 0), _row(4, "officer", "OFFICER", 10))]
    groups = reports.group_users(users)
    assert [key for key, _, _ in groups] == ["GM", "OFFICER", "MEMBER"]
    members = [u["nickname"] for _, _, _, u in groups[2][2]]
    assert members == ["green", "yellow", "red"]


def test_clean_report_skips_players_who_left():
    users = [Row(_row(1, "stays", "MEMBER", 1)), Row(_row(2, "left", "MEMBER", 1))]
    groups = reports.group_users(users, present_ids={"1"})
    assert [u["nickname"] for _, _, _, u in groups[0][2]] == ["stays"]


def test_summary_excel_is_created(tmp_db, tmp_path):
    with sqlite3.connect(tmp_db) as conn:
        conn.execute("INSERT INTO members (user_id, nickname, role, current_points, min_points, join_date) "
                     "VALUES ('1', 'Alice', 'MEMBER', 50, 45, '2026-01-01')")
    out = reports.create_summary_excel(tmp_db, str(tmp_path / "summary.xlsx"))
    ws = openpyxl.load_workbook(out).active
    assert ws["A1"].value == "ID" and ws["B3"].value == "Alice"
    assert ws["D3"].value == "50/45"
