"""Настройки берутся только из переменных окружения."""
import hashlib
import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
AI_MODEL = os.getenv("AI_MODEL", "claude-haiku-5-5")
TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Bishkek"))
DOMAIN = os.getenv("PUBLIC_DOMAIN") or os.getenv("RAILWAY_PUBLIC_DOMAIN", "")
WEBAPP_URL = f"https://{DOMAIN}/" if DOMAIN else ""
# Секрет вебхука выводится из токена, отдельно его хранить не нужно.
HOOK_SECRET = hashlib.sha256(("hook:" + BOT_TOKEN).encode()).hexdigest()


def db_url() -> str:
    url = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./sto.db")
    for old in ("postgres://", "postgresql://"):
        if url.startswith(old):
            url = "postgresql+asyncpg://" + url[len(old):]
            url = url.split("?")[0]
    return url


def today() -> date:
    return datetime.now(TZ).date()
