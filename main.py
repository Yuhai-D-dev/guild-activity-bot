"""Entry point: logging, bot class, extension loading and global error handlers."""

import importlib
import logging
import os
import sys
import traceback
from logging.handlers import RotatingFileHandler

import discord
from discord.ext import commands

import config
import database as db

log = logging.getLogger("bot")

EXTENSIONS = [
    "cogs.scanner",
    "cogs.month_cycle",
    "cogs.admin",
    "cogs.finances",
    "cogs.ranks",
    "cogs.compensations",
    "cogs.withdraw",
    "cogs.topup",
    "cogs.help",
]

# Views with timeout=None and static custom_ids must be registered before the
# first gateway event, otherwise their buttons stop responding after a restart.
PERSISTENT_VIEWS = [
    ("cogs.withdraw", "WithdrawConfirmView"),
    ("cogs.withdraw", "WithdrawStartView"),
    ("cogs.topup", "TopupConfirmView"),
    ("cogs.topup", "TopupStartView"),
    ("cogs.compensations", "CompensationConfirmView"),
    ("cogs.admin", "PrivateStatsView"),
]


def setup_logging():
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    file_handler = RotatingFileHandler("bot.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    console = logging.StreamHandler(sys.stdout)
    for handler in (file_handler, console):
        handler.setFormatter(fmt)
    logging.basicConfig(level=logging.INFO, handlers=[file_handler, console])
    logging.getLogger("discord").setLevel(logging.WARNING)


class GuildActivityBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True          # member list, roles, on_member_update
        intents.message_content = True  # reading tags in event posts and text commands
        super().__init__(command_prefix="!", intents=intents, help_command=None)

    async def setup_hook(self):
        """Runs once, before the connection to the Discord gateway."""
        os.makedirs(config.ARCHIVE_DIR, exist_ok=True)
        for column in await db.init_db():
            log.info("Added activity column: %s", column)

        for ext in EXTENSIONS:
            try:
                await self.load_extension(ext)
                log.info("Loaded %s", ext)
            except Exception:
                log.exception("Failed to load %s", ext)

        for module_path, class_name in PERSISTENT_VIEWS:
            try:
                view_cls = getattr(importlib.import_module(module_path), class_name)
                self.add_view(view_cls())
            except Exception:
                log.exception("Persistent view %s not registered", class_name)

        # The control panel needs the admin cog in its constructor.
        admin_cog = self.get_cog("AdminCog")
        if admin_cog:
            from cogs.admin import ControlPanel
            self.add_view(ControlPanel(self, admin_cog))

        try:
            guild = discord.Object(id=config.GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("Synced %d slash commands", len(synced))
        except discord.HTTPException:
            log.exception("Slash command sync failed")


bot = GuildActivityBot()


@bot.event
async def on_ready():
    log.info("Logged in as %s (%s)", bot.user, bot.user.id)
    await bot.change_presence(activity=discord.Game(name="!help"))
    admin_cog = bot.get_cog("AdminCog")
    if config.CONTROL_PANEL_CHANNEL_ID and admin_cog:
        try:
            await admin_cog.ensure_panel_deployed()
        except Exception:
            log.exception("Could not deploy the officer panel")


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, (commands.MissingAnyRole, commands.CheckFailure)):
        msg = "❌ У вас недостаточно прав для выполнения этой команды!"
    elif isinstance(error, commands.MissingRequiredArgument):
        msg = f"❌ Не хватает аргумента: `{error.param.name}`. Проверьте формат команды."
    elif isinstance(error, commands.BadArgument):
        msg = "❌ Неверный формат аргумента (упомяните пользователя через @, а число — цифрами)."
    else:
        original = getattr(error, "original", error)
        log.error("Command %s failed", ctx.command,
                  exc_info=(type(original), original, original.__traceback__))
        msg = "⚠️ Произошла внутренняя ошибка. Подробности записаны в лог."
    try:
        await ctx.send(msg, delete_after=10)
    except discord.HTTPException:
        pass


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: discord.app_commands.AppCommandError):
    if isinstance(error, discord.app_commands.CheckFailure):
        msg = "❌ У вас недостаточно прав для выполнения этой команды!"
    else:
        original = getattr(error, "original", error)
        name = interaction.command.name if interaction.command else "?"
        log.error("Slash command %s failed: %s", name,
                  "".join(traceback.format_exception(type(original), original, original.__traceback__)))
        msg = "⚠️ Произошла внутренняя ошибка. Подробности записаны в лог."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except discord.HTTPException:
        pass


def main():
    setup_logging()
    if not config.TOKEN:
        log.error("DISCORD_TOKEN is not set. Put it into .env (see .env.example).")
        sys.exit(1)
    bot.run(config.TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
