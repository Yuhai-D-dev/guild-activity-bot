"""
Command reference (!help or /help).

Lists ONLY commands that exist in the code. When you add a command to any
cog, add a line here as well – otherwise !help describes features that do
not exist.
"""

import discord
from discord.ext import commands

import config
from utils import is_officer_member


def build_player_embed() -> discord.Embed:
    embed = discord.Embed(title="📖 Справочник команд бота",
                          description="Команды, доступные всем участникам гильдии.", color=discord.Color.blue())
    embed.add_field(name="💱 Очки лояльности", value=(
        "`!баланс` — свой баланс очков лояльности\n"
        f"`!перевести @игрок сумма` — перевод другому игроку (комиссия {config.TRANSFER_COMMISSION:.0%} в казну)"),
        inline=False)
    embed.add_field(name="🎖️ Ранги", value="`!повысить` — купить следующий ранг (в канале повышений)", inline=False)
    embed.add_field(name="📝 Компенсации",
                    value="`!компенс сумма` — запросить компенсацию (со скриншотом, в канале компенсаций)", inline=False)
    embed.add_field(name="🏦 Пополнение и вывод",
                    value="Кнопки в каналах пополнения и вывода — обмен серебра на очки лояльности и обратно",
                    inline=False)
    embed.set_footer(text="Большинство команд работают и как !команда, и как /команда")
    return embed


def build_officer_embed() -> discord.Embed:
    embed = discord.Embed(title="🛠️ Справочник команд офицера",
                          description="Команды ниже требуют роль офицера (или права администратора).",
                          color=discord.Color.orange())
    embed.add_field(name="👮 Панель управления", value=(
        "`!панель` — пульт офицера: скан каждого канала, полный скан, выгрузка Excel\n"
        "`!очки_инфо` — разместить кнопку личной статистики для игроков\n"
        "`!инфо_пополнить` / `!инфо_вывод` — разместить кнопки пополнения и вывода"), inline=False)
    embed.add_field(name="💰 Очки лояльности и казна", value=(
        "`!добавить_сер @игрок сумма` — начислить очки лояльности\n"
        "`!снять_сер @игрок сумма` — списать очки лояльности\n"
        "`!казна` — баланс казны гильдии и сумма балансов игроков"), inline=False)
    embed.add_field(name="📊 Очки активности", value=(
        "`!добавить @игрок очки [ММ.ГГГГ]` / `!отнять @игрок очки [ММ.ГГГГ]` — ручная правка\n"
        "`!добавитьпачке ID_сообщения очки [ММ.ГГГГ]` — начислить всей пати из сообщения-сбора\n"
        "`!пересчитать_очки` — пересчитать текущий месяц по истории Discord (ручные правки сохраняются)\n"
        "`!сбросить_очки_всем` — обнулить активность текущего месяца (с бэкапом)\n"
        "`!все` — синхронизировать участников сервера с базой (роли, ники, даты)"), inline=False)
    return embed


def build_scanner_embed() -> discord.Embed:
    embed = discord.Embed(title="🔍 Сканирование и архивы",
                          description="Учёт активности, архивы и обслуживание базы.", color=discord.Color.dark_teal())
    names = " ".join(f"`{ch['name']}`" for ch in config.CHANNELS_CONFIG.values())
    embed.add_field(name="📡 Сканирование", value=(
        f"`!скан канал` — полный скан канала без задержки. Каналы: {names}\n"
        "`!тест_автоскана` — вручную запустить автоскан всех каналов"), inline=False)
    embed.add_field(name="📂 Архивы", value=(
        "`!бд ММ.ГГГГ` — скачать Excel-архивы за месяц\n"
        "`!создать_архив_месяца ММ.ГГГГ` / `!пересоздать_архив ММ.ГГГГ` — снимок ТЕКУЩЕГО месяца\n"
        "`!обновить ММ.ГГГГ` — пересоздать Excel из архивной базы\n"
        "`!пересчитать_нормы ММ.ГГГГ` — пересчитать нормы в архиве"), inline=False)
    embed.add_field(name="📅 Конец месяца и перерасчёт", value=(
        "Месяц закрывается сам в полночь 1-го числа (если бот был выключен — при запуске). "
        "Прошлый месяц перепроверяется 1-го и 3-го числа, текущий — каждый день в 06:00.\n"
        "`!пересчет ММ.ГГГГ [ММ.ГГГГ ...] [применить]` — сверить месяц(ы) с историей Discord\n"
        "`!статус_месяцев` — архивы, закрытие, перепроверки\n"
        "`!закрыть_месяц` — закрыть прошлый месяц сейчас\n"
        "`!тест_конец_месяца` — проверить готовность автозакрытия (без изменений)"), inline=False)
    embed.add_field(name="🩺 Диагностика БД", value=(
        "`!проверить_бд` — найти проблемы без исправления\n"
        "`!починить_бд` — исправить найденные проблемы (с бэкапом)\n"
        "`!мигрировать_бд` — обновить структуру базы"), inline=False)
    return embed


class HelpCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(name="help", description="Показать справочник команд бота", aliases=["помощь", "команды"])
    async def help_command(self, ctx: commands.Context):
        embeds = [build_player_embed()]
        if is_officer_member(ctx.author):
            embeds += [build_officer_embed(), build_scanner_embed()]
        await ctx.send(embeds=embeds)


async def setup(bot):
    await bot.add_cog(HelpCog(bot))
