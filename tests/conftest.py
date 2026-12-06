"""Test setup: the example configuration and a fresh database per test."""

import asyncio
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# Must be set before `config` is imported anywhere.
os.environ.setdefault("GUILD_CONFIG", str(ROOT / "guild_config.example.json"))

import config  # noqa: E402
import database as db  # noqa: E402


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    """Empty main database and archive folder in a temporary directory."""
    monkeypatch.setattr(config, "DB_NAME", str(tmp_path / "guild_stats.db"))
    monkeypatch.setattr(config, "ARCHIVE_DIR", str(tmp_path / "archives"))
    # A fresh lock per test: each test runs its own event loop.
    monkeypatch.setattr(db, "db_lock", asyncio.Lock())
    os.makedirs(config.ARCHIVE_DIR)
    db.init_db_sync()
    return config.DB_NAME


@pytest.fixture
def channels():
    """(channel_id, config) of the first two activity channels."""
    items = list(config.CHANNELS_CONFIG.items())
    return items[0], items[1]
