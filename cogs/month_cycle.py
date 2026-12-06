"""
Month life cycle.

* month_watchdog (every 10 minutes and right after start): if the database
  still holds the previous month, close it – final scan -> snapshot ->
  recheck of the snapshot -> Excel -> reset of the main database. If the bot
  was offline at midnight, the month is closed at the next start instead of
  being lost.
* Automatic rechecks (applied automatically, with backup and safety guards):
  the previous month on the 1st and 3rd at 12:00; the current month every day
  after the 06:00 scan (called from ScannerCog).
* Commands: !пересчет, !закрыть_месяц, !статус_месяцев.
"""

import asyncio
import io
import logging
import os
import re
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
import database as db
import months
from reports import member_ids, update_archive_files
from utils import calculate_min_points, get_now, is_officer, is_officer_member, member_info

log = logging.getLogger(__name__)


def _report_file(res: months.RecalcResult) -> discord.File:
    data = months.format_report(res).encode("utf-8")
    return discord.File(io.BytesIO(data), filename=f"recalc_{res.year}_{res.month:02d}.txt")


def _result_embed(res: months.RecalcResult, title_prefix: str = "🔁 Перерасчёт") -> discord.Embed:
    if res.applied:
        status, color = "✅ Изменения применены", discord.Color.green()
    elif res.blocked:
        status, color = f"⚠️ Не применено: {res.blocked}", discord.Color.orange()
    elif not res.has_changes:
        status, color = "✅ Расхождений нет — база совпадает с Discord", discord.Color.blue()
    else:
        status, color = "🔎 Проверка: изменения НЕ записаны", discord.Color.gold()
    where = "основная БД (текущий месяц)" if res.current else os.path.basename(res.db_path)
    embed = discord.Embed(title=f"{title_prefix} за {res.label}",
                          description=status + "\n\n" + "\n".join(months.summary_lines(res)), color=color)
    embed.add_field(name="База", value=f"`{where}`" + (" (создана)" if res.created else ""), inline=False)
    if res.backup_path:
        embed.set_footer(text=f"Бэкап до изменений: {os.path.basename(res.backup_path)}")
    return embed


def _archive_stats(path: str) -> tuple[int, int, int]:
    """(players, points total, event posts) of a database file – for !статус_месяцев."""
    with db.open_sync(path) as conn:
        members_n, points = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(current_points), 0) FROM members").fetchone()
        msgs = conn.execute("SELECT COUNT(DISTINCT message_id) FROM attendance_logs").fetchone()[0]
    return members_n, points, msgs


def _reset_main_db_sync(rows: list[tuple], month_key: str):
    """Empty the main database for a new month in ONE transaction."""
    with db.open_sync(config.DB_NAME) as conn:
        conn.execute("DELETE FROM members")
        conn.execute("DELETE FROM processed_msgs")
        conn.execute("DELETE FROM attendance_logs")
        conn.executemany(
            "INSERT OR IGNORE INTO members (user_id, nickname, join_date, min_points, role) VALUES (?, ?, ?, ?, ?)",
            rows)
        conn.execute("INSERT OR REPLACE INTO bot_meta (key, value) VALUES ('current_month', ?)", (month_key,))


class RecalcApplyView(discord.ui.View):
    """Buttons under a dry-run result: apply / cancel (officers only)."""

    def __init__(self, cog: "MonthCycleCog", year: int, month: int, force: bool):
        super().__init__(timeout=900)
        self.cog, self.year, self.month, self.force = cog, year, month, force
        if force:
            self.apply_btn.label = "⚠️ Применить несмотря на предупреждение"
            self.apply_btn.style = discord.ButtonStyle.danger

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not is_officer_member(interaction.user):
            await interaction.response.send_message("❌ Только для офицеров.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="✅ Применить", style=discord.ButtonStyle.success)
    async def apply_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(content="⏳ Пересчитываю заново и применяю...", view=self)
        try:
            res = await self.cog.recalc(self.year, self.month, apply=True, force=self.force)
        except ValueError as e:
            return await interaction.edit_original_response(content=f"❌ {e}", view=None)
        except Exception as e:
            log.exception("Applying the recalculation failed")
            return await interaction.edit_original_response(content=f"❌ Ошибка: {e}", view=None)
        await interaction.edit_original_response(content=f"Применил: {interaction.user.mention}",
                                                 embed=_result_embed(res), view=None)
        await interaction.followup.send(file=_report_file(res))
        self.stop()

    @discord.ui.button(label="❌ Отмена", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Отменено, база не изменена.", view=None)
        self.stop()


class MonthCycleCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._close_failures: dict[str, int] = {}
        self.month_watchdog.start()

    def cog_unload(self):
        self.month_watchdog.cancel()

    def _guild(self):
        return self.bot.get_guild(config.GUILD_ID)

    async def _send(self, channel_id: int, content: str | None = None, **kwargs):
        guild = self._guild()
        channel = guild.get_channel(channel_id) if guild else None
        if not channel:
            log.warning("Channel %s not found. Message: %s", channel_id, content)
            return
        try:
            await channel.send(content, **kwargs)
        except discord.HTTPException as e:
            log.warning("Could not send to %s: %s", channel_id, e)

    # === Month state ===

    async def ensure_month_closed(self) -> bool:
        """
        Close every unclosed past month, in order.
        True = the main database holds the current month and scanning may continue.
        """
        now_key = months.month_key(*months.current_month())
        cur = await db.get_meta("current_month")
        for _ in range(24):
            if not cur or cur >= now_key:
                return True
            if not await self.close_month(*months.parse_month_key(cur)):
                return False
            cur = await db.get_meta("current_month")
        return False

    async def close_month(self, year: int, month: int, initiator: str = "автоматически") -> bool:
        """
        Close one month. Steps 1, 2 and 5 are mandatory: if any of them fails the
        main database is NOT reset and closing is retried at the next tick.
        """
        key, label = months.month_key(year, month), months.month_label(year, month)
        guild = self._guild()
        scanner = self.bot.get_cog("ScannerCog")
        if guild is None or scanner is None:
            log.error("close_month %s: guild=%s scanner=%s", label, guild, scanner)
            return False

        async with months.scan_lock:
            if await db.get_meta("current_month") != key:
                return True  # already closed concurrently

            log.info("Closing month %s (%s)", label, initiator)
            await db.set_closure(key, status="in_progress", note="старт")
            steps, warnings, recheck = [], [], None
            try:
                # 1. Final scan of the exact month window, without the 24 h delay
                start, end = months.month_window(year, month)
                target = datetime(year, month, 1, tzinfo=config.TZ)
                found_total = 0
                for cid, cfg in config.CHANNELS_CONFIG.items():
                    try:
                        found, _, _ = await scanner.scan_channel_unlocked(
                            guild, cid, start=start, end=end, wait_hours=0, target_date=target)
                        found_total += found
                    except discord.HTTPException as e:
                        warnings.append(f"финальный скан #{cfg['label']}: {e}")
                    await asyncio.sleep(1)
                steps.append(f"финальный скан: +{found_total} сборов")

                # 2. Snapshot of the main database -> archive (old archive backed up first)
                paths = months.archive_paths(year, month)
                if os.path.exists(paths["draft_db"]):
                    old_copy = os.path.join(months.backup_dir(), f"BD_guild_stats_{year}_{month:02d}_draft_before_close_"
                                                                 f"{get_now().strftime('%Y%m%d_%H%M%S')}.db")
                    await db.run_locked(db.backup_db_sync, paths["draft_db"], old_copy)
                counts = await db.backup_db(config.DB_NAME, paths["draft_db"])
                steps.append(f"архив: {counts['members']} игроков, {counts['processed_msgs']} сборов")
                await db.set_closure(key, note="; ".join(steps))

                # 3. Recheck the snapshot against Discord history (not fatal)
                try:
                    collected = await months.collect_month(guild, year, month)
                    recheck = await db.run_locked(months.rebuild_month, paths["draft_db"], collected,
                                                  months.snapshot_roster(guild), current=False, apply=True)
                    if recheck.blocked:
                        warnings.append(f"перепроверка не применена: {recheck.blocked}")
                    steps.append("перепроверка: " + ("исправлено" if recheck.applied else
                                                      "расхождений нет" if not recheck.has_changes else "не применена"))
                except Exception as e:
                    log.exception("Recheck while closing %s failed", label)
                    warnings.append(f"перепроверка: {e}")

                # 4. Excel (not fatal)
                try:
                    await asyncio.to_thread(update_archive_files, year, month, member_ids(guild))
                    steps.append("Excel создан")
                except Exception as e:
                    log.exception("Excel for %s failed", label)
                    warnings.append(f"Excel: {e}")

                # 5. Reset the main database + resync members + new current_month – one transaction
                synced = await self._reset_main_db(guild, *months.next_month(year, month))
                steps.append(f"основная БД очищена, участников: {synced}")

                await db.set_closure(key, status="done", closed_at=get_now().strftime("%Y-%m-%d %H:%M"),
                                     recheck_count=0, note="; ".join(steps + warnings))
            except Exception as e:
                log.exception("Closing month %s failed", label)
                await db.set_closure(key, status="error", note=f"{type(e).__name__}: {e}")
                fails = self._close_failures.get(key, 0) + 1
                self._close_failures[key] = fails
                if fails == 1 or fails % 6 == 0:
                    await self._send(config.BOT_LOGS_CHANNEL_ID,
                                     f"❌ **Закрытие месяца {label} не удалось** (попытка {fails}): `{e}`\n"
                                     f"Основная БД НЕ очищена, повтор через 10 минут. Статус: `!статус_месяцев`")
                return False

        self._close_failures.pop(key, None)
        text = (f"📅 **Месяц {label} закрыт** ({initiator})\n"
                + "\n".join(f"• {s}" for s in steps)
                + ("\n⚠️ " + "\n⚠️ ".join(warnings) if warnings else "")
                + f"\nСкачать отчёты: `!бд {label}`")
        log.info("Month %s closed: %s", label, "; ".join(steps + warnings))
        await self._send(config.REPORT_CHANNEL_ID, text)
        if recheck is not None and recheck.has_changes:
            await self._send(config.BOT_LOGS_CHANNEL_ID, text,
                             embed=_result_embed(recheck, "🔁 Перепроверка при закрытии"), file=_report_file(recheck))
        else:
            await self._send(config.BOT_LOGS_CHANNEL_ID, text)
        return True

    async def _reset_main_db(self, guild: discord.Guild, year: int, month: int) -> int:
        target = datetime(year, month, 1, tzinfo=config.TZ)
        rows = []
        for member in guild.members:
            if member.bot:
                continue
            info = member_info(member)
            rows.append((info.user_id, info.name, info.join_date,
                         calculate_min_points(info.join_date, info.role, target), info.role))
        await db.run_locked(_reset_main_db_sync, rows, months.month_key(year, month))
        return len(rows)

    # === Recalculation ===

    async def recalc(self, year: int, month: int, *, apply: bool, force: bool = False) -> months.RecalcResult:
        """Recalculate a month from Discord history. ValueError = message for the user."""
        guild = self._guild()
        if guild is None:
            raise ValueError("Сервер не найден.")
        key = months.month_key(year, month)
        now_key = months.month_key(*months.current_month())
        meta = await db.get_meta("current_month")
        if key > now_key:
            raise ValueError("Этот месяц ещё не наступил.")
        is_current = key == meta
        if key == now_key and not is_current:
            raise ValueError("Прошлый месяц ещё не закрыт — дождитесь автозакрытия или выполните `!закрыть_месяц`.")
        if meta and key > meta:
            raise ValueError(f"В базе сейчас месяц {meta}, а {key} ещё не начат.")

        async with months.scan_lock:
            collected = await months.collect_month(guild, year, month)
            roster = months.snapshot_roster(guild)
            if is_current:
                path, cutoff = config.DB_NAME, datetime.now(timezone.utc) - timedelta(hours=24)
            else:
                path, cutoff = months.archive_paths(year, month)["draft_db"], None
            res = await db.run_locked(months.rebuild_month, path, collected, roster,
                                      current=is_current, fresh_cutoff=cutoff, apply=apply, force=force)

        if res.applied and not is_current:
            try:
                await asyncio.to_thread(update_archive_files, year, month, member_ids(guild))
            except Exception as e:
                log.exception("Excel for %s was not rebuilt", res.label)
                await self._send(config.BOT_LOGS_CHANNEL_ID, f"⚠️ Excel за {res.label} не пересоздан: `{e}`")
        return res

    async def auto_recheck(self, year: int, month: int, reason: str = "ежедневная перепроверка"):
        """Automatic recheck with auto-apply. Reports to the log channel only if there is something to say."""
        label = months.month_label(year, month)
        try:
            res = await self.recalc(year, month, apply=True)
        except ValueError as e:
            log.info("Recheck of %s skipped: %s", label, e)
            return None
        except Exception as e:
            log.exception("Recheck of %s failed", label)
            await self._send(config.BOT_LOGS_CHANNEL_ID, f"❌ Перепроверка {label} ({reason}) упала: `{e}`")
            return None

        log.info("Recheck %s (%s): %s", label, reason, " | ".join(months.summary_lines(res)))
        if res.has_changes or res.blocked:
            view = RecalcApplyView(self, year, month, force=True) if (res.blocked and not res.all_failed) else None
            await self._send(config.BOT_LOGS_CHANNEL_ID, f"🔁 Авто-перепроверка: {reason}",
                             embed=_result_embed(res, "🔁 Авто-перепроверка"), file=_report_file(res), view=view)
        return res

    async def _scheduled_prev_rechecks(self):
        """The previous month is rechecked on the 1st and the 3rd after 12:00 (caught up after downtime)."""
        now = get_now()
        cy, cm = months.current_month()
        py, pm = months.prev_month(cy, cm)
        key = months.month_key(py, pm)
        row = await db.get_closure(key)
        if not row or row[0] != "done":
            return  # closed by an older version – manual !пересчет only
        checkpoints = [datetime(cy, cm, 1, 12, 0, tzinfo=config.TZ), datetime(cy, cm, 3, 12, 0, tzinfo=config.TZ)]
        due = sum(now >= c for c in checkpoints)
        if (row[3] or 0) >= due:
            return
        await self.auto_recheck(py, pm, reason=f"плановая перепроверка прошлого месяца №{due}")
        await db.set_closure(key, recheck_count=due, last_recheck_at=get_now().strftime("%Y-%m-%d %H:%M"))

    @tasks.loop(minutes=10)
    async def month_watchdog(self):
        try:
            if await self.ensure_month_closed():
                await self._scheduled_prev_rechecks()
        except Exception:
            log.exception("month_watchdog failed")

    @month_watchdog.before_loop
    async def before_watchdog(self):
        await self.bot.wait_until_ready()

    # === Commands ===

    @commands.hybrid_command(
        name="пересчет", aliases=["пересчёт", "перерасчет", "перерасчёт"],
        description="Пересчитать очки за месяц(ы) по истории Discord: ММ.ГГГГ [ММ.ГГГГ ...] [применить]")
    @app_commands.describe(аргументы="Например: 09.2026 08.2026 — проверка; добавьте 'применить', чтобы записать сразу")
    @is_officer()
    async def recalc_cmd(self, ctx: commands.Context, *, аргументы: str):
        tokens = аргументы.replace(",", " ").split()
        apply_words = ("применить", "apply")
        apply = any(t.lower() in apply_words for t in tokens)
        targets, bad = [], []
        for t in tokens:
            if t.lower() in apply_words:
                continue
            parsed = months.parse_month_arg(t)
            if parsed is None:
                bad.append(t)
            elif parsed not in targets:
                targets.append(parsed)
        if bad or not targets:
            return await ctx.send(
                "❌ Формат: `!пересчет ММ.ГГГГ [ММ.ГГГГ ...] [применить]`\n"
                "Примеры: `!пересчет 09.2026` (проверка с кнопкой «Применить»), "
                "`!пересчет 08.2026 09.2026 применить`" + (f"\nНе понял: {', '.join(bad)}" if bad else ""))
        if len(targets) > 12:
            return await ctx.send("❌ Не больше 12 месяцев за раз.")

        await ctx.defer()
        for year, month in sorted(targets):
            label = months.month_label(year, month)
            status = await ctx.send(f"⏳ {label}: читаю историю каналов (может занять пару минут)...")
            try:
                res = await self.recalc(year, month, apply=apply)
            except ValueError as e:
                await status.edit(content=f"❌ {label}: {e}")
                continue
            except Exception as e:
                log.exception("Recalculation of %s failed", label)
                await status.edit(content=f"❌ {label}: ошибка `{e}`")
                continue
            view = None
            if not res.applied and res.has_changes and not res.all_failed:
                view = RecalcApplyView(self, year, month, force=bool(res.blocked))
            await status.edit(content=None, embed=_result_embed(res), view=view)
            await ctx.send(file=_report_file(res))

    @commands.hybrid_command(name="закрыть_месяц", description="Закрыть прошлый месяц сейчас, если он ещё не закрыт")
    @is_officer()
    async def close_month_cmd(self, ctx: commands.Context):
        meta = await db.get_meta("current_month")
        now_key = months.month_key(*months.current_month())
        if meta and meta >= now_key:
            return await ctx.send(f"✅ В базе текущий месяц (`{meta}`), закрывать нечего. "
                                  f"Месяц закроется автоматически в полночь 1-го числа.")
        await ctx.defer()
        msg = await ctx.send(f"⏳ Закрываю месяц `{meta}`...")
        ok = await self.ensure_month_closed()
        await msg.edit(content="✅ Месяц закрыт, отчёт отправлен в канал отчётов." if ok
                       else "❌ Закрыть не удалось — подробности в лог-канале и `!статус_месяцев`.")

    @commands.hybrid_command(name="статус_месяцев", description="Состояние месяцев: архивы, закрытие, перепроверки")
    @is_officer()
    async def months_status_cmd(self, ctx: commands.Context):
        meta = await db.get_meta("current_month")
        now_key = months.month_key(*months.current_month())
        state = "✅ актуален" if meta == now_key else "⚠️ прошлый месяц ещё не закрыт"
        cur_stats = await db.run_locked(_archive_stats, config.DB_NAME)
        embed = discord.Embed(
            title="📅 Статус месяцев",
            description=(f"**В основной БД:** `{meta}` ({state})\n"
                         f"Игроков: {cur_stats[0]} | очков: {cur_stats[1]} | сборов: {cur_stats[2]}"),
            color=discord.Color.blue() if meta == now_key else discord.Color.orange())
        pattern = re.compile(r"BD_guild_stats_(\d{4})_(\d{2})_draft\.db$")
        found = []
        for fname in os.listdir(config.ARCHIVE_DIR):
            m = pattern.match(fname)
            if m:
                found.append((int(m.group(1)), int(m.group(2)), os.path.join(config.ARCHIVE_DIR, fname)))
        lines = []
        for y, mo, path in sorted(found, reverse=True)[:20]:
            try:
                n, pts, msgs = await asyncio.to_thread(_archive_stats, path)
                stats = f"игроков {n}, очков {pts}, сборов {msgs}"
            except Exception as e:
                stats = f"ошибка чтения: {e}"
            row = await db.get_closure(months.month_key(y, mo))
            if row:
                closed = f"закрыт {row[1] or '—'} [{row[0]}]" + (f", перепроверка {row[2]}" if row[2] else "")
            else:
                closed = "закрыт вручную/старой версией"
            lines.append(f"**{mo:02d}.{y}** — {stats}\n└ {closed}")
        embed.add_field(name="Архивы", value="\n".join(lines)[:1024] if lines else "нет", inline=False)
        embed.set_footer(text="Пересчитать месяц: !пересчет ММ.ГГГГ")
        await ctx.send(embed=embed)


async def setup(bot):
    await bot.add_cog(MonthCycleCog(bot))
