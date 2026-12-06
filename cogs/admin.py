"""
Officer tools: control panel, loyalty balances, manual point corrections,
archives, member synchronisation and database diagnostics.
"""

import asyncio
import logging
import os
import re
from datetime import datetime
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

import config
import database as db
import months
from reports import create_excel_report, create_summary_excel, member_ids, update_archive_files
from utils import (calculate_min_points, get_now, get_role_str, is_officer, member_info,
                   update_member_sync)

log = logging.getLogger(__name__)


# === Personal statistics button ===

class PrivateStatsView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="📊 Посмотреть мою статистику", style=discord.ButtonStyle.primary,
                       custom_id="btn_private_stats")
    async def show_stats(self, interaction: discord.Interaction, button: discord.ui.Button):
        # defer() BEFORE any database call: waiting for db_lock could exceed
        # Discord's 3-second interaction deadline.
        await interaction.response.defer(ephemeral=True)
        uid = str(interaction.user.id)
        cols = ", ".join(f"[{ch['name']}]" for ch in config.CHANNELS_CONFIG.values())
        row = await db.execute(
            f"SELECT nickname, join_date, {cols}, leads, current_points, min_points FROM members WHERE user_id = ?",
            (uid,), fetch="one")
        if not row:
            return await interaction.followup.send("❌ Твои данные еще не занесены в базу. Поучаствуй в сборах!",
                                                   ephemeral=True)
        balance = await db.get_balance(uid)
        embed = discord.Embed(title=f"👤 Твой профиль: {row[0]}", color=discord.Color.green())
        embed.add_field(name="📅 Дата вступления", value=f"`{row[1]}`", inline=True)
        embed.add_field(name="📊 Очки", value=f"**{row[-2]} / {row[-1]}**", inline=True)
        embed.add_field(name="💰 Очки лояльности", value=f"**{balance:,}**", inline=True)
        details = "".join(f"🔸 **{ch['label']}:** `{row[i + 2]}`\n"
                          for i, ch in enumerate(config.CHANNELS_CONFIG.values()))
        embed.add_field(name="📝 Детализация активностей", value=details, inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)


# === Officer control panel (persistent) ===

class ControlPanel(discord.ui.View):
    """
    Officer panel: one quick-scan button per activity channel, a full scan and
    Excel exports. timeout=None plus a static custom_id on every button keeps
    the panel working after a restart. The scan buttons are generated from
    CHANNELS_CONFIG, so adding a channel needs no code change.
    """

    def __init__(self, bot_ref, admin_cog: "AdminCog"):
        super().__init__(timeout=None)
        self.bot = bot_ref
        self.admin_cog = admin_cog
        for i, (cid, ch) in enumerate(config.CHANNELS_CONFIG.items()):
            button = discord.ui.Button(label=ch["label"], style=discord.ButtonStyle.primary,
                                       row=1 + min(i // 5, 2), custom_id=f"cp_btn_scan_{ch['name']}")
            button.callback = self._make_scan_callback(cid)
            self.add_item(button)

    def _make_scan_callback(self, cid: int):
        async def callback(itn: discord.Interaction):
            scanner = self.bot.get_cog("ScannerCog")
            if not scanner:
                return await itn.response.send_message("❌ Модуль сканера не загружен!", ephemeral=True)
            await scanner.quick_scan_with_log(itn, cid, wait_hours=24)
        return callback

    async def _send_excel(self, itn: discord.Interaction, builder, prefix: str, text: str):
        await itn.response.defer(ephemeral=True)
        path = os.path.join(config.ARCHIVE_DIR, f"{prefix}_{get_now().strftime('%Y_%m_%d')}.xlsx")
        await asyncio.to_thread(builder, config.DB_NAME, path)
        try:
            await itn.followup.send(text, file=discord.File(path), ephemeral=True)
        finally:
            os.remove(path)

    @discord.ui.button(label="📊 Список", style=discord.ButtonStyle.success, row=0, custom_id="cp_btn_list")
    async def btn_list(self, itn: discord.Interaction, btn: discord.ui.Button):
        await self._send_excel(itn, create_summary_excel, "Summary_Stats", "📊 Свежий отчёт:")

    @discord.ui.button(label="📂 Скачать БД (Excel)", style=discord.ButtonStyle.secondary, row=0,
                       custom_id="cp_btn_db")
    async def btn_db(self, itn: discord.Interaction, btn: discord.ui.Button):
        await self._send_excel(itn, create_excel_report, "BD_guild_stats", "Свежая база данных:")

    @discord.ui.button(label="🟢 Скан всех каналов", style=discord.ButtonStyle.success, row=0,
                       custom_id="cp_btn_scan_all")
    async def btn_scan_all(self, itn: discord.Interaction, btn: discord.ui.Button):
        await itn.response.send_message("🔄 Запускаю полное сканирование всех каналов...", ephemeral=True)
        scanner = self.bot.get_cog("ScannerCog")
        if not scanner:
            return await itn.edit_original_response(content="❌ Модуль сканера не загружен!")
        try:
            await scanner.scan_all(itn.guild, "Полный ручной скан", itn.user.display_name, pause=1)
            await itn.edit_original_response(content="✅ Полное сканирование завершено!")
        except Exception as e:
            log.exception("Full scan from the panel failed")
            await itn.edit_original_response(content=f"❌ Ошибка при сканировании: {e}")


# === Blocking helpers (run through db.run_locked) ===

def _apply_points_sync(path: str, members_list: list, amount: int, target_date):
    with db.open_sync(path) as conn:
        for member in members_list:
            update_member_sync(conn, member, add_points=amount, target_date=target_date)


def _sync_members_sync(rows: list[tuple]) -> tuple[int, int]:
    """Insert or refresh (user_id, nickname, join_date, min_points, role) rows."""
    new = updated = 0
    with db.open_sync(config.DB_NAME) as conn:
        for uid, name, join, norm, role in rows:
            if conn.execute("SELECT 1 FROM members WHERE user_id = ?", (uid,)).fetchone():
                conn.execute("UPDATE members SET join_date = ?, min_points = ?, nickname = ?, role = ? WHERE user_id = ?",
                             (join, norm, name, role, uid))
                updated += 1
            else:
                conn.execute("INSERT INTO members (user_id, nickname, join_date, min_points, role) VALUES (?, ?, ?, ?, ?)",
                             (uid, name, join, norm, role))
                new += 1
    return new, updated


def _reset_activity_sync() -> int:
    cols = ", ".join(f"[{ch['name']}] = 0" for ch in config.CHANNELS_CONFIG.values())
    with db.open_sync(config.DB_NAME) as conn:
        n = conn.execute(f"UPDATE members SET current_points = 0, {cols}, leads = 0").rowcount
        conn.execute("DELETE FROM processed_msgs")
        conn.execute("DELETE FROM attendance_logs")
    return n


def _migrate_sync() -> list[str]:
    changes = []
    with db.open_sync(config.DB_NAME) as conn:
        fin_cols = {c[1] for c in conn.execute("PRAGMA table_info(finances)")}
        if "silver" in fin_cols and "points" not in fin_cols:
            conn.execute("ALTER TABLE finances RENAME COLUMN silver TO points")
            changes.append("✅ Переименовано: silver → points")
        elif "silver" in fin_cols:
            changes.append("⚠️ Есть обе колонки (silver и points), нужно очистить одну")
        elif "points" not in fin_cols:
            conn.execute("ALTER TABLE finances ADD COLUMN points INTEGER DEFAULT 0")
            changes.append("➕ Добавлена колонка points")
        if "role" not in {c[1] for c in conn.execute("PRAGMA table_info(members)")}:
            conn.execute("ALTER TABLE members ADD COLUMN role TEXT DEFAULT 'MEMBER'")
            changes.append("➕ Добавлена колонка role в members")
        changes += [f"➕ Добавлена колонка активности {c}" for c in db.add_missing_activity_columns(conn)]
    return changes


def _check_sync() -> list[str]:
    """Find problems without changing anything."""
    issues = []
    with db.open_sync(config.DB_NAME) as conn:
        if "points" not in {c[1] for c in conn.execute("PRAGMA table_info(finances)")}:
            issues.append("❌ Отсутствует колонка 'points' в finances")
        wrong = sum(1 for jd, role, cur in conn.execute("SELECT join_date, role, min_points FROM members")
                    if calculate_min_points(jd, role) != cur)
        if wrong:
            issues.append(f"❌ Неправильные min_points: {wrong} пользователей")
        dups = conn.execute(
            "SELECT COUNT(*) - COUNT(DISTINCT user_id || '_' || message_id) FROM attendance_logs").fetchone()[0]
        if dups:
            issues.append(f"❌ Дубликатов в attendance_logs: {dups}")
        missing = conn.execute(
            "SELECT COUNT(*) FROM members WHERE user_id NOT IN (SELECT user_id FROM finances)").fetchone()[0]
        if missing:
            issues.append(f"❌ Пользователей без записи в finances: {missing}")
        negative = conn.execute("SELECT COUNT(*) FROM finances WHERE points < 0").fetchone()[0]
        if negative:
            issues.append(f"❌ Отрицательный баланс: {negative}")
    return issues


def _repair_sync(roles: dict[str, str]) -> list[str]:
    """Fix what _check_sync() finds. ``roles`` = current role of every member on the server."""
    report = []
    with db.open_sync(config.DB_NAME) as conn:
        fixed = 0
        for uid, join, role in conn.execute("SELECT user_id, join_date, role FROM members").fetchall():
            norm = calculate_min_points(join, role)
            fixed += conn.execute("UPDATE members SET min_points = ? WHERE user_id = ? AND min_points IS NOT ?",
                                  (norm, uid, norm)).rowcount
        if fixed:
            report.append(f"📊 Исправлено min_points: {fixed}")
        dups = conn.execute("""DELETE FROM attendance_logs WHERE rowid NOT IN (
                                 SELECT MIN(rowid) FROM attendance_logs GROUP BY user_id, message_id)""").rowcount
        if dups:
            report.append(f"🗑️ Удалено дубликатов в attendance_logs: {dups}")
        added = conn.execute("INSERT OR IGNORE INTO finances (user_id) SELECT user_id FROM members").rowcount
        if added:
            report.append(f"💰 Добавлено в finances: {added} пользователей")
        roles_fixed = sum(conn.execute("UPDATE members SET role = ? WHERE user_id = ? AND role IS NOT ?",
                                       (role, uid, role)).rowcount for uid, role in roles.items())
        if roles_fixed:
            report.append(f"🎭 Исправлено ролей: {roles_fixed}")
        negative = conn.execute("UPDATE finances SET points = 0 WHERE points < 0").rowcount
        if negative:
            report.append(f"📈 Исправлено отрицательных балансов: {negative}")
    return report


def _recalc_norms_sync(path: str, target_date) -> int:
    with db.open_sync(path) as conn:
        rows = conn.execute("SELECT user_id, join_date, role FROM members").fetchall()
        return sum(conn.execute("UPDATE members SET min_points = ? WHERE user_id = ?",
                                (calculate_min_points(join, role, target_date), uid)).rowcount
                   for uid, join, role in rows)


def _member_rows(guild: discord.Guild) -> list[tuple]:
    rows = []
    for member in guild.members:
        if member.bot:
            continue
        info = member_info(member)
        rows.append((info.user_id, info.name, info.join_date, calculate_min_points(info.join_date, info.role), info.role))
    return rows


# === Cog ===

class AdminCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def ensure_panel_deployed(self):
        """
        Make sure CONTROL_PANEL_CHANNEL_ID contains the officer panel. If the
        message exists its buttons are refreshed (the channel list may have
        changed); otherwise a new panel is posted.
        """
        cid = config.CONTROL_PANEL_CHANNEL_ID
        channel = self.bot.get_channel(cid) if cid else None
        if not channel:
            log.warning("Control panel channel %s not found", cid)
            return
        try:
            async for msg in channel.history(limit=50):
                if msg.author.id != self.bot.user.id or not msg.components:
                    continue
                ids = {getattr(c, "custom_id", None) for row in msg.components for c in getattr(row, "children", [])}
                if any(i and i.startswith("cp_btn_") for i in ids):
                    await msg.edit(view=ControlPanel(self.bot, self))
                    log.info("Officer panel refreshed (message %s)", msg.id)
                    return
            await channel.send("🛠 **Панель управления**", view=ControlPanel(self.bot, self))
            log.info("Officer panel posted in channel %s", cid)
        except discord.HTTPException:
            log.exception("Could not deploy the officer panel")

    @commands.hybrid_command(name="панель", description="Открыть главный пульт офицера")
    @is_officer()
    async def control_panel_cmd(self, ctx):
        await ctx.send("🛠 **Панель управления**", view=ControlPanel(self.bot, self))

    @commands.hybrid_command(name="очки_инфо", description="Разместить кнопку личной статистики")
    @is_officer()
    async def points_info_button(self, ctx):
        embed = discord.Embed(description="Нажмите кнопку ниже, чтобы увидеть свою статистику.",
                              color=discord.Color.blue())
        await ctx.send(embed=embed, view=PrivateStatsView())

    # === Treasury and loyalty balances ===

    @commands.hybrid_command(name="казна", description="Баланс казны гильдии и сумма балансов игроков",
                             aliases=["казна_гильдии"])
    @is_officer()
    async def guild_treasury(self, ctx):
        embed = discord.Embed(title="🏛️ Казна гильдии", color=discord.Color.gold())
        embed.add_field(name="💰 Казна", value=f"**{await db.get_guild_balance():,}** 💰", inline=True)
        embed.add_field(name="👥 Сумма очков всех игроков", value=f"**{await db.get_players_total():,}** 💰", inline=True)
        embed.set_footer(text="Средства используются на нужды гильдии")
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="добавить_сер", description="Начислить очки лояльности игроку")
    @is_officer()
    async def add_loyalty(self, ctx, member: discord.Member, amount: int):
        if amount <= 0:
            return await ctx.send("❌ Сумма должна быть больше 0!")
        await db.add_points(member.id, amount)
        await db.add_finance_log(get_now().strftime("%Y-%m-%d %H:%M"), member.id, "OFFICER_ADD_points",
                                 amount, ctx.author.id)
        await ctx.send(f"✅ Начислено **{amount:,}** очков лояльности пользователю {member.mention}.")

    @commands.hybrid_command(name="снять_сер", description="Списать очки лояльности у игрока")
    @is_officer()
    async def remove_loyalty(self, ctx, member: discord.Member, amount: int):
        if amount <= 0:
            return await ctx.send("❌ Сумма должна быть больше 0!")
        if not await db.spend_points(member.id, amount):
            return await ctx.send(f"❌ На счету игрока недостаточно средств "
                                  f"(доступно: {await db.get_balance(member.id):,}).")
        await db.add_finance_log(get_now().strftime("%Y-%m-%d %H:%M"), member.id, "WITHDRAW_points",
                                 amount, ctx.author.id)
        await ctx.send(f"📤 Списано **{amount:,}** очков лояльности у {member.mention}.")

    # === Monthly archives ===

    @commands.hybrid_command(name="бд", description="Скачать архивы Excel за месяц")
    @is_officer()
    async def get_archive_files(self, ctx, month_year: str):
        parsed = months.parse_month_arg(month_year)
        if not parsed:
            return await ctx.send("❌ Формат: `!бд MM.YYYY` (например, 03.2026)")
        paths = months.archive_paths(*parsed)
        files = [discord.File(paths[k]) for k in ("full_xl", "clean_xl", "summary_xl") if os.path.exists(paths[k])]
        if files:
            await ctx.send(f"📂 Архивы за {months.month_label(*parsed)}:", files=files)
        else:
            await ctx.send("❌ Архивы за этот период не найдены.")

    async def _snapshot_current_month(self, ctx, month_year: str, overwrite: bool):
        """
        Snapshot of the MAIN database into the archive. Allowed only for the month
        that is currently stored – otherwise a snapshot taken in October under
        "09.2026" would overwrite September with October data.
        """
        parsed = months.parse_month_arg(month_year)
        if not parsed:
            return await ctx.send("❌ Неверный формат. Используй: ММ.ГГГГ, например `04.2026`")
        year, month = parsed
        label = months.month_label(year, month)
        meta = await db.get_meta("current_month")
        if months.month_key(year, month) != meta:
            return await ctx.send(
                f"❌ В основной БД сейчас месяц `{meta}`, а не {label}. Снимок под другим месяцем испортил бы архив.\n"
                f"Пересобрать архив прошлого месяца по истории Discord: `!пересчет {label}`")
        paths = months.archive_paths(year, month)
        if os.path.exists(paths["draft_db"]) and not overwrite:
            return await ctx.send(f"⚠️ Архив за {label} уже существует! Обновить: `!пересоздать_архив {label}`")
        if not os.path.exists(paths["draft_db"]) and overwrite:
            return await ctx.send(f"❌ Архив за {label} не существует. Сначала `!создать_архив_месяца {label}`")
        await ctx.send(f"📦 Сохраняю снимок за {label} (промежуточный — месяц ещё идёт)...")
        try:
            counts = await db.backup_db(config.DB_NAME, paths["draft_db"])
            await asyncio.to_thread(update_archive_files, year, month, member_ids(ctx.guild))
            await ctx.send(f"✅ Архив за {label} сохранён: {counts['members']} игроков, {counts['processed_msgs']} сборов.")
        except Exception as e:
            log.exception("Snapshot of %s failed", label)
            await ctx.send(f"❌ Ошибка при создании архива: {e}")

    @commands.hybrid_command(name="создать_архив_месяца", description="Сохранить снимок текущего месяца в архив")
    @is_officer()
    async def create_month_archive(self, ctx, month_year: str):
        await self._snapshot_current_month(ctx, month_year, overwrite=False)

    @commands.hybrid_command(name="пересоздать_архив", description="Обновить снимок текущего месяца в архиве")
    @is_officer()
    async def recreate_month_archive(self, ctx, month_year: str):
        await self._snapshot_current_month(ctx, month_year, overwrite=True)

    @commands.hybrid_command(name="обновить", description="Пересоздать Excel-файлы архива из draft-базы")
    @is_officer()
    async def regenerate_archive_excels(self, ctx, month_year: str):
        parsed = months.parse_month_arg(month_year)
        if not parsed:
            return await ctx.send("❌ Неверный формат. Используйте: `!обновить MM.YYYY`")
        label = months.month_label(*parsed)
        if not os.path.exists(months.archive_paths(*parsed)["draft_db"]):
            return await ctx.send(f"❌ Архив за {label} не найден.")
        msg = await ctx.send(f"⏳ Пересоздаю Excel-таблицы за {label}...")
        try:
            await asyncio.to_thread(update_archive_files, *parsed, member_ids(ctx.guild))
            await msg.edit(content=f"✅ Отчёты за **{label}** сгенерированы! `!бд {label}`")
        except Exception as e:
            log.exception("Excel for %s failed", label)
            await msg.edit(content=f"❌ Ошибка при генерации таблиц: {e}")

    @commands.hybrid_command(name="пересчитать_нормы", description="Пересчитать нормы (min_points) в архиве за месяц")
    @is_officer()
    async def recalc_archive_norms(self, ctx, month_year: str):
        parsed = months.parse_month_arg(month_year)
        if not parsed:
            return await ctx.send("❌ Неверный формат. Используйте: `!пересчитать_нормы 04.2026`")
        year, month = parsed
        label = months.month_label(year, month)
        path = months.archive_paths(year, month)["draft_db"]
        if not os.path.exists(path):
            return await ctx.send(f"❌ Архив за {label} не найден!")
        updated = await db.run_locked(_recalc_norms_sync, path, datetime(year, month, 1, tzinfo=config.TZ))
        await asyncio.to_thread(update_archive_files, year, month, member_ids(ctx.guild))
        await ctx.send(f"✅ Нормы обновлены для **{updated}** игроков, отчёты пересозданы: `!бд {label}`")

    # === Member synchronisation ===

    @commands.hybrid_command(name="все", description="Синхронизировать участников сервера с базой (роли, ники, даты)")
    @is_officer()
    async def sync_all_members(self, ctx):
        await ctx.send("⏳ Синхронизирую сервер с БД (роли, ники, даты)...")
        new, updated = await db.run_locked(_sync_members_sync, _member_rows(ctx.guild))
        await ctx.send(f"✅ Готово! Новых: **{new}**. Обновлено: **{updated}**.")

    # === Manual activity corrections ===

    async def _resolve_points_target(self, ctx, month_year: Optional[str]):
        """
        Where a manual correction goes: the main database (no month, or the
        current month) or the archive of a past month.
        Returns (path, (year, month) | None, target_date) or None after an error
        reply. Manual corrections survive !пересчет – it keeps them as a bonus.
        """
        if not month_year:
            return config.DB_NAME, None, None
        parsed = months.parse_month_arg(month_year)
        if not parsed:
            await ctx.send("❌ Неверный формат месяца (ММ.ГГГГ).")
            return None
        if months.month_key(*parsed) == await db.get_meta("current_month"):
            return config.DB_NAME, None, None
        path = months.archive_paths(*parsed)["draft_db"]
        if not os.path.exists(path):
            label = months.month_label(*parsed)
            await ctx.send(f"❌ Архив за {label} не найден. Создать его: `!пересчет {label}`")
            return None
        return path, parsed, datetime(parsed[0], parsed[1], 1, tzinfo=config.TZ)

    async def _apply_points_change(self, ctx, target, members_list, amount: int) -> int:
        path, parsed, target_date = target
        await db.run_locked(_apply_points_sync, path, members_list, amount, target_date)
        if parsed:
            await asyncio.to_thread(update_archive_files, *parsed, member_ids(ctx.guild))
        return len(members_list)

    async def _change_points(self, ctx, members_list, amount: int, month_year: Optional[str], verb: str):
        if amount == 0:
            return await ctx.send("❌ Укажите количество очков. Пример: `!добавить @user 10`")
        target = await self._resolve_points_target(ctx, month_year)
        if target is None:
            return
        count = await self._apply_points_change(ctx, target, members_list, amount)
        where = f" (архив **{months.month_label(*target[1])}**)" if target[1] else ""
        await ctx.send(f"✅ {verb} **{abs(amount)}** очков, игроков: **{count}**{where}.")

    @commands.hybrid_command(name="добавить", description="Добавить очки активности игроку (месяц опционально)")
    @app_commands.describe(member="Игрок", amount="Количество очков", month_year="Месяц ММ.ГГГГ (опционально)")
    @is_officer()
    async def add_points_cmd(self, ctx, member: discord.Member, amount: int, month_year: Optional[str] = None):
        await self._change_points(ctx, [member], amount, month_year, "Добавлено")

    @commands.hybrid_command(name="отнять", description="Отнять очки активности у игрока (месяц опционально)")
    @app_commands.describe(member="Игрок", amount="Количество очков", month_year="Месяц ММ.ГГГГ (опционально)")
    @is_officer()
    async def remove_points_cmd(self, ctx, member: discord.Member, amount: int, month_year: Optional[str] = None):
        await self._change_points(ctx, [member], -amount, month_year, "Отнято")

    @commands.hybrid_command(name="добавитьпачке", description="Начислить очки всем упомянутым в сообщении-сборе")
    @app_commands.describe(message_id="ID сообщения сбора", amount="Количество очков",
                           month_year="Месяц ММ.ГГГГ (опционально)")
    @is_officer()
    async def add_points_batch(self, ctx, message_id: str, amount: int, month_year: Optional[str] = None):
        found = None
        for cid in config.CHANNELS_CONFIG:
            chan = ctx.guild.get_channel(cid)
            if not chan:
                continue
            try:
                found = await chan.fetch_message(int(message_id))
                break
            except (discord.NotFound, ValueError):
                continue
        if not found:
            return await ctx.send("❌ Сообщение не найдено ни в одном из каналов сборов.")
        people = [found.author]
        for tid in set(re.findall(r"<@!?(\d+)>", found.content)):
            member = ctx.guild.get_member(int(tid))
            if member and member.id != found.author.id:
                people.append(member)
        await self._change_points(ctx, people, amount, month_year, "Начислено по")

    @commands.hybrid_command(name="пересчитать_очки", description="Пересчитать текущий месяц по истории Discord")
    @is_officer()
    async def recalculate_points(self, ctx):
        """Shortcut for `!пересчет <current month> применить` (manual bonuses are kept)."""
        month_cog = self.bot.get_cog("MonthCycleCog")
        if month_cog is None:
            return await ctx.send("❌ Модуль месяцев не загружен.")
        await ctx.invoke(month_cog.recalc_cmd, аргументы=months.month_label(*months.current_month()) + " применить")

    @commands.hybrid_command(name="сбросить_очки_всем", description="Обнулить активность текущего месяца (с бэкапом)")
    @is_officer()
    async def reset_all_points(self, ctx):
        await ctx.send("⚠️ **ВНИМАНИЕ!** Это обнулит очки посещения, статистику по каналам и список обработанных "
                       "сообщений. Перед сбросом будет сделана резервная копия.\n"
                       "Напишите `ДА` в течение 30 секунд для подтверждения.")

        def check(m):
            return m.author == ctx.author and m.channel == ctx.channel and m.content == "ДА"
        try:
            await self.bot.wait_for("message", timeout=30.0, check=check)
        except asyncio.TimeoutError:
            return await ctx.send("❌ Операция отменена (истекло время).")
        backup = os.path.join(months.backup_dir(), f"before_reset_{get_now().strftime('%Y%m%d_%H%M%S')}.db")
        await db.backup_db(config.DB_NAME, backup)
        updated = await db.run_locked(_reset_activity_sync)
        await ctx.send(f"✅ Сброшено для **{updated}** участников. Резервная копия: `{os.path.basename(backup)}`")

    # === Database diagnostics ===

    @commands.hybrid_command(name="мигрировать_бд", description="Обновить структуру базы данных")
    @is_officer()
    async def migrate_db(self, ctx):
        changes = await db.run_locked(_migrate_sync)
        await ctx.send("\n".join(changes) + "\n✅ Миграция завершена!" if changes
                       else "✅ База данных уже в актуальном состоянии.")

    @commands.hybrid_command(name="проверить_бд", description="Найти проблемы в базе данных (без исправления)")
    @is_officer()
    async def check_db(self, ctx):
        issues = await db.run_locked(_check_sync)
        if not issues:
            return await ctx.send("✅ Проблем не найдено.")
        embed = discord.Embed(title="⚠️ Найдены проблемы в БД", description="\n".join(issues),
                              color=discord.Color.orange())
        embed.add_field(name="💡 Решение", value="`!починить_бд` исправит их автоматически", inline=False)
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="починить_бд", description="Исправить найденные проблемы в базе данных")
    @is_officer()
    async def repair_db(self, ctx):
        roles = {str(m.id): get_role_str(m) for m in ctx.guild.members if not m.bot}
        backup = os.path.join(months.backup_dir(), f"before_repair_{get_now().strftime('%Y%m%d_%H%M%S')}.db")
        await db.backup_db(config.DB_NAME, backup)
        report = await db.run_locked(_repair_sync, roles)
        embed = discord.Embed(title="🔧 Починка базы данных завершена",
                              description="\n".join(report) or "✅ Исправлять нечего.",
                              color=discord.Color.green() if report else discord.Color.blue())
        embed.set_footer(text=f"Резервная копия: {os.path.basename(backup)}")
        await ctx.send(embed=embed)

    # === Month-end readiness check (changes nothing) ===

    @commands.hybrid_command(name="тест_конец_месяца",
                             description="Проверить готовность автозакрытия месяца (ничего не меняет в БД)")
    @is_officer()
    async def test_end_of_month(self, ctx: commands.Context):
        """
        Check everything month closing depends on, without changing data:
        modules and tasks, channel access, month state, snapshot
        (backup API + integrity_check), Excel export, report channels and a
        dry-run recalculation of the current month.
        """
        await ctx.defer()
        guild, steps = ctx.guild, []
        status_msg = await ctx.send(embed=discord.Embed(title="🧪 Тест закрытия месяца — выполнение...",
                                                        color=discord.Color.blue()))

        async def report(step: str, ok: bool, detail: str = ""):
            steps.append(f"{'✅' if ok else '❌'} **{step}**" + (f"\n└ {detail}" if detail else ""))
            try:
                await status_msg.edit(embed=discord.Embed(title="🧪 Тест закрытия месяца — выполнение...",
                                                          description="\n\n".join(steps)[:4000],
                                                          color=discord.Color.blue()))
            except discord.HTTPException:
                pass

        month_cog, scanner = self.bot.get_cog("MonthCycleCog"), self.bot.get_cog("ScannerCog")
        await report("Модули", bool(month_cog and scanner),
                     f"MonthCycleCog: {'да' if month_cog else 'НЕТ'}, ScannerCog: {'да' if scanner else 'НЕТ'}")
        if not (month_cog and scanner):
            return await _finalize(status_msg, steps)

        loop_lines, loops_ok = [], True
        for name, loop in {"сторож месяца (10 мин)": month_cog.month_watchdog,
                           "скан 02:00": scanner.daily_scan_0200, "скан 06:00": scanner.daily_scan_0600}.items():
            running, nxt = loop.is_running(), loop.next_iteration
            loops_ok &= running
            loop_lines.append(f"{name}: {'работает' if running else 'ОСТАНОВЛЕН'}, следующий запуск "
                              f"{nxt.astimezone(config.TZ).strftime('%d.%m %H:%M') if nxt else '—'}")
        await report("Фоновые задачи", loops_ok, "\n└ ".join(loop_lines))

        bad = []
        for cid, ch in config.CHANNELS_CONFIG.items():
            chan = guild.get_channel(cid)
            if chan is None:
                bad.append(f"{ch['label']} (не найден)")
            elif not chan.permissions_for(guild.me).read_message_history:
                bad.append(f"{ch['label']} (нет права читать историю)")
        await report("Каналы активности", not bad,
                     "Проблемы: " + ", ".join(bad) if bad else f"Все {len(config.CHANNELS_CONFIG)} доступны")

        meta = await db.get_meta("current_month")
        now_key = months.month_key(*months.current_month())
        py, pm = months.prev_month(*months.current_month())
        prev = await db.get_closure(months.month_key(py, pm))
        prev_state = f"[{prev[0]}] {prev[1] or ''}" if prev else "нет записи"
        await report("Состояние месяца", meta == now_key,
                     f"В БД: `{meta}`, сейчас: `{now_key}`. Прошлый месяц {months.month_label(py, pm)}: {prev_state}")

        test_db = os.path.join(config.ARCHIVE_DIR, "test_snapshot.db")
        test_xl = os.path.join(config.ARCHIVE_DIR, "test_summary.xlsx")
        try:
            counts = await db.backup_db(config.DB_NAME, test_db)
            await report("Снимок БД (backup + integrity_check)", True,
                         f"members={counts['members']}, сборов={counts['processed_msgs']}")
            await asyncio.to_thread(create_summary_excel, test_db, test_xl)
            await report("Генерация Excel", True, f"{os.path.getsize(test_xl) // 1024} КБ")
        except Exception as e:
            await report("Снимок БД / Excel", False, str(e))
        finally:
            for f in (test_db, test_xl):
                if os.path.exists(f):
                    os.remove(f)

        missing = [name for name, cid in (("отчётов", config.REPORT_CHANNEL_ID), ("логов", config.BOT_LOGS_CHANNEL_ID))
                   if guild.get_channel(cid) is None]
        await report("Каналы отчётов и логов", not missing, "Не найдены: " + ", ".join(missing) if missing else "Найдены")

        if meta == now_key:
            try:
                res = await month_cog.recalc(*months.current_month(), apply=False)
                await report("Сверка текущего месяца с Discord (без записи)", not res.errors,
                             "\n└ ".join(months.summary_lines(res)))
            except Exception as e:
                await report("Сверка текущего месяца с Discord", False, str(e))

        await _finalize(status_msg, steps)


async def _finalize(status_msg: discord.Message, steps: list):
    """Replace the progress message with the final summary."""
    success = all(s.startswith("✅") for s in steps)
    embed = discord.Embed(title="✅ Тест завершён — всё в порядке!" if success else "⚠️ Тест завершён — есть ошибки!",
                          description="\n\n".join(steps)[:4000],
                          color=discord.Color.green() if success else discord.Color.red())
    embed.set_footer(text="Проверка: база данных не изменена.")
    try:
        await status_msg.edit(embed=embed)
    except discord.HTTPException:
        pass


async def setup(bot):
    await bot.add_cog(AdminCog(bot))
