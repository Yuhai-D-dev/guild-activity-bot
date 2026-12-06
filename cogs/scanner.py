"""
Activity scanner: finds event posts in the activity channels and credits
every tagged player. Runs automatically at 02:00 and 06:00 (bot timezone)
and on demand from the officer panel or the !скан command.
"""

import asyncio
import logging
from datetime import datetime, time, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
import database as db
import months
from utils import attendance_of, get_role_str, is_officer, send_scan_log, update_member_async

log = logging.getLogger(__name__)


class ScannerCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.daily_scan_0200.start()
        self.daily_scan_0600.start()

    def cog_unload(self):
        self.daily_scan_0200.cancel()
        self.daily_scan_0600.cancel()

    # === Scanner core ===

    async def run_scan_logic(self, guild, channel_id: int, ignore_reactions: bool = False,
                             wait_hours: int = 24, collect_details: bool = False):
        """
        Scan one channel within the CURRENT month.
        The previous month must be closed first – otherwise events of the new
        month would land in the database of the old one.
        """
        empty = (0, 0, []) if collect_details else (0, 0)
        month_cog = self.bot.get_cog("MonthCycleCog")
        if month_cog is not None and not await month_cog.ensure_month_closed():
            log.warning("Scan postponed: the previous month is not closed yet (see !статус_месяцев)")
            return empty

        async with months.scan_lock:
            start, end = months.month_window(*months.current_month())
            found, updated, contents = await self.scan_channel_unlocked(
                guild, channel_id, start=start, end=end, ignore_reactions=ignore_reactions, wait_hours=wait_hours)
        return (found, updated, contents) if collect_details else (found, updated)

    async def scan_channel_unlocked(self, guild, channel_id: int, *, start: datetime, end: datetime,
                                    ignore_reactions: bool = False, wait_hours: int = 24,
                                    target_date: datetime | None = None):
        """
        Count new event posts of one channel within [start, end).
        The caller MUST hold months.scan_lock.

        * Which post counts is decided by months.qualify_message.
        * processed_msgs prevents counting a post twice.
        * wait_hours: a post is counted only once it is that old, so posts that
          are still being edited are not counted half-finished.
        * Discord history is read WITHOUT db_lock (slow); everything is
          written in one transaction at the end.
        """
        cfg = config.CHANNELS_CONFIG.get(channel_id)
        chan = guild.get_channel(channel_id)
        if not chan or not cfg:
            log.error("Activity channel %s not found", channel_id)
            return 0, 0, []

        now_utc = datetime.now(timezone.utc)
        processed_ids = {r[0] for r in await db.execute("SELECT msg_id FROM processed_msgs", fetch="all") or []}

        pending = []
        async for msg in chan.history(after=start, before=end, limit=None, oldest_first=True):
            if wait_hours > 0 and (now_utc - msg.created_at).total_seconds() / 3600 < wait_hours:
                continue
            if str(msg.id) in processed_ids:
                continue
            ids = months.qualify_message(msg)
            if ids is not None:
                pending.append((msg, ids))
        if not pending:
            return 0, 0, []

        if not ignore_reactions:
            for msg, _ in pending:
                try:
                    await msg.add_reaction("✅")
                except discord.HTTPException:
                    pass

        found, updated, contents = 0, 0, []
        async with db.transaction() as conn:
            for msg, ids in pending:
                cur = await conn.execute("INSERT OR IGNORE INTO processed_msgs VALUES (?)", (str(msg.id),))
                if cur.rowcount == 0:
                    continue  # already counted
                participants = []
                for tid in ids:
                    member = guild.get_member(tid)
                    if member:
                        await update_member_async(conn, member, col_name=cfg["name"], pts=cfg["points"],
                                                  attendance=attendance_of(msg), target_date=target_date)
                        updated += 1
                        participants.append(member.mention)
                # The author is counted as the event lead (no activity points for himself).
                await update_member_async(conn, msg.author, col_name=cfg["name"], is_lead=True,
                                          attendance=attendance_of(msg), target_date=target_date)
                updated += 1
                found += 1
                contents.append({"msg_id": str(msg.id), "channel_id": str(channel_id),
                                 "author_name": msg.author.display_name, "participants": participants})
        return found, updated, contents

    # === Manual deep scan (no 24 h delay, no reactions) ===

    @commands.hybrid_command(name="скан", description="Глубокий скан канала активности: имя или подпись (zvz, ПВП ...)")
    @app_commands.describe(канал="Имя или подпись канала из конфигурации, например zvz")
    @is_officer()
    async def deep_scan(self, ctx: commands.Context, канал: str):
        cid = config.find_activity_channel(канал)
        if cid is None:
            names = ", ".join(ch["name"] for ch in config.CHANNELS_CONFIG.values())
            return await ctx.send(f"❌ Канал `{канал}` не найден. Доступны: {names}")
        name = config.CHANNELS_CONFIG[cid]["name"]
        msg = await ctx.send(f"⚙️ Глубокий скан #{name}...")
        found, updated = await self.run_scan_logic(ctx.guild, cid, ignore_reactions=True, wait_hours=0)
        await msg.edit(content=f"✅ #{name} обновлен. Найдено контентов: {found} (обновлено {updated} участников)")

    # === Quick scan with log (officer panel buttons) ===

    async def quick_scan_with_log(self, itn: discord.Interaction, cid: int, wait_hours: int = 24):
        await itn.response.send_message("🔎 Сканирую и обновляю БД...", ephemeral=True)
        found, updated, contents = await self.run_scan_logic(
            itn.guild, cid, ignore_reactions=False, wait_hours=wait_hours, collect_details=True)
        cfg = config.CHANNELS_CONFIG.get(cid, {})
        await send_scan_log(itn.guild, "Ручной скан", itn.user.display_name, [{
            "channel_id": cid, "channel_name": cfg.get("name", "unknown"),
            "found": found, "updated": updated, "contents": contents}])
        await itn.edit_original_response(content=f"✅ Обновлено. Найдено сборов: {found} (обновлено {updated} участников)")

    async def scan_all(self, guild, scan_type: str, officer_name: str, pause: float = 2) -> list:
        """Scan every activity channel and post one combined log."""
        results = []
        for cid, cfg in config.CHANNELS_CONFIG.items():
            try:
                found, updated, contents = await self.run_scan_logic(guild, cid, wait_hours=24, collect_details=True)
            except Exception:
                log.exception("Scan of #%s failed", cfg["name"])
                found, updated, contents = 0, 0, []
            results.append({"channel_id": cid, "channel_name": cfg["name"],
                            "found": found, "updated": updated, "contents": contents})
            log.info("#%s: found %d, updated %d", cfg["name"], found, updated)
            await asyncio.sleep(pause)
        await send_scan_log(guild, scan_type, officer_name, results)
        return results

    # === Daily automatic scans ===

    async def _daily_scan(self, label: str):
        await self.bot.wait_until_ready()
        guild = self.bot.get_guild(config.GUILD_ID)
        if not guild:
            log.error("%s: guild %s not found", label, config.GUILD_ID)
            return
        log.info("Daily scan %s started", label)
        await self.scan_all(guild, f"Автоскан {label}", "Автоскан")

    @tasks.loop(time=time(hour=2, minute=0, tzinfo=config.TZ))
    async def daily_scan_0200(self):
        try:
            await self._daily_scan("02:00")
        except Exception:
            log.exception("daily_scan_0200 failed")

    @tasks.loop(time=time(hour=6, minute=0, tzinfo=config.TZ))
    async def daily_scan_0600(self):
        """Daily scan plus a recheck of the whole current month (catches posts edited after counting)."""
        try:
            await self._daily_scan("06:00")
            month_cog = self.bot.get_cog("MonthCycleCog")
            if month_cog is not None:
                await month_cog.auto_recheck(*months.current_month())
        except Exception:
            log.exception("daily_scan_0600 failed")

    @commands.hybrid_command(name="тест_автоскана", description="Вручную запустить автоскан всех каналов (как в 02:00)")
    @is_officer()
    async def test_daily_scan(self, ctx: commands.Context):
        await ctx.send("🔄 Запускаю скан всех каналов...")
        results = await self.scan_all(ctx.guild, "🧪 Тестовый скан", ctx.author.display_name)
        total = sum(r["found"] for r in results)
        await ctx.send(f"✅ Скан завершён: найдено {total} сборов. Подробности — в канале логов.")

    # === Automatic onboarding when a player receives the first guild role ===
    # We do not depend on the ID of a "guest" role: the trigger is the change
    # from "no tracked guild role" (OTHER) to any tracked role. Without this,
    # a new member appeared in the database only at the next scan, so the
    # monthly norm was not counted from the first day.

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if after.bot:
            return
        before_role, after_role = get_role_str(before), get_role_str(after)
        if before_role != "OTHER" or after_role == "OTHER":
            return
        async with db.transaction() as conn:
            await update_member_async(conn, after)
        log.info("Onboarded %s (%s) with role %s", after.display_name, after.id, after_role)
        log_channel = after.guild.get_channel(config.BOT_LOGS_CHANNEL_ID)
        if log_channel:
            try:
                await log_channel.send(f"🆕 **Новый участник в системе учёта:** {after.mention} ({after.display_name})\n"
                                       f"Роль: `{after_role}` | Добавлен в базу данных автоматически.")
            except discord.HTTPException:
                pass


async def setup(bot):
    await bot.add_cog(ScannerCog(bot))
