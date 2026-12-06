"""Smoke test: all extensions load and no gambling features are left."""

import asyncio
import importlib
from pathlib import Path

import main


def test_all_extensions_and_views_load(tmp_db):
    async def scenario():
        bot = main.GuildActivityBot()
        for ext in main.EXTENSIONS:
            await bot.load_extension(ext)
        for module, cls in main.PERSISTENT_VIEWS:
            bot.add_view(getattr(importlib.import_module(module), cls)())
        names = {c.name for c in bot.commands}
        for ext in list(bot.extensions):
            await bot.unload_extension(ext)
        await bot.close()
        return names

    names = asyncio.run(scenario())
    assert {"скан", "пересчет", "панель", "перевести"} <= names
    assert not [n for n in names if "кейс" in n or "рулет" in n or "ключ" in n]


def test_gambling_modules_are_gone():
    cogs = Path(main.__file__).parent / "cogs"
    assert not (cogs / "cases.py").exists()
    assert not (cogs / "roulette.py").exists()
