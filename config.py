"""
Runtime configuration.

* The bot token comes from the environment (or a local ``.env`` file).
* Server-specific IDs (guild, roles, channels) and tuning values come from a
  JSON file, so no real IDs are ever committed. Copy
  ``guild_config.example.json`` to ``guild_config.json`` and fill it in.
  A different file can be selected with the ``GUILD_CONFIG`` variable.
"""

import json
import os
from datetime import timedelta, timezone
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # python-dotenv is optional
    pass

BASE_DIR = Path(__file__).resolve().parent

# --- Secrets -------------------------------------------------------------------
# Never hard-code the token. Set DISCORD_TOKEN in the environment or in .env.
TOKEN = os.environ.get("DISCORD_TOKEN", "")


# --- Server configuration -----------------------------------------------------------
def _load_guild_config() -> dict:
    path = Path(os.environ.get("GUILD_CONFIG", BASE_DIR / "guild_config.json"))
    if not path.exists():
        raise FileNotFoundError(
            f"Server configuration not found: {path}\n"
            "Copy guild_config.example.json to guild_config.json and enter your IDs."
        )
    with path.open(encoding="utf-8") as f:
        return json.load(f)


_cfg = _load_guild_config()
_roles = _cfg["roles"]
_channels = _cfg["channels"]
_settings = _cfg.get("settings", {})

GUILD_ID: int = _cfg["guild_id"]
# The guild master's finance record doubles as the guild treasury.
GUILD_MASTER_ID: int = _cfg["guild_master_id"]

# Fixed UTC offset used for month boundaries and scheduled tasks (MSK = +3).
TZ = timezone(timedelta(hours=_cfg.get("utc_offset_hours", 3)))

# Roles
OFFICER_ROLE_ID: int = _roles["officer"]
ROLE_RL_ID: int = _roles["raid_leader"]
ROLE_MEMBER_ID: int = _roles["member"]
ROLE_PRIME_ID: int = _roles["prime"]
ROLE_RECRUITER_ID: int = _roles["recruiter"]
ROLE_RENTOR_ID: int = _roles["rentor"]
ROLE_VACATION_ID: int = _roles["vacation"]

# Service channels
BOT_LOGS_CHANNEL_ID: int = _channels["bot_logs"]
REPORT_CHANNEL_ID: int = _channels["reports"]
CONTROL_PANEL_CHANNEL_ID: int = _channels.get("control_panel", 0)
COMPENSATION_CHANNEL_ID: int = _channels["compensation"]
DONATION_LOG_CHANNEL_ID: int = _channels["donation_logs"]
RANKUP_CHANNEL_ID: int = _channels["rankup"]
TOPUP_CHANNEL_ID: int = _channels["topup"]
TOPUP_LOGS_CHANNEL_ID: int = _channels["topup_logs"]
WITHDRAW_CHANNEL_ID: int = _channels["withdraw"]
WITHDRAW_LOGS_CHANNEL_ID: int = _channels["withdraw_logs"]
WITHDRAW_ARCHIVE_LOGS_CHANNEL_ID: int = _channels["withdraw_archive_logs"]

# Activity channels: a post that tags enough players counts as a group event.
#   name      – database column name (latin; never rename an existing one)
#   label     – caption in reports and buttons
#   points    – activity points for every tagged player
#   min_party – tags needed for the post to count (default: MIN_PARTY_SIZE)
CHANNELS_CONFIG: dict[int, dict] = {
    ch["id"]: {k: v for k, v in ch.items() if k != "id"}
    for ch in _cfg["activity_channels"]
}

# Channels that were removed but still appear in old archives (column -> label).
LEGACY_CHANNELS: dict[str, str] = _cfg.get("legacy_channels", {})

# Purchasable ranks, lowest first. RANK_UP_COSTS[i] = price of rank i -> i + 1.
RANKS_CONFIG: list[dict] = [{"role_id": rid} for rid in _cfg.get("rank_role_ids", [])]
RANK_UP_COSTS: dict[int, int] = dict(enumerate(_cfg.get("rank_up_costs", [])))

# Tuning values
BASE_PASS_MARK: int = _settings.get("base_pass_mark", 45)
MIN_PARTY_SIZE: int = _settings.get("min_party_size", 4)
MIN_TRANSFER_AMOUNT: int = _settings.get("min_transfer_amount", 100_000)
TRANSFER_COMMISSION: float = _settings.get("transfer_commission", 0.05)
DB_NAME: str = _settings.get("db_name", "guild_stats.db")
ARCHIVE_DIR: str = _settings.get("archive_dir", "archives")


def find_activity_channel(query: str) -> int | None:
    """Return the activity channel ID whose name or label matches ``query``."""
    q = query.strip().lower()
    for cid, ch in CHANNELS_CONFIG.items():
        if q in (ch["name"].lower(), ch["label"].lower()):
            return cid
    return None
