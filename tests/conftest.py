import os

os.environ.update(BOT_TOKEN="123456:TESTTOKENTESTTOKENTESTTOKENTESTTOKE", ADMIN_IDS="1", ANTHROPIC_API_KEY="",
                  PUBLIC_DOMAIN="sto.example.com")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:////tmp/sto-test.db")
