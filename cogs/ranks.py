"""Purchasable ranks: a player pays loyalty points to move to the next rank role."""

import asyncio

import discord
from discord.ext import commands

import config
import database as db
from utils import get_now


def current_rank_index(role_ids) -> int:
    """Index of the player's rank in RANKS_CONFIG, or -1 without a rank."""
    ids = set(role_ids)
    for i, rank in enumerate(config.RANKS_CONFIG):
        if rank["role_id"] in ids:
            return i
    return -1


class RankUpConfirmView(discord.ui.View):
    def __init__(self, member: discord.Member, rank_index: int, cost: int, original_message: discord.Message):
        super().__init__(timeout=60)
        self.member = member
        self.rank_index = rank_index
        self.cost = cost
        self.original_message = original_message
        self.is_used = False

    async def cleanup(self):
        try:
            await self.original_message.delete()
        except discord.HTTPException:
            pass

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.member.id:
            await interaction.response.send_message("❌ Это не ваша кнопка!", ephemeral=True)
            return False
        if self.is_used:
            await interaction.response.send_message("❌ Этот запрос уже был обработан!", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Повысить ранг", style=discord.ButtonStyle.success, emoji="⬆️")
    async def confirm_rank_up(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.is_used = True  # set first: a double click must not pay twice
        # defer() before any database call – waiting for db_lock could exceed
        # Discord's 3-second deadline and kill the interaction token.
        await interaction.response.defer(ephemeral=True)

        next_role = interaction.guild.get_role(config.RANKS_CONFIG[self.rank_index + 1]["role_id"])
        if next_role is None:
            self.is_used = False
            return await interaction.followup.send("❌ Ошибка: роль следующего ранга не найдена.", ephemeral=True)

        # Atomic debit (WHERE points >= ?) – the balance can never go negative.
        if not await db.spend_points(self.member.id, self.cost):
            self.is_used = False
            balance = await db.get_balance(self.member.id)
            return await interaction.followup.send(
                f"❌ Недостаточно очков лояльности! Нужно: {self.cost:,}, у вас: {balance:,}", ephemeral=True)
        await db.add_finance_log(get_now().strftime("%Y-%m-%d %H:%M"), self.member.id, "RANK_UP_PAYMENT",
                                 self.cost, "SYSTEM")

        try:
            await self.member.add_roles(next_role)
            current_role = interaction.guild.get_role(config.RANKS_CONFIG[self.rank_index]["role_id"])
            if current_role:
                await self.member.remove_roles(current_role)
        except discord.HTTPException:
            # Role change failed (e.g. missing permission): refund, the player must not lose points.
            await db.add_points(self.member.id, self.cost)
            await db.add_finance_log(get_now().strftime("%Y-%m-%d %H:%M"), self.member.id, "RANK_UP_REFUND",
                                     self.cost, "SYSTEM")
            return await interaction.followup.send("❌ Не удалось выдать роль. Очки возвращены.", ephemeral=True)

        button.disabled = True
        button.label = "✅ Ранг повышен"
        button.style = discord.ButtonStyle.secondary
        await interaction.message.edit(view=self)
        await interaction.followup.send(f"🎉 Поздравляем! Вы повышены до ранга **{next_role.name}**!\n"
                                        f"Списано: **{self.cost:,}** очков лояльности", ephemeral=False)
        await asyncio.sleep(3)
        await self.cleanup()

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.danger, emoji="❌")
    async def cancel_rank_up(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.is_used = True
        await interaction.response.send_message("❌ Повышение ранга отменено.", ephemeral=True)
        await self.cleanup()


class RanksCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(name="повысить", description="Повысить свой ранг (платно, в канале повышений)")
    async def rank_up_cmd(self, ctx: commands.Context):
        if ctx.channel.id != config.RANKUP_CHANNEL_ID:
            return await ctx.send(f"❌ Эта команда работает только в канале <#{config.RANKUP_CHANNEL_ID}>!")
        member = ctx.author
        index = current_rank_index(r.id for r in member.roles)
        if index == -1:
            return await ctx.send("❌ У вас нет ранга! Обратитесь к офицеру.")
        if index + 1 >= len(config.RANKS_CONFIG):
            return await ctx.send("❌ У вас уже максимальный ранг!")

        cost = config.RANK_UP_COSTS[index]
        balance = await db.get_balance(member.id)
        current_role = ctx.guild.get_role(config.RANKS_CONFIG[index]["role_id"])
        next_role = ctx.guild.get_role(config.RANKS_CONFIG[index + 1]["role_id"])

        embed = discord.Embed(title="🎖️ Повышение ранга",
                              description=f"**{member.display_name}**, вы хотите повысить свой ранг?",
                              color=discord.Color.gold() if balance >= cost else discord.Color.red())
        embed.add_field(name="📊 Текущий ранг", value=f"`{current_role.name if current_role else '?'}`", inline=True)
        embed.add_field(name="⬆️ Следующий ранг", value=f"`{next_role.name if next_role else '?'}`", inline=True)
        embed.add_field(name="💰 Ваш баланс", value=f"**{balance:,}** 💰", inline=True)
        embed.add_field(name="💸 Стоимость", value=f"**{cost:,}** 💰", inline=True)
        embed.add_field(name="📈 Останется после",
                        value=f"**{balance - cost:,}** 💰" if balance >= cost else "❌ Недостаточно средств", inline=True)

        # A prefix command cannot send ephemeral messages, so the panel is public
        # and removed after use.
        msg = await ctx.send(embed=embed)
        await msg.edit(view=RankUpConfirmView(member, index, cost, msg))
        try:
            await ctx.message.delete()
        except discord.HTTPException:
            pass


async def setup(bot):
    await bot.add_cog(RanksCog(bot))
