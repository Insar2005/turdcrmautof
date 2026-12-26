import asyncio
import hashlib
import hmac
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qsl

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.types import Update
from fastapi import Depends, FastAPI, Header, HTTPException, Request as Rq
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, text

from . import config, service
from .bot import dp, new_invite, setup
from .db import Entry, Master, Session, init_db, now

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
state = {"bot": None, "username": ""}


@asynccontextmanager
async def lifespan(_):
    if not config.BOT_TOKEN:
        raise SystemExit("Не задана переменная BOT_TOKEN")
    await init_db()
    bot = state["bot"] = Bot(config.BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    state["username"] = (await bot.get_me()).username
    await setup(bot)
    poll = None
    if not config.WEBAPP_URL:  # локальный запуск без домена
        await bot.delete_webhook()
        poll = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
    if not config.ADMIN_IDS:
        logging.warning("ADMIN_IDS пуст: напишите боту /start, он покажет ваш ID")
    yield
    if poll:
        poll.cancel()
    await bot.session.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/")
async def index():
    return FileResponse(Path(__file__).parent / "static" / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/health")
async def health():
    async with Session() as s:
        await s.execute(text("select 1"))
    return {"ok": True}


@app.post("/tg")
async def hook(rq: Rq, x_telegram_bot_api_secret_token: str = Header("")):
    if not hmac.compare_digest(x_telegram_bot_api_secret_token, config.HOOK_SECRET):
        raise HTTPException(403)
    bot = state["bot"]
    try:
        await dp.feed_update(bot, Update.model_validate(await rq.json(), context={"bot": bot}))
    except Exception:  # иначе Telegram будет бесконечно повторять то же сообщение
        logging.exception("Ошибка обработки сообщения")
    return {}


# ---------- вход: подпись Telegram ----------

def check_init(raw: str, token: str, max_age=86400) -> int:
    d = dict(parse_qsl(raw, keep_blank_values=True))
    got = d.pop("hash", "")
    key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    want = hmac.new(key, "\n".join(f"{k}={d[k]}" for k in sorted(d)).encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, got) or time.time() - int(d.get("auth_date", 0)) > max_age:
        raise HTTPException(401, "Откройте приложение заново из бота")
    return json.loads(d["user"])["id"]


async def user(authorization: str = Header("")):
    return check_init(authorization.removeprefix("tma "), config.BOT_TOKEN)


async def admin(uid: int = Depends(user)):
    if uid not in config.ADMIN_IDS:
        raise HTTPException(403, "Нет доступа")
    return uid


def entry_json(e, names):
    return {"id": e.id, "day": e.day.isoformat(), "kind": e.kind, "master": names.get(e.master_id, ""),
            "title": e.title, "amount": e.amount, "pays": e.pays, "pct": e.pct, "share": e.share,
            "cancelled": bool(e.cancelled_at)}


@app.get("/api/me")
async def me(uid: int = Depends(user)):
    if uid in config.ADMIN_IDS:
        return {"role": "admin"}
    async with Session() as s:
        m = await s.scalar(select(Master).where(Master.tg_id == uid, Master.active.is_(True)))
    if not m:
        raise HTTPException(403, "Доступ только по ссылке от администратора")
    return {"role": "master", "name": m.name}


async def scope(s, uid):
    """Администратор видит всё, мастер только свои записи."""
    if uid in config.ADMIN_IDS:
        return None
    m = await s.scalar(select(Master).where(Master.tg_id == uid, Master.active.is_(True)))
    if not m:
        raise HTTPException(403, "Нет доступа")
    return m.id


@app.get("/api/months")
async def months(uid: int = Depends(user)):
    async with Session() as s:
        mid = await scope(s, uid)
        rows = await service.months(s, mid)
        if mid:
            rows = [{k: r[k] for k in ("key", "days", "work", "share", "payout")} for r in rows]
            return {"months": rows, "balance": (await service.balances(s))[mid]}
        return {"months": rows}


@app.get("/api/months/{key}")
async def month(key: str, uid: int = Depends(user)):
    try:
        a, b = service.month_range(key)
    except ValueError:
        raise HTTPException(404)
    async with Session() as s:
        mid = await scope(s, uid)
        es = await service.in_range(s, a, b, mid)
        names = {m.id: m.name for m in await service.masters(s)}
    if mid:
        return {"entries": [entry_json(e, names) for e in es if not e.cancelled_at]}
    by = {}
    for e in es:
        if e.master_id and not e.cancelled_at:
            x = by.setdefault(e.master_id, {"name": names[e.master_id], "work": 0, "share": 0, "payout": 0})
            x["payout" if e.kind == "payout" else "work"] += e.amount
            x["share"] += e.share
    return {"total": service.summary(es), "masters": sorted(by.values(), key=lambda x: -x["work"]),
            "entries": [entry_json(e, names) for e in es]}


@app.post("/api/entries/{eid}/toggle")
async def toggle(eid: int, uid: int = Depends(admin)):
    async with Session() as s:
        e = await s.get(Entry, eid)
        if not e:
            raise HTTPException(404)
        e.cancelled_at, e.cancelled_by = (None, None) if e.cancelled_at else (now(), uid)
        await s.commit()
    return {"ok": True}


@app.get("/api/masters")
async def masters(_: int = Depends(admin)):
    async with Session() as s:
        bal = await service.balances(s)
        return [{"id": m.id, "name": m.name, "pct": m.pct, "chef": m.is_chef, "active": m.active,
                 "linked": bool(m.tg_id), "balance": bal[m.id]} for m in await service.masters(s)]


class NewMaster(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    pct: int = Field(ge=0, le=100)


class EditMaster(BaseModel):
    pct: int | None = Field(None, ge=0, le=100)
    active: bool | None = None


@app.post("/api/masters")
async def add_master(body: NewMaster, _: int = Depends(admin)):
    name = body.name.strip()
    async with Session() as s:
        if len(name.split()) != 1:
            raise HTTPException(400, "Имя одним словом, как вы пишете в заметках")
        if any(name.lower() in [m.name.lower(), *m.aliases] for m in await service.masters(s)):
            raise HTTPException(400, "Такой мастер уже есть")
        s.add(Master(name=name, aliases=[name.lower()], pct=body.pct, active=True, is_chef=False))
        await s.commit()
    return {"ok": True}


@app.patch("/api/masters/{mid}")
async def edit_master(mid: int, body: EditMaster, _: int = Depends(admin)):
    async with Session() as s:
        m = await s.get(Master, mid)
        if not m or m.is_chef:
            raise HTTPException(404)
        if body.pct is not None:
            m.pct = body.pct
        if body.active is not None:
            m.active = body.active
            if not body.active:  # бывший мастер сразу теряет доступ к боту
                m.tg_id = m.invite = None
        await s.commit()
    return {"ok": True}


@app.post("/api/masters/{mid}/invite")
async def invite(mid: int, _: int = Depends(admin)):
    async with Session() as s:
        m = await s.get(Master, mid)
        if not m or not m.active:
            raise HTTPException(404)
        m.invite = new_invite()
        await s.commit()
        return {"link": f"https://t.me/{state['username']}?start={m.invite}", "name": m.name}
