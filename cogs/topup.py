"""
Top-ups: a player pays in-game silver and requests loyalty points.
On ❌ REJECT nothing is refunded – the points were never credited
(the officer simply does not confirm the deposit).
"""

import asyncio
import time

import discord
from discord.ext import commands
from discord.ui import Button, Modal, TextInput, View

import config
import database as db
from utils import get_now, is_officer, is_officer_member, parse_request_fields


class TopupRejectModal(Modal, title="Отклонение запроса на пожертвование"):
    """Rejection reason modal, opened by the ❌ button."""
    reason = TextInput(
        label="Причина отклонения (необязательно)",
        placeholder="Например: скриншот нечёткий, неверная сумма...",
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

        # Take the screenshot from the request message BEFORE deleting it
        screenshot_file = None
        if interaction.message and interaction.message.attachments:
            try:
                screenshot_file = await interaction.message.attachments[0].to_file()
            except discord.HTTPException:
                screenshot_file = None

        # Log the rejection to the archive channel (+ screenshot)
        archive_channel = interaction.guild.get_channel(config.WITHDRAW_ARCHIVE_LOGS_CHANNEL_ID)
        if archive_channel:
            archive_embed = discord.Embed(
                title="❌ ПОЖЕРТВОВАНИЕ ОТКЛОНЕНО",
                color=discord.Color.orange()
            )
            archive_embed.add_field(name="Игрок",           value=f"<@{self.player_id}>",        inline=False)
            archive_embed.add_field(name="Запрошено очков", value=f"**{self.amount:,}** 💰",     inline=False)
            archive_embed.add_field(name="ID запроса",      value=f"`{self.request_id}`",         inline=False)
            archive_embed.add_field(name="Офицер",          value=interaction.user.mention,       inline=False)
            archive_embed.add_field(name="Причина",         value=reason_text,                    inline=False)
            archive_embed.add_field(name="Дата",            value=current_date_str,               inline=False)
            archive_embed.set_footer(text="Архив отклонённых запросов на взнос")
            if screenshot_file:
                archive_embed.set_image(url=f"attachment://{screenshot_file.filename}")
                await archive_channel.send(embed=archive_embed, file=screenshot_file)
            else:
                await archive_channel.send(embed=archive_embed)

        # Notify the player in the request channel – this message stays as the only
        await interaction.response.send_message(
            f"❌ <@{self.player_id}>, ваш запрос на пожертвование **{self.amount:,}** очков "
            f"(ID: `{self.request_id}`) был **отклонён** офицером {interaction.user.mention}.\n"
            f"**Причина:** {reason_text}\n"
            f"*Очки не были начислены. Если у вас есть вопросы — обратитесь к офицерам гильдии.*"
        )

        # Delete the original request (embed + screenshot) so that only the final
        # rejection message remains in the channel
        try:
            await interaction.message.delete()
        except discord.HTTPException:
            pass


class TopupConfirmView(View):
    """
    Persistent confirm/reject view for top-ups.
    timeout=None + static custom_ids: the buttons keep working after a restart.
    The request data is read back from the embed fields.
    Idempotency: finance_logs is checked for the request ID.
    """
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="✅ Подтвердить пополнение",
        style=discord.ButtonStyle.success,
        custom_id="btn_confirm_topup"
    )
    async def confirm_topup(self, interaction: discord.Interaction, button: Button):
        if not is_officer_member(interaction.user):
            return await interaction.response.send_message(
                "❌ У вас нет прав офицера для подтверждения этого пополнения!", ephemeral=True
            )

        embed = interaction.message.embeds[0] if interaction.message.embeds else None
        parsed = parse_request_fields(embed)
        if not parsed:
            return await interaction.response.send_message(
                "❌ Не удалось разобрать данные запроса из сообщения!", ephemeral=True
            )
        player_id, amount, request_id = parsed

        # Idempotency: check the database
        already = await db.execute(
            "SELECT 1 FROM finance_logs WHERE action = ? LIMIT 1",
            (f"TOPUP_SUCCESS (ID: {request_id})",),
            fetch="one"
        )
        if already:
            return await interaction.response.send_message(
                "❌ Этот запрос уже был обработан!", ephemeral=True
            )

        # A rejected request cannot be confirmed
        rejected = await db.execute(
            "SELECT 1 FROM finance_logs WHERE action = ? LIMIT 1",
            (f"TOPUP_REJECTED (ID: {request_id})",),
            fetch="one"
        )
        if rejected:
            return await interaction.response.send_message(
                "❌ Этот запрос был ранее отклонён!", ephemeral=True
            )

        button.disabled = True
        button.label = "✅ Баланс пополнен"
        button.style = discord.ButtonStyle.secondary
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)

        # Take the screenshot from the request message BEFORE deleting it
        screenshot_file = None
        if interaction.message.attachments:
            try:
                screenshot_file = await interaction.message.attachments[0].to_file()
            except discord.HTTPException:
                screenshot_file = None

        uid = str(player_id)
        await db.add_points(uid, amount)
        await db.add_finance_log(
            get_now().strftime('%Y-%m-%d %H:%M:%S'),
            player_id,
            f"TOPUP_SUCCESS (ID: {request_id})",
            amount,
            interaction.user.id
        )

        # Log the confirmation to the archive channel (+ screenshot)
        archive_channel = interaction.guild.get_channel(config.WITHDRAW_ARCHIVE_LOGS_CHANNEL_ID)
        if archive_channel:
            archive_embed = discord.Embed(
                title="✅ ПОЖЕРТВОВАНИЕ ПОДТВЕРЖДЕНО",
                color=discord.Color.green()
            )
            archive_embed.add_field(name="Игрок",      value=f"<@{player_id}>",              inline=False)
            archive_embed.add_field(name="Сумма",      value=f"**{amount:,}** 💰",           inline=False)
            archive_embed.add_field(name="ID запроса", value=f"`{request_id}`",               inline=False)
            archive_embed.add_field(name="Офицер",     value=interaction.user.mention,        inline=False)
            archive_embed.add_field(name="Дата",       value=get_now().strftime('%Y-%m-%d %H:%M:%S'), inline=False)
            archive_embed.set_footer(text="Архив подтверждённых запросов на взнос")
            if screenshot_file:
                archive_embed.set_image(url=f"attachment://{screenshot_file.filename}")
                await archive_channel.send(embed=archive_embed, file=screenshot_file)
            else:
                await archive_channel.send(embed=archive_embed)

        # Delete the original request (embed + screenshot)
        try:
            await interaction.message.delete()
        except discord.HTTPException:
            pass

        # The only message that stays in the channel
        await interaction.channel.send(
            f"🎉 **Пополнение завершено!** Офицер {interaction.user.mention} подтвердил взнос "
            f"**{amount:,}** очков для <@{player_id}> (ID: `{request_id}`)."
        )

    @discord.ui.button(
        label="❌ Отклонить",
        style=discord.ButtonStyle.danger,
        custom_id="btn_reject_topup"
    )
    async def reject_topup(self, interaction: discord.Interaction, button: Button):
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
            (f"TOPUP_SUCCESS (ID: {request_id})",),
            fetch="one"
        )
        if already_done:
            return await interaction.response.send_message(
                "❌ Этот запрос уже был подтверждён!", ephemeral=True
            )

        already_rejected = await db.execute(
            "SELECT 1 FROM finance_logs WHERE action = ? LIMIT 1",
            (f"TOPUP_REJECTED (ID: {request_id})",),
            fetch="one"
        )
        if already_rejected:
            return await interaction.response.send_message(
                "❌ Этот запрос уже был отклонён ранее!", ephemeral=True
            )

        # Record the rejection in the database BEFORE opening the modal
        # (protects against a second click while the modal is open)
        await db.add_finance_log(
            get_now().strftime('%Y-%m-%d %H:%M:%S'),
            player_id,
            f"TOPUP_REJECTED (ID: {request_id})",
            0,
            interaction.user.id
        )

        await interaction.response.send_modal(
            TopupRejectModal(player_id, amount, request_id)
        )


class TopupAmountModal(Modal):
    """Modal asking for the top-up amount."""
    def __init__(self):
        super().__init__(title="Запрос на пожертвование")
        self.amount_input = TextInput(
            label="Какую сумму очков вы хотите пожертвовать?",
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

        await interaction.response.send_message(
            f"📎 Теперь прикрепите **скриншот перевода серебра** обычным сообщением в этом канале "
            f"(в течение 2 минут), сумма запроса: **{amount:,}** 💰",
            ephemeral=True
        )

        def check(m: discord.Message):
            return (
                    m.author.id == interaction.user.id
                    and m.channel.id == interaction.channel.id
                    and len(m.attachments) > 0
            )

        try:
            msg = await interaction.client.wait_for("message", check=check, timeout=120)
        except asyncio.TimeoutError:
            return await interaction.followup.send(
                "❌ Время ожидания скриншота истекло. Создайте запрос заново и приложите скриншот.",
                ephemeral=True
            )

        request_id = f"{interaction.user.id}_{int(time.time())}"
        current_date_str = get_now().strftime('%Y-%m-%d %H:%M:%S')
        ext = msg.attachments[0].filename.rsplit(".", 1)[-1] if "." in msg.attachments[0].filename else "png"
        screenshot_file = await msg.attachments[0].to_file(filename=f"proof_{request_id}.{ext}")

        embed = discord.Embed(title="💰 Запрос на пожертвование", color=discord.Color.gold())
        embed.add_field(name="Игрок",      value=interaction.user.mention, inline=False)
        embed.add_field(name="Сумма",      value=f"**{amount:,}** 💰",     inline=False)
        embed.add_field(name="ID запроса", value=f"`{request_id}`",        inline=False)
        embed.add_field(name="Дата",       value=current_date_str,         inline=False)
        embed.set_image(url=f"attachment://{screenshot_file.filename}")
        embed.set_footer(text="✅ Подтвердить пополнение | ❌ Отклонить")

        logs_channel = interaction.client.get_channel(config.TOPUP_LOGS_CHANNEL_ID)
        if logs_channel:
            view = TopupConfirmView()
            await logs_channel.send(embed=embed, view=view, file=screenshot_file)

        try:
            await msg.delete()
        except discord.HTTPException:
            pass

        await interaction.followup.send(
            f"✅ Запрос на взнос создан! ID транзакции: `{request_id}`. Ожидайте подтверждения офицера.",
            ephemeral=True
        )


class TopupStartView(View):
    """Persistent button in the top-up channel."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="💰 Создать запрос на пожертвование",
        style=discord.ButtonStyle.primary,
        custom_id="btn_start_topup"
    )
    async def start_topup(self, interaction: discord.Interaction, button: Button):
        await interaction.response.send_modal(TopupAmountModal())


class TopupCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(name="инфо_пополнить", description="Разместить постоянную кнопку запроса на пополнение")
    @is_officer()
    async def send_topup_info(self, ctx: commands.Context):
        if ctx.channel.id != config.TOPUP_CHANNEL_ID:
            return await ctx.send(
                f"❌ Эту команду нужно использовать только в канале пополнения: <#{config.TOPUP_CHANNEL_ID}>"
            )

        embed = discord.Embed(
            title="🏦 СИСТЕМА ПООЩРЕНИЯ ИГРОКОВ ЗА ВКЛАД В ГИЛЬДИЮ",
            description=(
                "Здесь вы можете добровольно пожертвовать на развитие сообщества.\n\n"
                "**Как это работает:**\n"
                "1️⃣ Нажмите кнопку **«Создать запрос»** ниже.\n"
                "2️⃣ В открывшемся окне введите желаемую сумму пожертвования.\n"
                "3️⃣ Прикрепите скриншот перевода серебра следующим сообщением.\n"
                "4️⃣ Офицеры увидят ваш запрос и подтвердят его.\n\n"
                "⚠️ **Дисклеймер:** Мы не продаём игровые ценности за реальные деньги. "
                "В благодарность за поддержку начисляются Очки Лояльности — они не имеют "
                "денежной стоимости и не могут быть обналичены. "
                "Все операции — внутреннее распределение ресурсов гильдии в рамках правил Albion Online."
            ),
            color=discord.Color.gold()
        )
        embed.set_footer(text="Система Лояльности")

        await ctx.send(embed=embed, view=TopupStartView())
        try:
            await ctx.message.delete()
        except discord.HTTPException:
            pass

    @commands.command(name="пополнить")
    async def topup_text_cmd(self, ctx: commands.Context, amount: int):
        """Alternative to the button: !пополнить <amount> with an attached screenshot."""
        if ctx.channel.id != config.TOPUP_CHANNEL_ID:
            return await ctx.send(f"❌ Эта команда работает только в канале <#{config.TOPUP_CHANNEL_ID}>!")

        if amount <= 0:
            return await ctx.send("❌ Сумма должна быть больше 0!")

        if not ctx.message.attachments:
            return await ctx.send("❌ Прикрепите скриншот перевода серебра вместе с командой!")

        request_id = f"{ctx.author.id}_{int(time.time())}"
        current_date_str = get_now().strftime('%Y-%m-%d %H:%M:%S')
        ext = ctx.message.attachments[0].filename.rsplit(".", 1)[-1] if "." in ctx.message.attachments[0].filename else "png"
        screenshot_file = await ctx.message.attachments[0].to_file(filename=f"proof_{request_id}.{ext}")

        embed = discord.Embed(title="💰 Запрос на пожертвование", color=discord.Color.gold())
        embed.add_field(name="Игрок",      value=ctx.author.mention,   inline=False)
        embed.add_field(name="Сумма",      value=f"**{amount:,}** 💰", inline=False)
        embed.add_field(name="ID запроса", value=f"`{request_id}`",    inline=False)
        embed.add_field(name="Дата",       value=current_date_str,     inline=False)
        embed.set_image(url=f"attachment://{screenshot_file.filename}")
        embed.set_footer(text="✅ Подтвердить пополнение | ❌ Отклонить")

        logs_channel = self.bot.get_channel(config.TOPUP_LOGS_CHANNEL_ID)
        if logs_channel:
            view = TopupConfirmView()
            await logs_channel.send(embed=embed, view=view, file=screenshot_file)

        confirm_msg = await ctx.send(
            f"✅ Запрос на пожертвование создан! ID: `{request_id}`. Ожидайте подтверждения офицера."
        )
        await asyncio.sleep(6)
        try:
            await confirm_msg.delete()
        except discord.HTTPException:
            pass

        try:
            await ctx.message.delete()
        except discord.HTTPException:
            pass


async def setup(bot):
    bot.add_view(TopupConfirmView())
    bot.add_view(TopupStartView())
    await bot.add_cog(TopupCog(bot))