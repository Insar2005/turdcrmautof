import hashlib
import hmac
import io
import json
import time
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

import httpx
import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.types import Chat, Message, Update
from sqlalchemy import select

from app import ai, config, service, web
from app.bot import dp
from app.db import Base, Draft, Entry, Master, Request, Session, engine, init_db

pytestmark = pytest.mark.asyncio(loop_scope="session")
SAMPLE = (Path(__file__).parent / "sample.md").read_bytes()


class Fake(BaseSession):
    def __init__(self):
        super().__init__()
        self.sent, self.n = [], 1000

    async def make_request(self, bot, method, timeout=None):
        self.sent.append(method)
        name = type(method).__name__
        if name == "GetFile":
            from aiogram.types import File
            return File(file_id="f", file_unique_id="u", file_path="x.md")
        if name.startswith(("Send", "Edit")):
            self.n += 1
            return Message(message_id=self.n, date=datetime.now(timezone.utc), chat=Chat(id=int(getattr(method, "chat_id", 1)), type="private"))
        return True

    async def stream_content(self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True):
        yield SAMPLE

    async def close(self):
        pass


class Tg:
    def __init__(self):
        self.s = Fake()
        self.bot = Bot(config.BOT_TOKEN, session=self.s, default=DefaultBotProperties(parse_mode="HTML"))
        self.u = 0

    async def feed(self, **kw):
        self.u += 1
        n = len(self.s.sent)
        await dp.feed_update(self.bot, Update.model_validate({"update_id": self.u, **kw}, context={"bot": self.bot}))
        return self.s.sent[n:]

    def msg(self, uid, mid=None, **kw):
        return {"message_id": mid or 10 + self.u, "date": int(time.time()), "chat": {"id": uid, "type": "private"},
                "from": {"id": uid, "is_bot": False, "first_name": "U"}, **kw}

    async def text(self, uid, t, reply=None, mid=None):
        kw = {"text": t}
        if t.startswith("/"):
            kw["entities"] = [{"type": "bot_command", "offset": 0, "length": len(t.split()[0])}]
        if reply:
            kw["reply_to_message"] = self.msg(uid, reply, text="x")
        return await self.feed(message=self.msg(uid, mid, **kw))

    async def tap(self, uid, data):
        return await self.feed(callback_query={"id": "1", "from": {"id": uid, "is_bot": False, "first_name": "U"},
                                               "chat_instance": "1", "data": data, "message": self.msg(uid, 5, text="x")})


@pytest_asyncio.fixture(loop_scope="session")
async def tg():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all)
    await init_db()
    return Tg()


async def entries():
    async with Session() as s:
        return list(await s.scalars(select(Entry).order_by(Entry.id)))


async def last_draft():
    async with Session() as s:
        return await s.scalar(select(Draft).order_by(Draft.id.desc()).limit(1))


async def test_two_masters_today_and_double_save(tg):
    await tg.text(1, "Руслан Камри 1000мб, Резо камри 1000мб\nШеф камри 500\nгерметик 500")
    assert await entries() == []                      # до кнопки ничего не записано
    d = await last_draft()
    await tg.tap(1, f"d:{d.id}:save")
    await tg.tap(1, f"d:{d.id}:save")
    es = await entries()
    assert len(es) == 4 and {e.day for e in es} == {config.today()}
    t = service.summary(es)
    assert (t["income"], t["share"], t["expense"], t["shop"]) == (2500, 600, 500, 1400)


async def test_master_and_amount_are_required(tg):
    out = await tg.text(1, "Камри 1000")
    assert "Кто делал" in out[-1].text and "Сохранить" not in str(out[-1].reply_markup)
    d = await last_draft()
    await tg.tap(1, f"d:{d.id}:save")
    assert await entries() == []
    out = await tg.text(1, "Руслан")                  # имя можно написать
    assert "Сохранить" in str(out[-1].reply_markup)
    await tg.text(1, "Руслан приора")
    d = await last_draft()
    await tg.tap(1, f"d:{d.id}:save")
    assert await entries() == []
    out = await tg.text(1, "1 500")
    assert "1 500" in out[-1].text and "Сохранить" in str(out[-1].reply_markup)


async def test_unknown_percent_is_asked(tg):
    out = await tg.text(1, "Бекзат камри 1000мб")
    assert "Какой процент" in out[-1].text
    await tg.text(1, "40%")
    d = await last_draft()
    await tg.tap(1, f"d:{d.id}:save")
    assert (await entries())[0].share == 400


async def link(tg, uid=77):
    async with Session() as s:
        m = await s.scalar(select(Master).where(Master.name == "Руслан"))
        m.invite = "tok"
        await s.commit()
    await tg.text(uid, "/start tok")


async def test_master_request_flow(tg):
    out = await tg.text(77, "1000 сом")
    assert "только по ссылке" in out[-1].text
    await link(tg)
    out = await tg.text(88, "/start tok")             # ссылка одноразовая
    assert "только по ссылке" in out[-1].text
    out = await tg.text(77, "1000 сом", mid=500)
    fwd = next(m for m in out if m.chat_id == 1)
    assert "Руслан" in fwd.text and await entries() == []
    n = tg.s.n - 1                                    # номер пересланного сообщения
    assert await tg.text(77, "1000 сом", mid=500) == []
    await tg.text(1, "Камри генератор 1000мб", reply=n)
    d = await last_draft()
    out = await tg.tap(1, f"d:{d.id}:save")
    e = (await entries())[0]
    assert (e.amount, e.share, e.title) == (1000, 300, "Камри генератор")
    assert any(getattr(m, "chat_id", 0) == 77 and "ваша доля 300" in m.text for m in out if hasattr(m, "text"))
    async with Session() as s:
        assert (await s.scalar(select(Request))).status == "done"


async def test_stranger_cannot_press_buttons(tg):
    await tg.text(1, "Руслан Камри 1000")
    d = await last_draft()
    await tg.tap(99, f"d:{d.id}:save")
    assert await entries() == []


async def test_archive(tg):
    doc = {"document": {"file_id": "f", "file_unique_id": "u", "file_name": "notes.md", "file_size": 900}}
    out = await tg.feed(message=tg.msg(1, **doc))
    text = out[-1].text
    assert "31 мая" in text and "Нурик" in text       # день с неизвестным мастером не грузим
    d = await last_draft()
    await tg.tap(1, f"d:{d.id}:save")
    es = await entries()
    a = service.summary([e for e in es if e.day == date(2026, 5, 25)])
    b = service.summary([e for e in es if e.day == date(2026, 5, 28)])
    assert (a["income"], a["share"], a["shop"]) == (10910, 2455, 8455)
    assert (b["training"], b["share"], b["expense"], b["shop"]) == (15000, 2600, 880, 19520)
    assert {e.day.day for e in es} == {25, 28}
    out = await tg.feed(message=tg.msg(1, **doc))
    assert "Новых дней для загрузки нет" in out[-1].text


async def test_ai_result_is_checked():
    ms = [{"id": 1, "name": "Руслан", "aliases": ["рус"], "pct": 30, "active": True}]
    r = lambda **k: {"items": [{"kind": "work", "master": "Руслан", "title": "Камри", "date": "", "payments": [{"amount": 1000, "method": "мб"}], **k}]}
    ok = ai.clean(r(), "Руслану камри 1 000 мб", date(2026, 12, 22), ms)[0]
    assert ok["master_id"] == 1 and not ok["warn"]
    assert ai.clean(r(), "камри 1000", date(2026, 12, 22), ms)[0]["master_id"] is None   # имя выдумано
    assert ai.clean(r(), "рус камри полторы", date(2026, 12, 22), ms)[0]["warn"]          # суммы нет в тексте
    assert ai.clean(r(master="Нурик"), "Нурик камри 1000", date(2026, 12, 22), ms)[0]["unknown"] == "Нурик"


async def test_ai_failure_falls_back(monkeypatch):
    async def boom(*a):
        raise httpx.ConnectError("x")
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(ai, "ask", boom)
    items, used = await ai.parse("Руслан Камри 1000", date(2026, 12, 22), [{"id": 1, "name": "Руслан", "aliases": [], "pct": 30, "active": True}])
    assert not used and items[0]["pays"][0]["a"] == 1000


def init_data(uid, age=0):
    d = {"auth_date": str(int(time.time()) - age), "user": json.dumps({"id": uid})}
    k = hmac.new(b"WebAppData", config.BOT_TOKEN.encode(), hashlib.sha256).digest()
    d["hash"] = hmac.new(k, "\n".join(f"{x}={d[x]}" for x in sorted(d)).encode(), hashlib.sha256).hexdigest()
    return {"Authorization": "tma " + urlencode(d)}


async def test_api_access(tg):
    await link(tg)
    await tg.text(1, "Руслан Камри 1000, Резо фит 2000")
    await tg.tap(1, f"d:{(await last_draft()).id}:save")
    key = config.today().strftime("%Y-%m")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(web.app), base_url="http://t") as c:
        assert (await c.get("/api/months")).status_code == 401
        assert (await c.get("/api/months", headers={"Authorization": init_data(1)["Authorization"][:-2] + "00"})).status_code == 401
        assert (await c.get("/api/months", headers=init_data(1, 90000))).status_code == 401
        assert (await c.get("/api/months", headers=init_data(99))).status_code == 403
        assert (await c.get("/api/masters", headers=init_data(77))).status_code == 403
        assert (await c.post("/tg", json={})).status_code == 403
        mine = (await c.get(f"/api/months/{key}", headers=init_data(77))).json()
        assert [e["title"] for e in mine["entries"]] == ["Камри"] and "total" not in mine
        r = (await c.get(f"/api/months/{key}", headers=init_data(1))).json()
        assert r["total"]["shop"] == 2100
        rus = next(m for m in (await c.get("/api/masters", headers=init_data(1))).json() if m["name"] == "Руслан")
        assert rus["balance"] == 300
        await c.patch(f"/api/masters/{rus['id']}", headers=init_data(1), json={"active": False, "pct": 50})
        assert (await c.get("/api/me", headers=init_data(77))).status_code == 403   # бывший теряет доступ
        r = (await c.get(f"/api/months/{key}", headers=init_data(1))).json()
        assert r["total"]["shop"] == 2100                                         # старая доля не изменилась
        await c.post(f"/api/entries/{r['entries'][0]['id']}/toggle", headers=init_data(1))
        assert len(await entries()) == 2
