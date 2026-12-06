"""
Month recalculation: the statistics are rebuilt from (simulated) Discord
history and compared with the stored archive.
"""

import sqlite3
from datetime import datetime, timezone

import pytest

import months

YEAR, MONTH = 2026, 8
AUTHOR, ALICE, BOB = 900, 1, 2


@pytest.fixture
def setup(tmp_db, channels):
    (cid, ch), _ = channels
    path = months.archive_paths(YEAR, MONTH)["draft_db"]
    roster = {str(uid): {"name": name, "join": "2026-01-01", "role": "MEMBER"}
              for uid, name in ((AUTHOR, "Lead"), (ALICE, "Alice"), (BOB, "Bob"))}

    def history(*posts, failed=()):
        """posts: (message_id, [tagged user ids])"""
        collected = months.CollectedMonth(YEAR, MONTH)
        for msg_id, tagged in posts:
            collected.qualified[str(msg_id)] = months.CollectedMessage(
                msg_id=str(msg_id), channel_id=cid, col=ch["name"], author_id=AUTHOR, author_name="Lead",
                mention_ids=list(tagged), created_at=datetime(YEAR, MONTH, 5, tzinfo=timezone.utc))
            collected.seen_ids.add(str(msg_id))
        collected.failed_channels |= set(failed)
        return collected

    def rebuild(collected, **kwargs):
        kwargs.setdefault("apply", True)
        return months.rebuild_month(path, collected, roster, current=False, **kwargs)

    def points():
        with sqlite3.connect(path) as conn:
            return dict(conn.execute("SELECT CAST(user_id AS INTEGER), current_points FROM members"))

    return cid, ch, path, history, rebuild, points


def test_new_archive_is_created_from_history(setup):
    cid, ch, path, history, rebuild, points = setup
    res = rebuild(history((101, [ALICE, BOB]), (102, [ALICE])))
    assert res.applied and res.created
    assert points() == {AUTHOR: 0, ALICE: 2 * ch["points"], BOB: ch["points"]}
    assert len(res.added_msgs) == 2


def test_rebuilding_the_same_history_changes_nothing(setup):
    cid, ch, path, history, rebuild, points = setup
    collected = history((101, [ALICE, BOB]))
    rebuild(collected)
    res = rebuild(collected)
    assert not res.has_changes and not res.applied


def test_manual_bonus_survives_a_recalculation(setup):
    cid, ch, path, history, rebuild, points = setup
    rebuild(history((101, [ALICE])))
    with sqlite3.connect(path) as conn:  # an officer added 10 points by hand
        conn.execute("UPDATE members SET current_points = current_points + 10 WHERE user_id = ?", (str(ALICE),))
    rebuild(history((101, [ALICE]), (102, [ALICE])))
    assert points()[ALICE] == 2 * ch["points"] + 10


def test_player_tagged_later_is_credited(setup):
    cid, ch, path, history, rebuild, points = setup
    rebuild(history((101, [ALICE])))
    res = rebuild(history((101, [ALICE, BOB])))
    assert res.changed_msgs == [("101", cid, [str(BOB)], [])]
    assert points()[BOB] == ch["points"]


def test_deleted_post_loses_its_points(setup):
    cid, ch, path, history, rebuild, points = setup
    rebuild(history(*[(100 + i, [ALICE, BOB]) for i in range(10)]))
    res = rebuild(history(*[(100 + i, [ALICE, BOB]) for i in range(9)]))
    assert [mid for mid, _ in res.deleted_msgs] == ["109"]
    assert points()[ALICE] == 9 * ch["points"]
    assert res.backup_path  # the previous state was backed up first


def test_big_drop_is_blocked_unless_forced(setup):
    cid, ch, path, history, rebuild, points = setup
    rebuild(history(*[(100 + i, [ALICE, BOB]) for i in range(10)]))
    res = rebuild(history((100, [ALICE, BOB])))
    assert res.blocked and not res.applied
    assert points()[ALICE] == 10 * ch["points"]
    assert rebuild(history((100, [ALICE, BOB])), force=True).applied


def test_unreadable_channel_keeps_its_old_data(setup):
    cid, ch, path, history, rebuild, points = setup
    rebuild(history((101, [ALICE]), (102, [BOB])))
    res = rebuild(history(failed=[cid]))  # channel could not be read this time
    assert res.preserved_msgs == 2 and not res.has_changes
    assert points()[ALICE] == ch["points"]


def test_dry_run_does_not_write(setup):
    cid, ch, path, history, rebuild, points = setup
    rebuild(history((101, [ALICE])))
    res = rebuild(history((101, [ALICE]), (102, [ALICE])), apply=False)
    assert res.has_changes and not res.applied
    assert points()[ALICE] == ch["points"]


def test_report_lists_the_changes(setup):
    cid, ch, path, history, rebuild, points = setup
    res = rebuild(history((101, [ALICE])))
    report = months.format_report(res)
    assert "НОВЫЕ СБОРЫ" in report and "/101" in report
