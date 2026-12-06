"""
Compensation requests: a player asks for a refund of in-game losses
(with screenshots); an officer confirms or rejects with a reason.
Confirmed amounts are credited as loyalty points.
"""

import discord
from discord.ext import commands

import config
import database as db
from utils import get_now, is_officer_member, parse_request_description


async def send_compensation_log(guild: discord.Guild, status: str, user: discord.Member,
                                officer: discord.Member, amount: int, compensation_id: str,
                                files: list = None, reason: str = None):
    """
    One log entry per compensation request: confirmations and rejections go
    to the same channel (DONATION_LOG_CHANNEL_ID) in the same style,
    as one message together with the screenshots.
    status: "confirmed" | "rejected"
    """
    channel = guild.get_channel(config.DONATION_LOG_CHANNEL_ID)
    if not channel:
        return

    is_confirmed = status == "confirmed"
    embed = discord.Embed(
        title=f"🏛️ Компенсация — {'ПОДТВЕРЖДЕНО' if is_confirmed else 'ОТКЛОНЕНО'}",
        color=discord.Color.green() if is_confirmed else discord.Color.red()
    )
    embed.add_field(name="Сумма запроса", value=f"{amount:,} 💰", inline=False)
    embed.add_field(name="Игрок", value=user.mention if user else "—", inline=True)
    embed.add_field(name="Офицер", value=officer.mention, inline=True)
    if not is_confirmed:
        embed.add_field(name="Причина отклонения", value=reason or "Причина не указана", inline=False)
    embed.add_field(name="Компенсация ID", value=f"`{compensation_id}`", inline=False)
    embed.add_field(name="Дата", value=get_now().strftime('%Y-%m-%d %H:%M:%S'), inline=False)

    try:
        await channel.send(embed=embed)
        if files:
            for i in range(0, len(files), 10):
                await channel.send(files=files[i:i + 10])
    except discord.HTTPException:
        pass


class CompensationRejectModal(discord.ui.Modal, title="Отклонение запроса"):
    """Modal asking for the rejection reason."""
    reason = discord.ui.TextInput(
        label="Причина отклонения",
        placeholder="Например: некорректные скриншоты, неверная сумма...",
        required=False,
        max_length=500,
        style=discord.TextStyle.paragraph,
    )

    def __init__(self, user_id: int, amount: int, compensation_id: str):
        super().__init__()
        self.user_id = user_id
        self.amount = amount
        self.compensation_id = compensation_id

    async def on_submit(self, interaction: discord.Interaction):
        reason_text = self.reason.value.strip() or "Причина не указана"
        request_message = interaction.message

        # Take the screenshots of THIS request (this message) before deleting it
        screenshots = []
        if request_message and request_message.attachments:
            try:
                screenshots = [await att.to_file() for att in request_message.attachments]
            except discord.HTTPException:
                screenshots = []

        member = interaction.guild.get_member(self.user_id)
        await send_compensation_log(
            interaction.guild, "rejected",
            user=member, officer=interaction.user,
            amount=self.amount, compensation_id=self.compensation_id,
            files=screenshots, reason=reason_text
        )

        # Delete only this request's message – other requests in the channel stay
        if request_message:
            try:
                await request_message.delete()
            except discord.HTTPException:
                pass

        # Notify the player – this message is the only trace of the request left
        notify_msg = (
            f"❌ <@{self.user_id}>, ваш запрос на компенсацию **{self.amount:,}** очков "
            f"(ID: `{self.compensation_id}`) был **отклонён** офицером {interaction.user.mention}.\n"
            f"**Причина:** {reason_text}"
        )
        await interaction.response.send_message(notify_msg)


class CompensationConfirmView(discord.ui.View):
    """
    Persistent confirm/reject view for compensations.
    timeout=None + static custom_ids: the buttons keep working after a restart.
    The request data is read back from the embed.
    Idempotency: finance_logs is checked for the request ID.
    """
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="✅ Выдать компенсацию",
        style=discord.ButtonStyle.success,
        custom_id="persistent:compensate_confirm"
    )
    async def confirm_compensation(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_officer_member(interaction.user):
            return await interaction.response.send_message(
                "❌ Только офицеры могут выдавать компенсации!", ephemeral=True
            )

        embed = interaction.message.embeds[0] if interaction.message.embeds else None
        parsed = parse_request_description(embed)
        if not parsed:
            return await interaction.response.send_message(
                "❌ Не удалось прочитать данные запроса из сообщения!", ephemeral=True
            )
        user_id, amount, compensation_id = parsed

        # Idempotency: check the database, not an in-memory flag
        already = await db.execute(
            "SELECT 1 FROM finance_logs WHERE action = ? LIMIT 1",
            (f"COMPENSATION (ID: {compensation_id})",),
            fetch="one"
        )
        if already:
            return await interaction.response.send_message(
                "❌ Эта компенсация уже была выдана!", ephemeral=True
            )

        # Disable the button immediately, before writing to the database
        button.disabled = True
        button.label = "✅ Компенсация выдана"
        button.style = discord.ButtonStyle.secondary
        # Disable the reject button too, so both cannot be pressed
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)

        # Take the screenshots of THIS request (this message) before deleting it
        screenshots = []
        if interaction.message.attachments:
            try:
                screenshots = [await att.to_file() for att in interaction.message.attachments]
            except discord.HTTPException:
                screenshots = []

        uid = str(user_id)
        await db.add_points(uid, amount)
        await db.add_finance_log(
            get_now().strftime('%Y-%m-%d %H:%M'),
            uid,
            f"COMPENSATION (ID: {compensation_id})",
            amount,
            interaction.user.id
        )

        member = interaction.guild.get_member(user_id)
        await send_compensation_log(
            interaction.guild, "confirmed",
            user=member, officer=interaction.user,
            amount=amount, compensation_id=compensation_id,
            files=screenshots
        )

        # Delete only this request's message – other requests in the channel stay
        try:
            await interaction.message.delete()
        except discord.HTTPException:
            pass

        await interaction.channel.send(
            f"✅ Компенсация **{amount:,}** очков лояльности выдана <@{user_id}>! "
            f"Подтвердил: {interaction.user.mention}"
        )

    @discord.ui.button(
        label="❌ Отклонить",
        style=discord.ButtonStyle.danger,
        custom_id="persistent:compensate_reject"
    )
    async def reject_compensation(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_officer_member(interaction.user):
            return await interaction.response.send_message(
                "❌ Только офицеры могут отклонять запросы!", ephemeral=True
            )

        embed = interaction.message.embeds[0] if interaction.message.embeds else None
        parsed = parse_request_description(embed)
        if not parsed:
            return await interaction.response.send_message(
                "❌ Не удалось прочитать данные запроса из сообщения!", ephemeral=True
            )
        user_id, amount, compensation_id = parsed

        # Already paid out -> cannot be rejected any more
        already = await db.execute(
            "SELECT 1 FROM finance_logs WHERE action = ? LIMIT 1",
            (f"COMPENSATION (ID: {compensation_id})",),
            fetch="one"
        )
        if already:
            return await interaction.response.send_message(
                "❌ Эта компенсация уже была выдана, отклонить её нельзя!", ephemeral=True
            )

        # Open the reason modal – it also sends the notification
        modal = CompensationRejectModal(user_id, amount, compensation_id)
        # Pass interaction.message so it can be deleted after submit
        modal.interaction_message = interaction.message
        await interaction.response.send_modal(modal)


class CompensationsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.command(name="компенс", aliases=["Компенс"])
    async def compensation_request(self, ctx, amount: int):
        """Create a compensation request (compensation channel only, screenshot required)."""
        parent_id = ctx.channel.parent_id if isinstance(ctx.channel, discord.Thread) else ctx.channel.id
        if parent_id != config.COMPENSATION_CHANNEL_ID:
            return await ctx.send(
                f"❌ Эта команда работает только в канале <#{config.COMPENSATION_CHANNEL_ID}>!",
                ephemeral=True
            )

        if amount <= 0:
            return await ctx.send("❌ Сумма компенсации должна быть больше 0!", ephemeral=True)

        if amount > 100_000_000:
            return await ctx.send(
                "❌ Максимальная сумма компенсации: 100,000,000 очков лояльности!", ephemeral=True
            )

        if not ctx.message.attachments:
            return await ctx.send(
                "❌ Вы должны прикрепить скриншоты/доказательства к сообщению!", ephemeral=True
            )

        compensation_id = f"{ctx.author.id}_{int(get_now().timestamp())}"

        embed = discord.Embed(
            title="📝 Запрос на компенсацию",
            description=(
                f"**Игрок:** {ctx.author.mention}\n"
                f"**Сумма:** {amount:,} 💰\n"
                f"**ID запроса:** `{compensation_id}`"
            ),
            color=discord.Color.blue()
        )
        embed.add_field(name="📅 Дата", value=get_now().strftime('%Y-%m-%d %H:%M:%S'), inline=False)

        attachments = ctx.message.attachments
        if len(attachments) > 10:
            embed.add_field(
                name="⚠️ Внимание",
                value=f"Прикреплено {len(attachments)} файлов, к сообщению добавлены только первые 10.",
                inline=False
            )
            attachments = attachments[:10]
        embed.set_footer(text="Офицер: нажмите ✅ для выдачи или ❌ для отклонения")

        files = [await att.to_file() for att in attachments]

        view = CompensationConfirmView()
        # The whole request (data + screenshots) is ONE message, so that on confirm/
        # reject exactly this message can be deleted without touching other requests.
        await ctx.send(embed=embed, view=view, files=files)

        try:
            await ctx.message.delete()
        except discord.HTTPException:
            pass


async def setup(bot):
    bot.add_view(CompensationConfirmView())
    await bot.add_cog(CompensationsCog(bot))