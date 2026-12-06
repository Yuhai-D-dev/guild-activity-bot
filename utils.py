"""Shared helpers: time, roles, monthly activity norm, member upserts, request parsing, scan logs."""

import calendar
import logging
import re
from dataclasses import dataclass
from datetime import datetime

import discord
from discord.ext import commands

import config

log = logging.getLogger(__name__)


def get_now() -> datetime:
    return datetime.now(config.TZ)


# === Permissions ===================================================================

def is_officer_member(member) -> bool:
    """Officer role or administrator permission. Never raises."""
    if not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.administrator:
        return True
    return any(role.id == config.OFFICER_ROLE_ID for role in member.roles)


def is_officer():
    """Command check: only officers (or administrators) may run the command."""
    async def predicate(ctx: commands.Context) -> bool:
        return ctx.guild is not None and is_officer_member(ctx.author)
    return commands.check(predicate)


# === Guild roles and the monthly norm ===================================================

def role_str_from_ids(role_ids) -> str:
    """Highest-priority guild role among ``role_ids``; "OTHER" if there is none."""
    ids = set(role_ids)
    priority = [
        ("RENTOR", config.ROLE_RENTOR_ID),
        ("OFFICER", config.OFFICER_ROLE_ID),
        ("RL", config.ROLE_RL_ID),
        ("RECRUITER", config.ROLE_RECRUITER_ID),
        ("PRIME", config.ROLE_PRIME_ID),
        ("MEMBER", config.ROLE_MEMBER_ID),
        ("VACATION", config.ROLE_VACATION_ID),
    ]
    for name, role_id in priority:
        if role_id in ids:
            return name
    return "OTHER"


def get_role_str(member) -> str:
    if not isinstance(member, discord.Member):
        return "OTHER"
    return role_str_from_ids(r.id for r in member.roles)


def calculate_min_points(join_date_str, role_str=None, target_date: datetime | None = None) -> int:
    """
    Monthly activity norm (min_points).
    * RENTOR and RECRUITER have no norm (0).
    * Someone who joined during the target month gets a norm proportional
      to the days left in that month.
    """
    if role_str in ("RENTOR", "RECRUITER"):
        return 0
    if not join_date_str:
        return config.BASE_PASS_MARK
    target_date = target_date or get_now()
    try:
        join_date = datetime.strptime(join_date_str, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return config.BASE_PASS_MARK

    if (join_date.year, join_date.month) == (target_date.year, target_date.month):
        days_in_month = calendar.monthrange(target_date.year, target_date.month)[1]
        days_active = max(1, days_in_month - join_date.day + 1)
        return int(config.BASE_PASS_MARK / days_in_month * days_active)
    return config.BASE_PASS_MARK


# === Member records =====================================================================
# The scanner, the month cycle and officer commands all write players the same
# way. The SQL is built once in member_statements(); the async and the sync
# wrappers only execute it, so the two code paths can never drift apart.

@dataclass(frozen=True)
class MemberInfo:
    user_id: str
    name: str
    join_date: str
    role: str


def member_info(member) -> MemberInfo:
    """Snapshot of a Discord member (or of a user who already left the server)."""
    today = get_now().strftime("%Y-%m-%d")
    if isinstance(member, discord.Member):
        joined = member.joined_at.astimezone(config.TZ).strftime("%Y-%m-%d") if member.joined_at else today
        return MemberInfo(str(member.id), member.display_name, joined, get_role_str(member))
    return MemberInfo(str(member.id), str(member), today, "LEFT_SERVER")


def member_statements(info: MemberInfo, *, col_name: str | None = None, pts: int = 0,
                      is_lead: bool = False, attendance: tuple | None = None,
                      add_points: int | None = None, override_points: int | None = None,
                      target_date: datetime | None = None) -> list[tuple[str, tuple]]:
    """
    SQL for one member update:
      1. create or refresh the members row (nickname, role, monthly norm);
      2. col_name + pts > 0  -> +pts activity points and +1 in the channel column;
         add_points / override_points -> manual officer corrections;
      3. is_lead -> leads + 1;
      4. attendance=(message_id, guild_id, channel_id) -> attendance log entry
         (the UNIQUE constraint prevents counting a post twice).
    """
    if col_name and col_name not in {ch["name"] for ch in config.CHANNELS_CONFIG.values()}:
        raise ValueError(f"unknown activity column: {col_name}")
    norm = calculate_min_points(info.join_date, info.role, target_date)
    stmts = [(
        "INSERT INTO members (user_id, nickname, join_date, role, min_points, current_points) "
        "VALUES (?, ?, ?, ?, ?, 0) "
        "ON CONFLICT(user_id) DO UPDATE SET nickname = excluded.nickname, role = excluded.role, "
        "min_points = excluded.min_points",
        (info.user_id, info.name, info.join_date, info.role, norm),
    )]
    if col_name and pts > 0:
        stmts.append((f"UPDATE members SET current_points = current_points + ?, [{col_name}] = [{col_name}] + 1 "
                       "WHERE user_id = ?", (pts, info.user_id)))
    elif override_points is not None:
        stmts.append(("UPDATE members SET current_points = ? WHERE user_id = ?", (override_points, info.user_id)))
    elif add_points is not None:
        stmts.append(("UPDATE members SET current_points = current_points + ? WHERE user_id = ?",
                      (add_points, info.user_id)))
    if is_lead:
        stmts.append(("UPDATE members SET leads = leads + 1 WHERE user_id = ?", (info.user_id,)))
    if attendance and col_name:
        message_id, guild_id, channel_id = (str(x) for x in attendance)
        stmts.append((
            "INSERT OR IGNORE INTO attendance_logs (user_id, message_id, guild_id, channel_id, event_type, is_lead) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (info.user_id, message_id, guild_id, channel_id, col_name, 1 if is_lead else 0),
        ))
    return stmts


async def update_member_async(conn, member, **kwargs):
    """Apply member_statements() on an open aiosqlite connection (caller commits)."""
    for sql, params in member_statements(member_info(member), **kwargs):
        await conn.execute(sql, params)


def update_member_sync(conn, member, **kwargs):
    """Apply member_statements() on an open sqlite3 connection (caller commits)."""
    for sql, params in member_statements(member_info(member), **kwargs):
        conn.execute(sql, params)


def attendance_of(msg: discord.Message) -> tuple:
    return msg.id, msg.guild.id, msg.channel.id


# === Request embeds (top-up, withdrawal, compensation) =============================================
# Persistent buttons keep no state in memory: after a restart the request data
# is read back from the embed the button is attached to.

_MENTION = re.compile(r"<@!?(\d+)>")
_NUMBER = re.compile(r"[\d,]+")
_CODE = re.compile(r"`([^`]+)`")


def parse_request_fields(embed: discord.Embed | None) -> tuple[int, int, str] | None:
    """(player_id, amount, request_id) from the fields "Игрок", "Сумма", "ID запроса"."""
    if not embed:
        return None
    fields = {f.name: f.value for f in embed.fields}
    m_uid = _MENTION.search(fields.get("Игрок", ""))
    m_amt = _NUMBER.search(fields.get("Сумма", "").replace("**", ""))
    m_rid = _CODE.search(fields.get("ID запроса", ""))
    if not (m_uid and m_amt and m_rid):
        return None
    return int(m_uid.group(1)), int(m_amt.group().replace(",", "")), m_rid.group(1)


def parse_request_description(embed: discord.Embed | None) -> tuple[int, int, str] | None:
    """(player_id, amount, request_id) from a description with **Игрок:**, **Сумма:**, **ID запроса:** lines."""
    if not embed or not embed.description:
        return None
    desc = embed.description
    m_uid = re.search(r"\*\*Игрок:\*\*\s*<@!?(\d+)>", desc)
    m_amt = re.search(r"\*\*Сумма:\*\*\s*([\d,]+)", desc)
    m_rid = re.search(r"\*\*ID запроса:\*\*\s*`([^`]+)`", desc)
    if not (m_uid and m_amt and m_rid):
        return None
    return int(m_uid.group(1)), int(m_amt.group(1).replace(",", "")), m_rid.group(1)


# === Scan log =====================================================================

def chunk_text(text: str, limit: int = 1900) -> list[str]:
    """Split text into Discord-sized messages, preferring line breaks."""
    chunks, current = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:  # a single overlong line is hard-split
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = ""
        current += line
    if current:
        chunks.append(current)
    return chunks


def format_scan_log(guild_id: int, scan_type: str, officer_name: str, results: list, now: datetime) -> str:
    """
    results: [{"channel_id": int, "channel_name": str, "found": int, "updated": int,
               "contents": [{"msg_id", "channel_id", "author_name", "participants": [...]}]}]
    """
    text = f"{now.strftime('[%d.%m.%Y] [%H:%M]')} Запуск сканирования - {scan_type}\nОфицер: {officer_name}\n\n"
    for result in results:
        ch = config.CHANNELS_CONFIG.get(result.get("channel_id", 0), {})
        label = ch.get("label", result.get("channel_name", "???"))
        text += (f"✅ #{label} обновлен. Найдено: {result.get('found', 0)} контентов, "
                 f"обновлено {result.get('updated', 0)} участников\n")
        for content in result.get("contents", []):
            link = f"https://discord.com/channels/{guild_id}/{content.get('channel_id')}/{content.get('msg_id')}"
            text += f"{link} - {content.get('author_name', 'Неизвестно')}\n"
            people = content.get("participants", [])
            for i in range(0, len(people), 7):
                text += " " + " | ".join(people[i:i + 7]) + "\n"
        text += "\n"
    return text + "-" * 50


async def send_scan_log(guild: discord.Guild, scan_type: str, officer_name: str, results: list):
    """Post a scan summary to the bot log channel."""
    channel = guild.get_channel(config.BOT_LOGS_CHANNEL_ID)
    if channel is None:
        log.warning("Log channel %s not found – check channels.bot_logs in guild_config.json",
                    config.BOT_LOGS_CHANNEL_ID)
        return
    for part in chunk_text(format_scan_log(guild.id, scan_type, officer_name, results, get_now())):
        await channel.send(part)
