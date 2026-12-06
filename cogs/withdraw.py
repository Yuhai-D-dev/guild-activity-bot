"""
Withdrawals: a player exchanges loyalty points for in-game silver.
Points are debited when the request is created (before an officer confirms),
so the ❌ REJECT button must give them back.
"""

import time

import discord
from discord.ext import commands
from discord.ui import Button, Modal, TextInput, View

import config
import database as db
from utils import get_now, is_officer, is_officer_member, parse_request_fields


class WithdrawRejectModal(Modal, title="Отклонение запроса на обмен"):
    """Rejection reason modal, opened by the ❌ button."""
    reason = TextInput(
        label="Причина отклонения (необязательно)",
        placeholder="Например: неверная сумма, запрос отозван игроком...",
        required=False,
        max_length=500,
        style=discord.TextStyle.paragraph,
    )

    def __init__(self, player_id: int, amount: int, request_id: str):
        super().__init__()
        self.player_id = player_id
        self.amount = amount
        self.request_id = request_id

    async def on_submit(self, interaction: discord.Interaction):
        reason_text = self.reason.value.strip() or "Причина не указана"
        current_date_str = get_now().strftime('%Y-%m-%d %H:%M:%S')

        # Give the points back to the player
        uid = str(self.player_id)
        await db.add_points(uid, self.amount)

        # Record the refund in finance_logs
        await db.add_finance_log(
            current_date_str,
            self.player_id,
            f"WITHDRAW_REJECTED_REFUND (ID: {self.request_id})",
            self.amount,   # positive amount = refund
            interaction.user.id
        )

        # Log to the archive channel (permanent log)
        archive_channel = interaction.guild.get_channel(config.WITHDRAW_ARCHIVE_LOGS_CHANNEL_ID)
        if archive_channel:
            archive_embed = discord.Embed(
                title="❌ ОБМЕН ОТКЛОНЁН — ОЧКИ ВОЗВРАЩЕНЫ",
                color=discord.Color.orange()
            )
            archive_embed.add_field(name="Игрок",              value=f"<@{self.player_id}>",       inline=False)
            archive_embed.add_field(name="Возвращено очков",   value=f"**{self.amount:,}** очков", inline=False)
            archive_embed.add_field(name="ID запроса",         value=f"`{self.request_id}`",        inline=False)
            archive_embed.add_field(name="Офицер",             value=interaction.user.mention,      inline=False)
            archive_embed.add_field(name="Причина",            value=reason_text,                   inline=False)
            archive_embed.add_field(name="Дата",               value=current_date_str,              inline=False)
            archive_embed.set_footer(text="Архив отклонённых обменов")
            await archive_channel.send(embed=archive_embed)

        # Notify the player in the request channel
        await interaction.response.send_message(
            f"❌ <@{self.player_id}>, ваш запрос на обмен **{self.amount:,}** очков "
            f"(ID: `{self.request_id}`) был **отклонён** офицером {interaction.user.mention}.\n"
            f"**Причина:** {reason_text}\n"
            f"✅ Очки в размере **{self.amount:,}** возвращены на ваш баланс."
        )

        # Remove the message with the buttons from the active request channel
        try:
            await interaction.message.delete()
        except discord.HTTPException:
            pass


class WithdrawConfirmView(View):
    """
    Persistent confirm/reject view for withdrawals.
    timeout=None + static custom_ids: the buttons keep working after a restart.
    The request data is read back from the embed fields on every click.
    Idempotency: finance_logs is checked for the request ID.
    Points are already debited when the request is created,
    so ❌ credits them back instead of just cancelling.
    """
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="✅ Подтвердить Обмен",
        style=discord.ButtonStyle.success,
        custom_id="btn_confirm_withdraw"
    )
    async def confirm_withdraw(self, interaction: discord.Interaction, button: Button):
        if not is_officer_member(interaction.user):
            return await interaction.response.send_message(
                "❌ У вас нет прав офицера для подтверждения этого обмена!", ephemeral=True
            )

        embed = interaction.message.embeds[0] if interaction.message.embeds else None
        parsed = parse_request_fields(embed)
        if not parsed:
            return await interaction.response.send_message(
                "❌ Не удалось разобрать данные запроса из сообщения!", ephemeral=True
            )
        player_id, amount, request_id = parsed

        # Idempotency: the log entry survives a restart
        already = await db.execute(
            "SELECT 1 FROM finance_logs WHERE action = ? LIMIT 1",
            (f"WITHDRAW_SUCCESS (ID: {request_id})",),
            fetch="one"
        )
        if already:
            return await interaction.response.send_message(
                "❌ Этот запрос уже был обработан!", ephemeral=True
            )

        # Make sure it was not rejected already
        rejected = await db.execute(
            "SELECT 1 FROM finance_logs WHERE action = ? LIMIT 1",
            (f"WITHDRAW_REJECTED_REFUND (ID: {request_id})",),
            fetch="one"
        )
        if rejected:
            return await interaction.response.send_message(
                "❌ Этот запрос был ранее отклонён (очки уже возвращены игроку)!", ephemeral=True
            )

        current_date_str = get_now().strftime('%Y-%m-%d %H:%M:%S')

        await db.add_finance_log(
            current_date_str,
            player_id,
            f"WITHDRAW_SUCCESS (ID: {request_id})",
            -amount,
            interaction.user.id
        )

        archive_channel = interaction.guild.get_channel(config.WITHDRAW_ARCHIVE_LOGS_CHANNEL_ID)
        if archive_channel:
            archive_embed = discord.Embed(title="✅ ОБМЕН ЗАВЕРШЁН", color=discord.Color.green())
            archive_embed.add_field(name="Игрок",             value=f"<@{player_id}>",          inline=False)
            archive_embed.add_field(name="Сумма",             value=f"**{amount:,}** очков",     inline=False)
            archive_embed.add_field(name="ID запроса",        value=f"`{request_id}`",           inline=False)
            archive_embed.add_field(name="Офицер",            value=interaction.user.mention,    inline=False)
            archive_embed.add_field(name="Дата подтверждения", value=current_date_str,           inline=False)
            archive_embed.set_footer(text="Архив выданных обменов")
            await archive_channel.send(embed=archive_embed)

        await interaction.response.send_message("✅ Успешно обработано и залогировано!", ephemeral=True)
        try:
            await interaction.message.delete()
        except discord.HTTPException:
            pass

    @discord.ui.button(
        label="❌ Отклонить (вернуть очки)",
        style=discord.ButtonStyle.danger,
        custom_id="btn_reject_withdraw"
    )
    async def reject_withdraw(self, interaction: discord.Interaction, button: Button):
        if not is_officer_member(interaction.user):
            return await interaction.response.send_message(
                "❌ У вас нет прав офицера для отклонения этого запроса!", ephemeral=True
            )

        embed = interaction.message.embeds[0] if interaction.message.embeds else None
        parsed = parse_request_fields(embed)
        if not parsed:
            return await interaction.response.send_message(
                "❌ Не удалось разобрать данные запроса из сообщения!", ephemeral=True
            )
        player_id, amount, request_id = parsed

        # A confirmed request cannot be rejected
        already_done = await db.execute(
            "SELECT 1 FROM finance_logs WHERE action = ? LIMIT 1",
            (f"WITHDRAW_SUCCESS (ID: {request_id})",),
            fetch="one"
        )
        if already_done:
            return await interaction.response.send_message(
                "❌ Этот запрос уже был подтверждён!", ephemeral=True
            )

        # Cannot be rejected twice
        already_rejected = await db.execute(
            "SELECT 1 FROM finance_logs WHERE action = ? LIMIT 1",
            (f"WITHDRAW_REJECTED_REFUND (ID: {request_id})",),
            fetch="one"
        )
        if already_rejected:
            return await interaction.response.send_message(
                "❌ Этот запрос уже был отклонён ранее!", ephemeral=True
            )

        # Open the modal – it refunds, notifies and deletes the message
        await interaction.response.send_modal(
            WithdrawRejectModal(player_id, amount, request_id)
        )


class WithdrawAmountModal(Modal):
    """Modal asking for the withdrawal amount."""
    def __init__(self):
        super().__init__(title="Запрос на ОБМЕН очков")
        self.amount_input = TextInput(
            label="Какую сумму очков вы хотите вывести?",
            placeholder="Пример: 10000",
            required=True,
            min_length=1,
            max_length=10
        )
        self.add_item(self.amount_input)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            amount = int(self.amount_input.value.replace(" ", "").replace(",", ""))
            if amount <= 0:
                raise ValueError
        except ValueError:
            return await interaction.response.send_message(
                "❌ Пожалуйста, введите корректное число очков больше 0!", ephemeral=True
            )

        uid = interaction.user.id
        balance = await db.get_balance(uid)
        if balance < amount:
            return await interaction.response.send_message(
                f"❌ Недостаточно очков для обмена!\n"
                f"Ваш баланс: **{balance:,}** 💰 | Запрошено: **{amount:,}** 💰",
                ephemeral=True
            )

        request_id = f"{interaction.user.id}_{int(time.time())}"
        current_date_str = get_now().strftime('%Y-%m-%d %H:%M:%S')

        # Atomic debit BEFORE officers are notified (prevents exploits).
        # Do NOT wrap this in db.db_lock – spend_points() takes the lock itself.
        ok = await db.spend_points(uid, amount)
        if not ok:
            return await interaction.response.send_message(
                "❌ Недостаточно очков для обмена! Баланс изменился, попробуйте снова.",
                ephemeral=True
            )

        await db.add_finance_log(
            current_date_str, uid,
            f"WITHDRAW_PENDING (ID: {request_id})", -amount, "SYSTEM"
        )

        await interaction.response.send_message(
            f"✅ Запрос успешно создан!\n"
            f"С вашего баланса списано **{amount:,}** очков.\n"
            f"Ожидайте обмена — офицеры свяжутся с вами в игре.\n"
            f"ID транзакции: `{request_id}`",
            ephemeral=True
        )

        logs_channel = interaction.client.get_channel(config.WITHDRAW_LOGS_CHANNEL_ID)
        if logs_channel:
            embed = discord.Embed(title="📥 ЗАПРОС НА ОБМЕН", color=discord.Color.red())
            embed.add_field(name="Игрок",      value=interaction.user.mention,  inline=False)
            embed.add_field(name="Сумма",      value=f"**{amount:,}** очков",   inline=False)
            embed.add_field(name="ID запроса", value=f"`{request_id}`",         inline=False)
            embed.add_field(name="Дата",       value=current_date_str,          inline=False)
            embed.set_footer(text="✅ Подтвердить обмен | ❌ Отклонить и вернуть очки")

            view = WithdrawConfirmView()
            await logs_channel.send(embed=embed, view=view)


class WithdrawStartView(View):
    """Persistent button in the withdrawal channel."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="💰 Создать запрос на ОБМЕН",
        style=discord.ButtonStyle.primary,
        custom_id="btn_start_withdraw"
    )
    async def start_withdraw(self, interaction: discord.Interaction, button: Button):
        await interaction.response.send_modal(WithdrawAmountModal())


class WithdrawCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(name="инфо_вывод", description="Разместить постоянную кнопку запроса на ОБМЕН")
    @is_officer()
    async def send_withdraw_info(self, ctx: commands.Context):
        if ctx.channel.id != config.WITHDRAW_CHANNEL_ID:
            return await ctx.send(
                f"❌ Эту команду нужно использовать только в канале обмена: <#{config.WITHDRAW_CHANNEL_ID}>"
            )

        embed = discord.Embed(
            title="🏦 СИСТЕМА ОБМЕНА ОЧКОВ ЛОЯЛЬНОСТИ ГИЛЬДИИ",
            description=(
                "Здесь вы можете обменять накопленные очки лояльности.\n\n"
                "**Как это работает:**\n"
                "1️⃣ Нажмите кнопку **«Создать запрос»** ниже.\n"
                "2️⃣ В открывшемся окне введите желаемую сумму.\n"
                "3️⃣ Указанные очки спишутся с вашего баланса автоматически.\n"
                "4️⃣ Офицеры увидят ваш запрос и свяжутся с вами в игре.\n\n"
                "⚠️ *Если вы случайно указали не ту сумму или хотите отменить — "
                "обратитесь к руководству гильдии (офицер нажмёт ❌ и очки вернутся).*\n\n"
                "⚠️ **Дисклеймер:** Мы не продаём игровые ценности за реальные деньги. "
                "Все операции — внутреннее распределение ресурсов гильдии в рамках правил Albion Online."
            ),
            color=discord.Color.gold()
        )
        embed.set_footer(text="Система Лояльности")

        await ctx.send(embed=embed, view=WithdrawStartView())
        try:
            await ctx.message.delete()
        except discord.HTTPException:
            pass


async def setup(bot):
    bot.add_view(WithdrawConfirmView())
    bot.add_view(WithdrawStartView())
    await bot.add_cog(WithdrawCog(bot))
