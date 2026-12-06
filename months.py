"""
Month boundaries and recalculation of activity points.

Used by the scanner (window of the current month), by month closing
(cogs/month_cycle.py) and by the !пересчет command.

Core idea of the recalculation: the activity of any month can be rebuilt
FROM SCRATCH out of the Discord channel history and compared with what is
stored in the database (main or archive). The result is an exact diff: which
event posts were added, changed (players tagged later), deleted, and how
every player's points changed.
"""

import asyncio
import calendar
import logging
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone

import discord

import config
import database as db
from utils import calculate_min_points, get_now, get_role_str

log = logging.getLogger(__name__)

# Serialises EVERYTHING that reads channel history and writes points: automatic
# and manual scans, month closing, recalculation. Without it a recalculation
# could overwrite the result of a scan running at the same time.
# Not re-entrant: inside `async with scan_lock` call only the *_unlocked functions.
scan_lock = asyncio.Lock()

BACKUPS_TO_KEEP = 60
# Automatic recalculation is blocked if the points total drops by more than this.
MAX_AUTO_DROP = 0.20

TAG_RE = re.compile(r"@\S+")
MENTION_RE = re.compile(r"<@!?(\d+)>")


def backup_dir() -> str:
    return os.path.join(config.ARCHIVE_DIR, "backups")


def activity_cols() -> list[tuple[str, int]]:
    return [(ch["name"], ch["points"]) for ch in config.CHANNELS_CONFIG.values()]


# === Months ===================================================================

def month_key(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def parse_month_key(key: str) -> tuple[int, int]:
    y, m = key.split("-")
    return int(y), int(m)


def current_month() -> tuple[int, int]:
    now = get_now()
    return now.year, now.month


def prev_month(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def month_label(year: int, month: int) -> str:
    return f"{month:02d}.{year}"


def month_window(year: int, month: int) -> tuple[datetime, datetime]:
    """Month boundaries in the bot's timezone, returned in UTC: [start, end)."""
    ny, nm = next_month(year, month)
    start = datetime(year, month, 1, tzinfo=config.TZ)
    end = datetime(ny, nm, 1, tzinfo=config.TZ)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def parse_month_arg(text: str) -> tuple[int, int] | None:
    """'09.2026', '9.2026', '09/2026', '2026-09' -> (2026, 9); anything else -> None."""
    text = text.strip()
    m = re.fullmatch(r"(\d{1,2})[./](\d{4})", text)
    if m:
        month, year = int(m.group(1)), int(m.group(2))
    else:
        m = re.fullmatch(r"(\d{4})-(\d{1,2})", text)
        if not m:
            return None
        year, month = int(m.group(1)), int(m.group(2))
    if not (1 <= month <= 12 and 2020 <= year <= 2100):
        return None
    return year, month


def archive_paths(year: int, month: int) -> dict:
    y, m = f"{year:04d}", f"{month:02d}"
    base = config.ARCHIVE_DIR
    return {
        "draft_db": f"{base}/BD_guild_stats_{y}_{m}_draft.db",
        "full_xl": f"{base}/BD_guild_stats_{y}_{m}.xlsx",
        "clean_xl": f"{base}/Guild_Stats_{y}_{m}.xlsx",
        "summary_xl": f"{base}/Summary_Stats_{y}_{m}.xlsx",
    }


# === Which post counts as an event (one rule for scanner and recalculation) ==============

def min_party(channel_id) -> int:
    """Tags required for an event post in this channel."""
    return config.CHANNELS_CONFIG.get(int(channel_id), {}).get("min_party", config.MIN_PARTY_SIZE)


def qualify_content(content: str, channel_id) -> list[int] | None:
    """
    If the text is a countable event post, return the IDs of the really
    mentioned players (<@id>, no duplicates), otherwise None.
    The quorum is checked on TEXT tags "@something" (people sometimes type a
    nickname by hand), but points go only to real mentions.
    """
    clean = content.replace("@everyone", "").replace("@here", "")
    if len(TAG_RE.findall(clean)) < min_party(channel_id):
        return None
    ids, seen = [], set()
    for raw in MENTION_RE.findall(content):
        if raw not in seen:
            seen.add(raw)
            ids.append(int(raw))
    return ids


def qualify_message(msg: discord.Message) -> list[int] | None:
    return qualify_content(msg.content, msg.channel.id)


@dataclass
class CollectedMessage:
    msg_id: str
    channel_id: int
    col: str
    author_id: int
    author_name: str
    mention_ids: list
    created_at: datetime


@dataclass
class CollectedMonth:
    year: int
    month: int
    qualified: dict = field(default_factory=dict)       # msg_id -> CollectedMessage
    seen_ids: set = field(default_factory=set)          # every message read (events or not)
    errors: dict = field(default_factory=dict)          # channel label -> error text
    failed_channels: set = field(default_factory=set)   # channels that could not be read completely


async def collect_month(guild: discord.Guild, year: int, month: int) -> CollectedMonth:
    """
    Read the complete history of all activity channels for one month.
    Runs WITHOUT db_lock: reading Discord can take minutes and all buttons
    must keep working meanwhile.
    """
    start, end = month_window(year, month)
    result = CollectedMonth(year, month)
    for cid, ch in config.CHANNELS_CONFIG.items():
        chan = guild.get_channel(cid)
        if chan is None:
            result.errors[ch["label"]] = "канал не найден (удалён или бот его не видит)"
            result.failed_channels.add(cid)
            continue
        # A channel is accepted only as a whole: if reading fails midway its
        # partial data is dropped and its old data is kept.
        seen, qualified = set(), {}
        try:
            async for msg in chan.history(after=start, before=end, limit=None, oldest_first=True):
                seen.add(str(msg.id))
                ids = qualify_message(msg)
                if ids is not None:
                    qualified[str(msg.id)] = CollectedMessage(
                        msg_id=str(msg.id), channel_id=cid, col=ch["name"],
                        author_id=msg.author.id, author_name=msg.author.display_name,
                        mention_ids=ids, created_at=msg.created_at)
        except discord.HTTPException as e:
            result.errors[ch["label"]] = f"{type(e).__name__}: {e}"
            result.failed_channels.add(cid)
        else:
            result.seen_ids |= seen
            result.qualified.update(qualified)
        await asyncio.sleep(0.5)
    return result


def snapshot_roster(guild: discord.Guild) -> dict:
    """Plain-data snapshot of the server members (safe to use from a worker thread)."""
    roster = {}
    for m in guild.members:
        if m.bot:
            continue
        joined = m.joined_at.astimezone(config.TZ).strftime("%Y-%m-%d") if m.joined_at else get_now().strftime("%Y-%m-%d")
        roster[str(m.id)] = {"name": m.display_name, "join": joined, "role": get_role_str(m)}
    return roster


# === Recalculation ===================================================================

@dataclass
class RecalcResult:
    year: int
    month: int
    db_path: str
    current: bool
    applied: bool = False
    created: bool = False
    blocked: str = ""
    errors: dict = field(default_factory=dict)
    old_total: int = 0
    new_total: int = 0
    old_msgs: int = 0
    new_msgs: int = 0
    deferred: int = 0
    added_msgs: list = field(default_factory=list)        # [(msg_id, channel_id, n_participants)]
    changed_msgs: list = field(default_factory=list)      # [(msg_id, channel_id, [+uid], [-uid])]
    deleted_msgs: list = field(default_factory=list)      # [(msg_id, channel_id)] – gone from Discord
    unqualified_msgs: list = field(default_factory=list)  # [(msg_id, channel_id)] – no longer an event
    user_changes: list = field(default_factory=list)      # [(uid, name, old, new)]
    names: dict = field(default_factory=dict)
    backup_path: str = ""
    has_changes: bool = False
    preserved_msgs: int = 0   # events of unreadable channels kept unchanged
    all_failed: bool = False  # no channel could be read – writing is forbidden

    @property
    def label(self) -> str:
        return month_label(self.year, self.month)


def _prune_backups():
    try:
        files = sorted((os.path.join(backup_dir(), f) for f in os.listdir(backup_dir()) if f.endswith(".db")),
                       key=os.path.getmtime)
        for f in files[:-BACKUPS_TO_KEEP]:
            os.remove(f)
    except OSError:
        pass


def rebuild_month(db_path: str, collected: CollectedMonth, roster: dict, *, current: bool,
                  fresh_cutoff: datetime | None = None, apply: bool = False, force: bool = False) -> RecalcResult:
    """
    Rebuild the statistics of one month in ``db_path`` from the collected history.
    BLOCKING – run it with ``database.run_locked``.

    Rules (identical to the scanner):
      * every tagged player gets the channel's points and +1 in its column;
      * the author of the post gets leads + 1 (leading earns no points);
      * a mention counts if the player is on the server now or is already
        listed in this month (players who left keep their past points).
    Points beyond the formula (manual !добавить / !отнять) are preserved:
        bonus = old current_points - sum(old columns x points).
    Posts deleted from Discord, or no longer valid, lose their points.
    fresh_cutoff: posts newer than this and not yet processed by the scanner
    are skipped – the regular scan will count them.
    """
    y, m = collected.year, collected.month
    res = RecalcResult(y, m, db_path, current)
    res.errors = dict(collected.errors)
    gid = str(config.GUILD_ID)
    cols = activity_cols()
    exists = os.path.exists(db_path)

    # --- old state ---
    old_members, old_att, old_processed = {}, [], set()
    if exists:
        with db.open_sync(db_path, rows=True) as conn:
            old_members = {r["user_id"]: dict(r) for r in conn.execute("SELECT * FROM members")}
            old_att = [dict(r) for r in conn.execute(
                "SELECT user_id, message_id, channel_id, event_type, is_lead FROM attendance_logs")]
            old_processed = {r[0] for r in conn.execute("SELECT msg_id FROM processed_msgs")}

    old_pairs = {(r["user_id"], r["message_id"]) for r in old_att}
    old_msg_channel = {r["message_id"]: r["channel_id"] for r in old_att}
    old_parts = defaultdict(set)
    for r in old_att:
        if not r["is_lead"]:
            old_parts[r["message_id"]].add(r["user_id"])

    # --- which events are included ---
    included = {}
    for mid, cm in collected.qualified.items():
        if fresh_cutoff and cm.created_at > fresh_cutoff and mid not in old_processed:
            res.deferred += 1
            continue
        included[mid] = cm

    known = set(roster) | set(old_members)

    # --- new state (exactly like the scanner) ---
    counts = defaultdict(lambda: defaultdict(int))
    leads = defaultdict(int)
    new_att, pairs, new_parts, author_names = [], set(), {}, {}
    for mid, cm in sorted(included.items(), key=lambda kv: int(kv[0])):
        ch = str(cm.channel_id)
        parts = set()
        for uid_int in cm.mention_ids:
            uid = str(uid_int)
            if uid not in known:
                continue
            counts[uid][cm.col] += 1
            parts.add(uid)
            if (uid, mid) not in pairs:
                pairs.add((uid, mid))
                new_att.append((uid, mid, gid, ch, cm.col, 0))
        author = str(cm.author_id)
        leads[author] += 1
        author_names.setdefault(author, cm.author_name)
        if (author, mid) not in pairs:
            pairs.add((author, mid))
            new_att.append((author, mid, gid, ch, cm.col, 1))
        new_parts[mid] = parts

    # --- channels that could not be read (or no longer exist): keep their old data ---
    failed = {str(c) for c in collected.failed_channels}
    active = {str(c) for c in config.CHANNELS_CONFIG}
    preserved = {mid for mid, ch in old_msg_channel.items() if str(ch) in failed or str(ch) not in active}
    for r in old_att:
        if r["message_id"] not in preserved:
            continue
        uid, mid = r["user_id"], r["message_id"]
        if not r["is_lead"]:
            counts[uid][r["event_type"]] += 1
        if (uid, mid) not in pairs:
            pairs.add((uid, mid))
            new_att.append((uid, mid, gid, str(r["channel_id"]), r["event_type"], r["is_lead"]))
    res.preserved_msgs = len(preserved)
    if preserved:
        # Not every event has an is_lead row (an author may have tagged himself),
        # so carry over the difference: old leads - leads found in readable channels.
        lead_row_author = {r["message_id"]: r["user_id"] for r in old_att if r["is_lead"]}
        readable_leads = defaultdict(int)
        for mid in set(old_msg_channel) - preserved:
            cm = collected.qualified.get(mid)
            author = str(cm.author_id) if cm else lead_row_author.get(mid)
            if author:
                readable_leads[author] += 1
        extras = {uid: (old.get("leads") or 0) - readable_leads[uid] for uid, old in old_members.items()}
        extras = {uid: n for uid, n in extras.items() if n > 0}
        if sum(extras.values()) > len(preserved):
            # Inconsistent old data – carry over only explicit lead rows.
            extras = defaultdict(int)
            for r in old_att:
                if r["is_lead"] and r["message_id"] in preserved:
                    extras[r["user_id"]] += 1
        for uid, n in extras.items():
            leads[uid] += n

    # --- diff of event posts ---
    old_msg_ids = set(old_msg_channel) - preserved
    for mid in sorted(set(included) - old_msg_ids, key=int):
        res.added_msgs.append((mid, included[mid].channel_id, len(new_parts[mid])))
    for mid in sorted(old_msg_ids - set(included), key=int):
        target = res.deleted_msgs if mid not in collected.seen_ids else res.unqualified_msgs
        target.append((mid, old_msg_channel[mid]))
    for mid in sorted(set(included) & old_msg_ids, key=int):
        plus, minus = new_parts[mid] - old_parts[mid], old_parts[mid] - new_parts[mid]
        if plus or minus:
            res.changed_msgs.append((mid, included[mid].channel_id, sorted(plus), sorted(minus)))
    res.old_msgs, res.new_msgs = len(old_msg_ids), len(included)

    # --- new member rows ---
    target_date = get_now() if current else datetime(y, m, 1, tzinfo=config.TZ)
    month_end = f"{y:04d}-{m:02d}-{calendar.monthrange(y, m)[1]:02d}"
    today = get_now().strftime("%Y-%m-%d")

    all_uids = set(old_members) | set(counts) | set(leads)
    if not exists:
        # No archive yet: the report lists everyone who was on the server by month end.
        all_uids |= {uid for uid, info in roster.items() if info["join"] <= month_end}

    rows, rows_differ = {}, False
    for uid in all_uids:
        old = old_members.get(uid)
        info = roster.get(uid)
        old_calc = sum((old.get(c) or 0) * p for c, p in cols) if old else 0
        old_cur = (old.get("current_points") or 0) if old else 0
        bonus = old_cur - old_calc
        new_cur = sum(counts[uid][c] * p for c, p in cols) + bonus

        if old:
            use_live = current and info is not None
            name = info["name"] if use_live else old.get("nickname")
            role = info["role"] if use_live else old.get("role")
            join = old.get("join_date") or (info["join"] if info else today)
        else:
            name = info["name"] if info else author_names.get(uid, uid)
            role = info["role"] if info else "LEFT_SERVER"
            join = info["join"] if info else today

        row = {"nickname": name, "role": role, "join_date": join, "current_points": new_cur,
               "min_points": calculate_min_points(join, role, target_date), "leads": leads[uid]}
        for c, _ in cols:
            row[c] = counts[uid][c]
        rows[uid] = row
        res.names[uid] = name or uid

        text_keys = ("nickname", "role", "join_date")
        if old is None or any((old.get(k) != v) if k in text_keys else ((old.get(k) or 0) != v)
                              for k, v in row.items()):
            rows_differ = True
        if new_cur != old_cur:
            res.user_changes.append((uid, name or uid, old_cur, new_cur))

    res.old_total = sum((r.get("current_points") or 0) for r in old_members.values())
    res.new_total = sum(r["current_points"] for r in rows.values())
    res.user_changes.sort(key=lambda t: t[3] - t[2], reverse=True)
    res.has_changes = bool(res.added_msgs or res.changed_msgs or res.deleted_msgs
                           or res.unqualified_msgs or res.user_changes)

    # --- safety guards ---
    # Unreadable channels do NOT block writing: their data was carried over.
    res.all_failed = bool(config.CHANNELS_CONFIG) and len(collected.failed_channels) >= len(config.CHANNELS_CONFIG)
    if res.all_failed:
        res.blocked = "не удалось прочитать ни один канал"
    elif res.old_msgs > 0 and res.new_msgs == 0:
        res.blocked = "в Discord не найдено ни одного сбора, а в базе они есть"
    elif res.old_total > 0 and res.new_total < res.old_total * (1 - MAX_AUTO_DROP):
        drop = 100 * (res.old_total - res.new_total) / res.old_total
        res.blocked = f"сумма очков падает на {drop:.0f}% ({res.old_total} → {res.new_total})"

    can_write = not res.all_failed and (not res.blocked or force)
    if not (apply and can_write and (rows_differ or pairs != old_pairs or not exists)):
        return res

    # --- write ---
    if exists:
        base = os.path.splitext(os.path.basename(db_path))[0]
        res.backup_path = os.path.join(backup_dir(), f"{base}_{get_now().strftime('%Y%m%d_%H%M%S')}.db")
        db.backup_db_sync(db_path, res.backup_path)
        _prune_backups()
    else:
        db.create_schema_sync(db_path)
        res.created = True

    with db.open_sync(db_path) as conn:
        db.add_missing_activity_columns(conn)
        col_names = ["nickname", "role", "join_date", "current_points", "min_points", "leads"] + [c for c, _ in cols]
        set_sql = ", ".join(f"[{c}] = ?" for c in col_names)
        ins_sql = (f"INSERT INTO members (user_id, {', '.join(f'[{c}]' for c in col_names)}) "
                   f"VALUES (?, {', '.join('?' for _ in col_names)})")
        for uid, row in rows.items():
            values = [row[c] for c in col_names]
            if uid in old_members:
                conn.execute(f"UPDATE members SET {set_sql} WHERE user_id = ?", (*values, uid))
            else:
                conn.execute(ins_sql, (uid, *values))
        conn.execute("DELETE FROM attendance_logs")
        conn.executemany(
            "INSERT OR IGNORE INTO attendance_logs (user_id, message_id, guild_id, channel_id, event_type, is_lead) "
            "VALUES (?, ?, ?, ?, ?, ?)", new_att)
        conn.execute("DELETE FROM processed_msgs")
        conn.executemany("INSERT OR IGNORE INTO processed_msgs (msg_id) VALUES (?)",
                         [(mid,) for mid in set(included) | preserved])
    res.applied = True
    return res


# === Reports ======================================================================

def _link(channel_id, msg_id) -> str:
    return f"https://discord.com/channels/{config.GUILD_ID}/{channel_id}/{msg_id}"


def _label(channel_id) -> str:
    return config.CHANNELS_CONFIG.get(int(channel_id), {}).get("label", str(channel_id))


def summary_lines(res: RecalcResult) -> list[str]:
    gained = sum(n - o for _, _, o, n in res.user_changes if n > o)
    lost = sum(o - n for _, _, o, n in res.user_changes if n < o)
    lines = [
        f"Сборов: {res.old_msgs} → {res.new_msgs}",
        f"Сумма очков: {res.old_total} → {res.new_total}",
        f"Новых сборов: {len(res.added_msgs)} | изменённых: {len(res.changed_msgs)} | "
        f"удалённых: {len(res.deleted_msgs)} | перестали быть сбором: {len(res.unqualified_msgs)}",
        f"Игроков с изменением очков: {len(res.user_changes)} (+{gained} / −{lost})",
    ]
    if res.errors:
        lines.append("⚠️ Не прочитаны: " + ", ".join(res.errors) + " — их данные оставлены как были")
    if res.preserved_msgs:
        lines.append(f"Сборов из непрочитанных/удалённых каналов сохранено без изменений: {res.preserved_msgs}")
    if res.deferred:
        lines.append(f"Свежих сборов (<24 ч) оставлено обычному скану: {res.deferred}")
    return lines


def format_report(res: RecalcResult) -> str:
    """Detailed text report (sent as a file attachment)."""
    def name(uid):
        return f"{res.names.get(uid, uid)} ({uid})"

    out = [f"ПЕРЕРАСЧЁТ ЗА {res.label}  —  {get_now().strftime('%d.%m.%Y %H:%M')}",
           f"База: {res.db_path}",
           "Статус: " + ("ПРИМЕНЁН" if res.applied else "только проверка (изменения не записаны)"), ""]
    if res.blocked:
        out += [f"⚠ АВТОПРИМЕНЕНИЕ ЗАБЛОКИРОВАНО: {res.blocked}", ""]
    for label, err in res.errors.items():
        out.append(f"⚠ Канал {label} не прочитан: {err}. Его сборы в базе оставлены без изменений.")
    if res.errors:
        out.append("")
    if res.backup_path:
        out += [f"Резервная копия до изменений: {res.backup_path}", ""]
    out += summary_lines(res) + [""]

    sections = [
        ("=== НОВЫЕ СБОРЫ (не были засчитаны) ===",
         [f"[{_label(ch)}] {_link(ch, mid)}  участников: {n}" for mid, ch, n in res.added_msgs]),
        ("=== УДАЛЁННЫЕ ИЗ DISCORD (очки убраны) ===",
         [f"[{_label(ch)}] {_link(ch, mid)}" for mid, ch in res.deleted_msgs]),
        ("=== БОЛЬШЕ НЕ СБОР (не хватает тегов, очки убраны) ===",
         [f"[{_label(ch)}] {_link(ch, mid)}" for mid, ch in res.unqualified_msgs]),
        ("=== ИЗМЕНЕНИЯ ОЧКОВ ИГРОКОВ (было → стало) ===",
         [f"{new - old:+5d}   {old:4d} → {new:4d}   {nm} ({uid})" for uid, nm, old, new in res.user_changes]),
    ]
    changed = []
    for mid, ch, plus, minus in res.changed_msgs:
        changed.append(f"[{_label(ch)}] {_link(ch, mid)}")
        if plus:
            changed.append("   + " + ", ".join(name(u) for u in plus))
        if minus:
            changed.append("   − " + ", ".join(name(u) for u in minus))
    sections.insert(1, ("=== ИЗМЕНЁННЫЕ СБОРЫ (участников дописали/убрали) ===", changed))

    for title, lines in sections:
        if lines:
            out += [title, *lines, ""]
    if not res.has_changes:
        out.append("Расхождений нет — база совпадает с Discord.")
    return "\n".join(out)
