"""
Configuration loader.
Edit config.json to change settings — no Python knowledge required.
"""
import json
import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).parent
load_dotenv(BASE_DIR / ".env")

# These are populated by load_config()
BOT_TOKEN: str = ""
OWNER_TG_ID: int = 0
COACH_TG_IDS: list = []
SPREADSHEET_ID: str = ""
CREDENTIALS_PATH: str = ""
INSTAGRAM_URL: str = "https://www.instagram.com/be_the_best_fitness_studio/"
SCHEDULE_FILE: str = ""
RULES_FILES: list = []
PRICELIST_FILES: list = []
TIMEZONE: str = "Europe/Kiev"
VACATION_MODE: bool = False
VACATION_POSTER_FILE: str = ""
PAUSE_MODE: bool = False
PAUSE_POSTER_FILE: str = ""

_TRUTHY = {"yes", "true", "1", "y", "так", "on", "✓", "✔"}


def load_config() -> dict:
    global BOT_TOKEN, OWNER_TG_ID, COACH_TG_IDS, SPREADSHEET_ID
    global CREDENTIALS_PATH, INSTAGRAM_URL, SCHEDULE_FILE, RULES_FILES, PRICELIST_FILES, TIMEZONE
    global VACATION_MODE, VACATION_POSTER_FILE, PAUSE_MODE, PAUSE_POSTER_FILE

    BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
    if not BOT_TOKEN:
        raise ValueError(
            "BOT_TOKEN is not set. Open the .env file and paste your Telegram bot token."
        )

    config_path = BASE_DIR / "config.json"
    if not config_path.exists():
        raise FileNotFoundError(f"config.json not found at {config_path}")

    with open(config_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    owner_env = os.getenv("OWNER_TG_ID", "").strip()
    OWNER_TG_ID = int(owner_env) if owner_env else int(data.get("owner_telegram_id", 0))

    coaches_env = os.getenv("COACH_TG_IDS", "").strip()
    if coaches_env:
        COACH_TG_IDS = [int(x.strip()) for x in coaches_env.split(",") if x.strip()]
    else:
        COACH_TG_IDS = [int(x) for x in data.get("coach_telegram_ids", [])]
    import logging as _log
    _log.getLogger(__name__).info("COACH_TG_IDS loaded: %s (from env: %r)", COACH_TG_IDS, coaches_env)

    sheet_env = os.getenv("SPREADSHEET_ID", "").strip()
    SPREADSHEET_ID = sheet_env if sheet_env else data.get("google_spreadsheet_id", "").strip()
    CREDENTIALS_PATH = str(BASE_DIR / data.get("credentials_file", "credentials.json"))
    INSTAGRAM_URL = data.get("instagram_url", INSTAGRAM_URL)
    TIMEZONE = data.get("timezone", "Europe/Kiev")

    schedule_file = data.get("schedule_file", "files/schedule.pdf")
    SCHEDULE_FILE = str(BASE_DIR / schedule_file)

    def _resolve_files(key: str, default: list) -> list:
        val = data.get(key, default)
        if isinstance(val, str):
            val = [val]
        return [str(BASE_DIR / f) for f in val]

    RULES_FILES = _resolve_files("rules_files", ["files/rules1.jpg", "files/rules2.jpg"])
    PRICELIST_FILES = _resolve_files("pricelist_files", ["files/pricelist1.jpg", "files/pricelist2.jpg"])

    # Vacation mode — set VACATION_MODE=true in Railway variables (or .env) to enable.
    vacation_env = os.getenv("VACATION_MODE", "").strip().lower()
    if vacation_env:
        VACATION_MODE = vacation_env in _TRUTHY
    else:
        VACATION_MODE = bool(data.get("vacation_mode", False))
    VACATION_POSTER_FILE = str(BASE_DIR / data.get("vacation_poster_file", "files/vacation_poster.jpg"))
    _log.getLogger(__name__).info("VACATION_MODE: %s (from env: %r)", VACATION_MODE, vacation_env)

    # Pause mode — studio temporarily closed (no premises). Set PAUSE_MODE=true in
    # Railway variables (or .env) to enable. Takes precedence over VACATION_MODE.
    pause_env = os.getenv("PAUSE_MODE", "").strip().lower()
    if pause_env:
        PAUSE_MODE = pause_env in _TRUTHY
    else:
        PAUSE_MODE = bool(data.get("pause_mode", False))
    if PAUSE_MODE:
        VACATION_MODE = False
    PAUSE_POSTER_FILE = str(BASE_DIR / data.get("pause_poster_file", "files/pause_poster.png"))
    _log.getLogger(__name__).info("PAUSE_MODE: %s (from env: %r)", PAUSE_MODE, pause_env)

    if not SPREADSHEET_ID or SPREADSHEET_ID == "your-google-spreadsheet-id-here":
        raise ValueError(
            "google_spreadsheet_id is not set in config.json. "
            "Open config.json and paste your Google Sheet ID."
        )

    return data


def is_coach(user_id: int) -> bool:
    return user_id in COACH_TG_IDS
