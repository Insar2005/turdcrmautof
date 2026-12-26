from datetime import date, datetime, timezone

from sqlalchemy import (JSON, BigInteger, Boolean, Date, DateTime, ForeignKey, Integer,
                        String, Text, UniqueConstraint, select)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .config import db_url

engine = create_async_engine(db_url(), pool_pre_ping=True)
Session = async_sessionmaker(engine, expire_on_commit=False)


def now():
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Master(Base):
    __tablename__ = "masters"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(60))
    aliases: Mapped[list] = mapped_column(JSON, default=list)
    pct: Mapped[int | None] = mapped_column(Integer)          # None: процент ещё не задан
    is_chef: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    tg_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    invite: Mapped[str | None] = mapped_column(String(40), unique=True)


class Entry(Base):
    """Запись учёта. Никогда не удаляется, только отменяется."""
    __tablename__ = "entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    kind: Mapped[str] = mapped_column(String(10))  # work part training expense payout
    master_id: Mapped[int | None] = mapped_column(ForeignKey("masters.id"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    amount: Mapped[int] = mapped_column(Integer)
    pays: Mapped[list] = mapped_column(JSON, default=list)
    pct: Mapped[int] = mapped_column(Integer, default=0)   # ставка на момент записи
    share: Mapped[int] = mapped_column(Integer, default=0)
    source: Mapped[str] = mapped_column(String(10), default="bot")  # bot archive
    created_by: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    cancelled_by: Mapped[int | None] = mapped_column(BigInteger)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Request(Base):
    """Сообщение мастера, которое ждёт решения."""
    __tablename__ = "requests"
    __table_args__ = (UniqueConstraint("tg_id", "msg_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    master_id: Mapped[int] = mapped_column(ForeignKey("masters.id"))
    tg_id: Mapped[int] = mapped_column(BigInteger)
    msg_id: Mapped[int] = mapped_column(BigInteger)
    text: Mapped[str] = mapped_column(Text, default="")
    day: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(10), default="new")  # new done rejected


class Forward(Base):
    """Какое сообщение у админа к какой заявке относится."""
    __tablename__ = "forwards"
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    msg_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("requests.id"))


class Draft(Base):
    """Черновик: в учёт попадает только после кнопки «Сохранить»."""
    __tablename__ = "drafts"
    id: Mapped[int] = mapped_column(primary_key=True)
    admin_id: Mapped[int] = mapped_column(BigInteger, index=True)
    msg_id: Mapped[int | None] = mapped_column(BigInteger)
    text: Mapped[str] = mapped_column(Text, default="")
    items: Mapped[list] = mapped_column(JSON, default=list)
    source: Mapped[str] = mapped_column(String(10), default="bot")
    request_id: Mapped[int | None] = mapped_column(ForeignKey("requests.id"))
    status: Mapped[str] = mapped_column(String(10), default="open")  # open saved cancelled


SEED = [  # ставки из заметок за май 2026
    ("Шеф", ["шеф", "турдубек"], 0, True),
    ("Руслан", ["руслан", "рус"], 30, False),
    ("Резо", ["резо"], 30, False),
    ("Азамат", ["азамат", "азамвт"], 30, False),
    ("Данил", ["данил", "дан", "даниель", "даниел"], 50, False),
    ("Бекзат", ["бекзат"], None, False),
]


async def init_db():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    async with Session() as s:
        if not (await s.scalars(select(Master).limit(1))).first():
            s.add_all(Master(name=n, aliases=a, pct=p, is_chef=c) for n, a, p, c in SEED)
            await s.commit()
