"""Деньги считаются только здесь, обычным кодом."""
import calendar
from collections import defaultdict
from datetime import date

from sqlalchemy import func, select

from .db import Entry, Master

NEED_MASTER = ("work", "part", "payout")


def share_of(kind, amount, pct):
    return (amount * pct + 50) // 100 if kind == "work" else 0


def total(i):
    return sum(p["a"] for p in i["pays"])


async def masters(s):
    return list(await s.scalars(select(Master).order_by(Master.is_chef.desc(), Master.name)))


def as_dict(ms):
    return [{"id": m.id, "name": m.name, "aliases": m.aliases, "pct": m.pct, "active": m.active} for m in ms]


def problem(items, by_id):
    """Чего не хватает, чтобы сохранить: (что, номер записи) или None."""
    for n, i in enumerate(items):
        if i["kind"] in NEED_MASTER and not i["master_id"]:
            return "master", n
        if total(i) <= 0:
            return "amount", n
        if i["kind"] == "work" and by_id[i["master_id"]].pct is None:
            return "pct", n
    return None


def build_entry(i, by_id, user, source):
    m = by_id.get(i["master_id"])
    pct = m.pct or 0 if m and i["kind"] == "work" else 0
    return Entry(day=date.fromisoformat(i["day"]), kind=i["kind"], master_id=i["master_id"], title=i["title"] or
                 {"payout": "Выплата", "expense": "Расход", "training": "Обучение"}.get(i["kind"], "Без названия"),
                 amount=total(i), pays=i["pays"], pct=pct, share=share_of(i["kind"], total(i), pct),
                 source=source, created_by=user)


def summary(entries):
    t = defaultdict(int)
    for e in entries:
        if e.cancelled_at:
            continue
        t[e.kind] += e.amount
        t["share"] += e.share
    income = t["work"] + t["part"] + t["training"]
    return {"work": t["work"], "part": t["part"], "training": t["training"], "income": income, "share": t["share"],
            "expense": t["expense"], "payout": t["payout"], "shop": income - t["share"] - t["expense"]}


async def in_range(s, a: date, b: date, master_id=None):
    q = select(Entry).where(Entry.day >= a, Entry.day <= b)
    if master_id:
        q = q.where(Entry.master_id == master_id)
    return list(await s.scalars(q.order_by(Entry.day.desc(), Entry.id)))


def month_range(key: str):
    y, m = map(int, key.split("-"))
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


async def months(s, master_id=None):
    q = select(Entry)
    if master_id:
        q = q.where(Entry.master_id == master_id)
    groups = defaultdict(list)
    for e in await s.scalars(q):
        groups[e.day.strftime("%Y-%m")].append(e)
    return [{"key": k, "days": len({e.day for e in v if not e.cancelled_at}), **summary(v)}
            for k, v in sorted(groups.items(), reverse=True)]


async def balances(s):
    """Сколько ещё должны мастерам. Архив не входит: выплаты в старых заметках не записаны."""
    q = select(Entry.master_id, Entry.kind, func.sum(Entry.share), func.sum(Entry.amount)).where(
        Entry.source == "bot", Entry.cancelled_at.is_(None), Entry.master_id.is_not(None)
    ).group_by(Entry.master_id, Entry.kind)
    out = defaultdict(int)
    for mid, kind, sh, am in await s.execute(q):
        out[mid] += -int(am) if kind == "payout" else int(sh)
    return out
