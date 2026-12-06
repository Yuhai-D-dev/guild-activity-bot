"""Player finances: own balance and transfers of loyalty points between players."""

import discord
from discord import app_commands
from discord.ext import commands

import config
import database as db
from utils import get_now


def split_commission(amount: int, rate: float = None) -> tuple[int, int]:
    """(amount the receiver gets, commission for the treasury). The commission is rounded down."""
    rate = config.TRANSFER_COMMISSION if rate is None else rate
    commission = int(amount * rate)
    return amount - commission, commission


class FinancesCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(name="баланс", description="Показать свой баланс очков лояльности",
                             aliases=["финансы"])
    async def balance(self, ctx: commands.Context):
        points = await db.get_balance(ctx.author.id)
        embed = discord.Embed(title=f"💰 Баланс: {ctx.author.display_name}",
                              description=f"Очки лояльности: **{points:,}**", color=discord.Color.blue())
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="перевести",
                             description="Передать очки лояльности другому игроку (комиссия уходит в казну)")
    @app_commands.describe(member="Кому передать", amount="Сумма перевода")
    async def transfer_points(self, ctx: commands.Context, member: discord.Member, amount: int):
        if amount < config.MIN_TRANSFER_AMOUNT:
            return await ctx.send(f"❌ Минимальная сумма перевода: **{config.MIN_TRANSFER_AMOUNT:,}** очков лояльности!")
        if member.id == ctx.author.id:
            return await ctx.send("❌ Нельзя передать очки самому себе!")
        if member.bot:
            return await ctx.send("❌ Нельзя передавать очки ботам!")

        received, commission = split_commission(amount)
        ok = await db.transfer_points(ctx.author.id, member.id, amount, commission,
                                      get_now().strftime("%Y-%m-%d %H:%M"), ctx.author.name, member.name)
        if not ok:
            return await ctx.send(f"❌ Недостаточно очков лояльности! У вас: **{await db.get_balance(ctx.author.id):,}**")

        rate = f"{config.TRANSFER_COMMISSION:.0%}"
        embed = discord.Embed(title="💰 Перевод очков лояльности",
                              description=f"**{ctx.author.display_name}** → **{member.display_name}**",
                              color=discord.Color.green())
        embed.add_field(name="📤 Отправлено", value=f"{amount:,} 💰", inline=True)
        embed.add_field(name="📥 Получено", value=f"{received:,} 💰", inline=True)
        embed.add_field(name=f"🏛️ Комиссия ({rate})", value=f"{commission:,} 💰", inline=True)
        embed.add_field(name="💳 Ваш баланс", value=f"{await db.get_balance(ctx.author.id):,} 💰", inline=False)
        embed.set_footer(text=f"Комиссия {rate} уходит в казну гильдии")
        await ctx.send(embed=embed)


async def setup(bot):
    await bot.add_cog(FinancesCog(bot))
