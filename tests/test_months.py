from datetime import datetime, timezone

import pytest

import config
import months


@pytest.mark.parametrize("text, expected", [
    ("09.2026", (2026, 9)),
    ("9.2026", (2026, 9)),
    ("09/2026", (2026, 9)),
    ("2026-09", (2026, 9)),
    (" 12.2025 ", (2025, 12)),
])
def test_parse_month_arg_accepts_supported_formats(text, expected):
    assert months.parse_month_arg(text) == expected


@pytest.mark.parametrize("text", ["13.2026", "00.2026", "09.1999", "sept 2026", "2026.09", ""])
def test_parse_month_arg_rejects_invalid_input(text):
    assert months.parse_month_arg(text) is None


def test_month_navigation_wraps_around_the_year():
    assert months.prev_month(2026, 1) == (2025, 12)
    assert months.next_month(2026, 12) == (2027, 1)
    assert months.parse_month_key(months.month_key(2026, 3)) == (2026, 3)
    assert months.month_label(2026, 3) == "03.2026"


def test_month_window_uses_the_bot_timezone():
    start, end = months.month_window(2026, 9)
    offset = config.TZ.utcoffset(None)
    assert start == datetime(2026, 9, 1, tzinfo=timezone.utc) - offset
    assert end == datetime(2026, 10, 1, tzinfo=timezone.utc) - offset


def test_event_post_needs_enough_tags(channels):
    (_, _), (cid, ch) = channels
    needed = ch.get("min_party", config.MIN_PARTY_SIZE)
    tags = " ".join(f"<@{100 + i}>" for i in range(needed))
    assert months.qualify_content(f"Сбор {tags}", cid) == [100 + i for i in range(needed)]
    fewer = " ".join(f"<@{100 + i}>" for i in range(needed - 1))
    assert months.qualify_content(f"Сбор {fewer}", cid) is None


def test_typed_nicknames_count_for_the_quorum_but_get_no_points(channels):
    (_, _), (cid, ch) = channels
    needed = ch.get("min_party", config.MIN_PARTY_SIZE)
    typed = " ".join(f"@player{i}" for i in range(needed - 1))
    assert months.qualify_content(f"{typed} <@555>", cid) == [555]


def test_everyone_and_duplicates_are_ignored(channels):
    (cid, _), _ = channels  # min_party = 1 in the example configuration
    assert months.qualify_content("@everyone @here", cid) is None
    assert months.qualify_content("<@7> <@!7> <@8>", cid) == [7, 8]
