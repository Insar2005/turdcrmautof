import csv
import html
import io
import logging
import re
import secrets
from datetime import date, timedelta

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton as B, InlineKeyboardMarkup,
                           MenuButtonWebApp, Message, WebAppInfo)
from sqlalchemy import select, update

from . import ai, config, service
from .db import Draft, Entry, Forward, Master, Request, Session
from .notes import MONTHS, parse_notes

log = logging.getLogger("bot")
dp = Dispatcher()
KIND = {"part": "запчасть", "training": "обучение", "expense": "расход", "payout": "выплата"}
METHOD = {"н": "нал", "мб": "мб", "т": "т", "qr": "QR", "": ""}
esc = html.escape


def money(n):
    return f"{n:,}".replace(",", " ")


def dm(d):
    d = date.fromisoformat(d) if isinstance(d, str) else d
    return f"{d.day} {MONTHS[d.month - 1]}"


def is_admin(uid):
    return uid in config.ADMIN_IDS


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


def app_button(text="Открыть отчёты"):
    return [B(text=text, web_app=WebAppInfo(url=config.WEBAPP_URL))] if config.WEBAPP_URL else []


def pays_text(pays):
    return " + ".join((money(p["a"]) + " " + METHOD[p["t"]]).strip() for p in pays) or "нет суммы"


# ---------- черновик ----------

def draft_view(d: Draft, ms):
    by, days = {m.id: m for m in ms}, sorted({i["day"] for i in d.items})
    today = config.today()
    mark = {today.isoformat(): ", сегодня", (today - timedelta(days=1)).isoformat(): ", вчера"}
    out = []
    for day in days:
        out.append(f"<b>{dm(day)}{mark.get(day, '')}</b>")
        for i in (x for x in d.items if x["day"] == day):
            m = by.get(i["master_id"])
            who = esc(m.name) if m else ""
            if m and not m.active:
                who += " (бывший)"
            if i["kind"] in KIND:
                who = (who + ", " if who else "") + KIND[i["kind"]]
            line = f"{who or '❗ мастер не указан'}: {esc(i['title'])} <b>{pays_text(i['pays'])}</b>".replace(":  ", ": ")
            if m and i["kind"] == "work" and m.pct:
                line += f", доля {money(service.share_of('work', service.total(i), m.pct))}"
            out.append(line)
            if i.get("warn"):
                out.append(f"⚠️ {esc(i['warn'])}")
    p = service.problem(d.items, by)
    rows, k = [], f"d:{d.id}:"
    if p and p[0] == "master":
        i = d.items[p[1]]
        name = f"«{esc(i['title'] or 'запись')}», {pays_text(i['pays'])}"
        out.append(f"\n<b>Кто делал {name}?</b>")
        if i.get("unknown"):
            out.append(f"Мастера «{esc(i['unknown'])}» нет в списке.")
            rows.append([B(text=f"Добавить: {i['unknown']}", callback_data=f"{k}new:{p[1]}")])
        act = [B(text=m.name, callback_data=f"{k}m:{p[1]}:{m.id}") for m in ms if m.active]
        rows += [act[x:x + 3] for x in range(0, len(act), 3)]
        rows.append([B(text="Это расход", callback_data=f"{k}exp:{p[1]}")])
    elif p and p[0] == "amount":
        i = d.items[p[1]]
        out.append(f"\n<b>Какая сумма: {esc(i['title'] or 'запись')}?</b> Напишите число, например 1000 или 1000мб.")
    elif p and p[0] == "pct":
        m = by[d.items[p[1]]["master_id"]]
        out.append(f"\n<b>Какой процент у мастера {esc(m.name)}?</b> Выберите или напишите число.")
        rows.append([B(text=f"{x}%", callback_data=f"{k}p:{m.id}:{x}") for x in (30, 40, 50)])
    else:
        rows.append([B(text="✅ Сохранить", callback_data=k + "save")])
        out.append("\nЧтобы исправить, ответьте на это сообщение.")
    y = (today - timedelta(days=1)).isoformat()
    move = []
    if days != [today.isoformat()]:
        move.append(B(text="Дата: сегодня", callback_data=k + "day:0"))
    if days != [y]:
        move.append(B(text="Дата: вчера", callback_data=k + "day:1"))
    rows += [move, [B(text="Отменить", callback_data=k + "no")]]
    return "\n".join(out)[:4000], kb(*rows)


async def send_draft(s, bot, d, chat):
    text, markup = draft_view(d, await service.masters(s))
    msg = await bot.send_message(chat, text, reply_markup=markup)
    d.msg_id = msg.message_id
    await s.commit()


async def new_draft(s, bot, admin, text, day=None, default=None, request_id=None):
    ms = service.as_dict(await service.masters(s))
    items, _ = await ai.parse(text, day or config.today(), ms, next((m for m in ms if m["id"] == default), None))
    if not items:
        await bot.send_message(admin, "Не нашёл здесь записей. Напишите, например: <code>Руслан Камри 1000мб</code>")
        return None
    d = Draft(admin_id=admin, text=text, items=items, request_id=request_id)
    s.add(d)
    await s.flush()
    await send_draft(s, bot, d, admin)
    return d


async def save_draft(s, bot, d, user):
    """True, если сохранили именно сейчас. Повторное нажатие ничего не добавит."""
    done = await s.execute(update(Draft).where(Draft.id == d.id, Draft.status == "open").values(status="saved"))
    if done.rowcount != 1:
        await s.rollback()
        return False
    by = {m.id: m for m in await service.masters(s)}
    entries = [service.build_entry(i, by, user, d.source) for i in d.items]
    s.add_all(entries)
    if d.request_id:
        await s.execute(update(Request).where(Request.id == d.request_id).values(status="done"))
    await s.commit()
    if d.source == "bot":
        for m in by.values():
            mine = [e for e in entries if e.master_id == m.id]
            if m.tg_id and mine and not is_admin(m.tg_id):
                lines = [f"{dm(e.day)}: {esc(e.title)} {money(e.amount)}" +
                         (f", ваша доля {money(e.share)}" if e.kind == "work" else "") for e in mine]
                await quiet(bot.send_message(m.tg_id, "Записано\n" + "\n".join(lines)))
    return True


async def quiet(call):
    """Мастер мог заблокировать бота: это не должно ломать запись."""
    try:
        return await call
    except TelegramAPIError as e:
        log.warning("Сообщение не доставлено: %s", type(e).__name__)


# ---------- команды ----------

HELP = """Пишите как в заметках:
<code>Руслан Камри 1000мб, Бекзат камри 1000мб</code>
<code>Шеф камри 500</code>
<code>герметик 500</code>
<code>Руслан аванс 2000</code>

Я покажу, что понял, и сохраню после кнопки. Без имени мастера и суммы работу не сохраню.

/today отчёт за сегодня
/export все записи таблицей
Старые заметки: пришлите файл .md или .txt."""


@dp.message(CommandStart())
async def start(msg: Message, command: CommandObject):
    uid = msg.from_user.id
    if is_admin(uid):
        return await msg.answer(HELP, reply_markup=kb(app_button()))
    async with Session() as s:
        token = (command.args or "").strip()
        if token:
            m = await s.scalar(select(Master).where(Master.invite == token, Master.active.is_(True)))
            busy = await s.scalar(select(Master).where(Master.tg_id == uid))
            if m and (not busy or busy.id == m.id):
                m.tg_id, m.invite = uid, None  # ссылка одноразовая
                await s.commit()
                for a in config.ADMIN_IDS:
                    await quiet(msg.bot.send_message(a, f"{esc(m.name)} подключился к боту."))
                return await msg.answer(f"{esc(m.name)}, вы подключены.\nСделали работу: напишите машину и сумму, "
                                        "например <code>Камри 1000</code>. Можно просто <code>1000 сом</code>.",
                                        reply_markup=kb(app_button("Мой заработок")))
        if await s.scalar(select(Master).where(Master.tg_id == uid)):
            return await msg.answer("Вы подключены. Напишите машину и сумму, например <code>Камри 1000</code>.",
                                    reply_markup=kb(app_button("Мой заработок")))
    await msg.answer(f"Доступ только по ссылке от администратора.\nВаш ID: <code>{uid}</code>")


@dp.message(Command("today"), F.from_user.func(lambda u: is_admin(u.id)))
async def cmd_today(msg: Message):
    d = config.today()
    async with Session() as s:
        es = [e for e in await service.in_range(s, d, d) if not e.cancelled_at]
        names = {m.id: m.name for m in await service.masters(s)}
    t = service.summary(es)
    out = [f"<b>{dm(d)}</b>"]
    for mid in dict.fromkeys(e.master_id for e in es if e.kind in ("work", "part")):
        mine = [e for e in es if e.master_id == mid and e.kind in ("work", "part")]
        out.append(f"\n<b>{esc(names[mid])}</b>: {money(sum(e.amount for e in mine))}, доля {money(sum(e.share for e in mine))}")
        out += [f"{esc(e.title)} {pays_text(e.pays)}" for e in mine]
    rest = [e for e in es if e.kind not in ("work", "part")]
    if rest:
        out.append("")
        out += [f"{KIND[e.kind].capitalize()}: {esc(names.get(e.master_id, e.title))} {money(e.amount)}" for e in rest]
    out.append(f"\nДоход {money(t['income'])}\nМастерам {money(t['share'])}\nРасходы {money(t['expense'])}\n"
               f"<b>Остаётся СТО {money(t['shop'])}</b>" if es else "Записей пока нет.")
    await msg.answer("\n".join(out)[:4000], reply_markup=kb(app_button()))


@dp.message(Command("export"), F.from_user.func(lambda u: is_admin(u.id)))
async def cmd_export(msg: Message):
    async with Session() as s:
        names = {m.id: m.name for m in await service.masters(s)}
        rows = list(await s.scalars(select(Entry).order_by(Entry.day, Entry.id)))
    f = io.StringIO()
    w = csv.writer(f, delimiter=";")
    w.writerow(["Дата", "Вид", "Мастер", "Описание", "Сумма", "Оплата", "Процент", "Доля", "Отменена"])
    for e in rows:
        # Апостроф не даёт Excel выполнить текст как формулу.
        title = "'" + e.title if e.title[:1] in "=+-@" else e.title
        w.writerow([e.day, KIND.get(e.kind, "работа"), names.get(e.master_id, ""), title, e.amount,
                    pays_text(e.pays), e.pct, e.share, "да" if e.cancelled_at else ""])
    await msg.answer_document(BufferedInputFile(f.getvalue().encode("utf-8-sig"), f"sto-{config.today()}.csv"))


# ---------- архив заметок ----------

@dp.message(F.document, F.from_user.func(lambda u: is_admin(u.id)))
async def import_file(msg: Message):
    doc = msg.document
    if not (doc.file_name or "").lower().endswith((".md", ".txt")) or (doc.file_size or 0) > 5_000_000:
        return await msg.answer("Пришлите заметки файлом .md или .txt до 5 МБ.")
    data = await msg.bot.download(doc)
    text = data.read().decode("utf-8", "replace")
    if not re.search(r"^Дата:", text, re.M):
        return await msg.answer("В файле нет строк «Дата: ...», поэтому не знаю, к каким дням относятся записи.")
    async with Session() as s:
        items, problems = parse_notes(text, config.today(), service.as_dict(await service.masters(s)), archive=True)
        have = {d.isoformat() for d in await s.scalars(select(Entry.day).where(Entry.source == "archive").distinct())}
        ms = await service.masters(s)
        by = {m.id: m for m in ms}
        blocked = {d for d, k, _ in problems if k == "block"}
        nopct = {by[i["master_id"]].name for i in items if i["kind"] == "work" and i["master_id"] and by[i["master_id"]].pct is None}
        blocked |= {i["day"] for i in items if i["kind"] == "work" and i["master_id"] and by[i["master_id"]].pct is None}
        dup = {i["day"] for i in items} & have
        good = [i for i in items if i["day"] not in blocked | have]
        out = [f"<b>Файл: {esc(doc.file_name)}</b>"]
        if good:
            es = [service.build_entry(i, by, 0, "archive") for i in good]
            t = service.summary(es)
            days = sorted({i["day"] for i in good})
            out.append(f"Готово к загрузке дней: {len(days)}, с {dm(days[0])} по {dm(days[-1])}\nДоход {money(t['income'])}"
                       f"\nМастерам {money(t['share'])}\nРасходы {money(t['expense'])}\nОсталось СТО {money(t['shop'])}")
        if dup:
            out.append("\nУже в архиве, пропускаю: " + ", ".join(dm(d) for d in sorted(dup)))
        if blocked:
            why = list(dict.fromkeys(x for _, k, x in problems if k == "block")) + [f"не задан процент: {n}" for n in sorted(nopct)]
            out.append("\n❗ Не загружу " + ", ".join(dm(d) for d in sorted(blocked)) + ": " + esc("; ".join(why)) +
                       ".\nИсправьте в разделе «Мастера» и пришлите файл ещё раз.")
        notes = [f"{dm(d)}: {esc(x)}" for d, k, x in problems if k != "block" and d not in have]
        if notes:
            out.append("\nПропустил:\n" + "\n".join(notes[:15]) + (f"\nи ещё {len(notes) - 15}" if len(notes) > 15 else ""))
        if not good:
            return await msg.answer("\n".join(out + ["\nНовых дней для загрузки нет."])[:4000], reply_markup=kb(app_button()))
        d = Draft(admin_id=msg.from_user.id, text=doc.file_name or "", items=good, source="archive")
        s.add(d)
        await s.commit()
        await msg.answer("\n".join(out)[:4000], reply_markup=kb(
            [B(text="📥 Загрузить в архив", callback_data=f"d:{d.id}:save")], [B(text="Отменить", callback_data=f"d:{d.id}:no")]))


# ---------- сообщения администратора ----------

@dp.message(F.text, ~F.text.startswith("/"), F.chat.type == "private", F.from_user.func(lambda u: is_admin(u.id)))
async def admin_text(msg: Message):
    uid, text, bot = msg.from_user.id, msg.text.strip(), msg.bot
    async with Session() as s:
        reply = msg.reply_to_message.message_id if msg.reply_to_message else None
        if reply:
            fw = await s.get(Forward, (uid, reply))
            if fw:
                r = await s.get(Request, fw.request_id)
                if r.status != "new":
                    return await msg.answer("Эта заявка уже закрыта.")
                await new_draft(s, bot, uid, text, r.day, r.master_id, r.id)
                return
            old = await s.scalar(select(Draft).where(Draft.admin_id == uid, Draft.msg_id == reply))
        else:
            old = await s.scalar(select(Draft).where(Draft.admin_id == uid, Draft.status == "open", Draft.source == "bot")
                                 .order_by(Draft.id.desc()).limit(1))
        if old and old.status == "open" and await answer_question(s, old, text):
            return await send_draft(s, bot, old, uid)
        if reply and old:
            if old.status != "open":
                return await msg.answer("Запись уже сохранена. Отменить её можно в отчётах, затем внесите заново.")
            r = await s.get(Request, old.request_id) if old.request_id else None
            full = f"{old.text}\nИсправление, оно важнее: {text}" if config.ANTHROPIC_API_KEY else text
            day = r.day if r else date.fromisoformat(old.items[0]["day"])
            if await new_draft(s, bot, uid, full, day, r.master_id if r else None, old.request_id):
                old.status = "cancelled"
                await s.commit()
            return
        await new_draft(s, bot, uid, text)


async def answer_question(s, d, text):
    """Короткий ответ на вопрос черновика: сумма, процент или имя мастера."""
    ms = await service.masters(s)
    p = service.problem(d.items, {m.id: m for m in ms})
    if not p:
        return False
    items = [dict(i) for i in d.items]
    i = items[p[1]]
    if p[0] == "amount" and re.fullmatch(r"\d{1,3}[ ]?\d{3}|\d{2,6}(\s*(нал|мб|н|т|t|qr|сом\w*))?", text, re.I):
        from .notes import METHODS
        m = re.search(r"[^\W\d_]+$", text)
        i["pays"] = [{"a": int(re.sub(r"\D", "", text)), "t": METHODS.get(m[0].lower(), "") if m else ""}]
    elif p[0] == "pct" and re.fullmatch(r"\d{1,3}\s*%?", text) and int(re.sub(r"\D", "", text)) <= 100:
        (await s.get(Master, i["master_id"])).pct = int(re.sub(r"\D", "", text))
    elif p[0] == "master" and (m := next((m for m in ms if text.lower() in [m.name.lower(), *m.aliases]), None)):
        i.update(master_id=m.id, unknown="")
    else:
        return False
    d.items = items
    return True


# ---------- сообщения мастеров ----------

@dp.message(F.chat.type == "private", ~F.text.startswith("/"))
async def master_message(msg: Message):
    async with Session() as s:
        m = await s.scalar(select(Master).where(Master.tg_id == msg.from_user.id, Master.active.is_(True)))
        if not m:
            return await msg.answer(f"Доступ только по ссылке от администратора.\nВаш ID: <code>{msg.from_user.id}</code>")
        if await s.scalar(select(Request.id).where(Request.tg_id == msg.from_user.id, Request.msg_id == msg.message_id)):
            return  # Telegram прислал то же сообщение повторно
        text = (msg.text or msg.caption or "").strip()[:1000]
        r = Request(master_id=m.id, tg_id=msg.from_user.id, msg_id=msg.message_id, text=text, day=config.today())
        s.add(r)
        await s.flush()
        guess = parse_notes(text, r.day, service.as_dict([m]), default=service.as_dict([m])[0])[0] if text else []
        sure = guess and all(service.total(i) for i in guess)
        rows = [[B(text="✅ Записать так", callback_data=f"r:{r.id}:ok")] if sure else [],
                [B(text="Отклонить", callback_data=f"r:{r.id}:no")]]
        for a in config.ADMIN_IDS:
            if not msg.text:
                await quiet(msg.copy_to(a))
            sent = await quiet(msg.bot.send_message(
                a, f"<b>{esc(m.name)}</b> пишет: {esc(text) or 'сообщение без текста'}\n\n"
                   "Чтобы записать подробно, ответьте на это сообщение: <code>Камри 1000мб</code>. "
                   "Имя мастера подставлю сам.", reply_markup=kb(*rows)))
            if sent:
                s.add(Forward(chat_id=a, msg_id=sent.message_id, request_id=r.id))
        await s.commit()
    await msg.answer("Передал. Напишу, когда запишут.")


# ---------- кнопки ----------

@dp.callback_query(F.data.startswith("r:"))
async def on_request(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer()
    _, rid, act = cb.data.split(":")
    async with Session() as s:
        r = await s.get(Request, int(rid))
        if not r or r.status != "new":
            return await cb.answer("Заявка уже закрыта", show_alert=True)
        if act == "no":
            r.status = "rejected"
            await s.commit()
            await quiet(cb.bot.send_message(r.tg_id, f"Не записано: {esc(r.text) or 'ваше сообщение'}. Уточните у администратора."))
            await quiet(cb.message.edit_reply_markup(reply_markup=None))
            return await cb.answer("Отклонено")
        await new_draft(s, cb.bot, cb.from_user.id, r.text, r.day, r.master_id, r.id)
    await cb.answer()


@dp.callback_query(F.data.startswith("d:"))
async def on_draft(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer()
    _, did, act, *a = cb.data.split(":")
    async with Session() as s:
        d = await s.get(Draft, int(did))
        if not d or d.admin_id != cb.from_user.id or d.status != "open":
            return await cb.answer("Этот черновик уже закрыт", show_alert=True)
        ms = await service.masters(s)
        items = [dict(i) for i in d.items]
        if act == "no":
            d.status = "cancelled"
            await s.commit()
            await quiet(cb.message.edit_text("Отменено, ничего не записал."))
            return await cb.answer()
        if act == "save":
            if service.problem(items, {m.id: m for m in ms}):
                return await cb.answer("Не хватает данных", show_alert=True)
            if d.request_id and (await s.get(Request, d.request_id)).status != "new":
                return await cb.answer("Эту заявку уже записали или отклонили", show_alert=True)
            if d.source == "archive":
                have = set(await s.scalars(select(Entry.day).where(Entry.source == "archive").distinct()))
                if have & {date.fromisoformat(i["day"]) for i in items}:
                    return await cb.answer("Эти дни уже загружены. Пришлите файл ещё раз.", show_alert=True)
            view = "Архив загружен." if d.source == "archive" else draft_view(d, ms)[0].split("\n\nЧтобы исправить")[0]
            if await save_draft(s, cb.bot, d, cb.from_user.id):
                await quiet(cb.message.edit_text("✅ Сохранено\n" + view, reply_markup=kb(app_button())))
            return await cb.answer("Сохранено")
        if act == "m":
            items[int(a[0])].update(master_id=int(a[1]), unknown="")
        elif act == "exp":
            items[int(a[0])].update(kind="expense", master_id=None, unknown="")
        elif act == "new":
            name = items[int(a[0])]["unknown"][:60]
            m = Master(name=name, aliases=[name.lower()], active=True, is_chef=False)
            s.add(m)
            await s.flush()
            for i in items:
                if i["unknown"] == name:
                    i.update(master_id=m.id, unknown="")
        elif act == "p":
            (await s.get(Master, int(a[0]))).pct = int(a[1])
        elif act == "day":
            day = (config.today() - timedelta(days=int(a[0]))).isoformat()
            for i in items:
                i["day"] = day
        d.items = items
        await s.commit()
        text, markup = draft_view(d, await service.masters(s))
        await quiet(cb.message.edit_text(text, reply_markup=markup))
    await cb.answer()


# ---------- запуск ----------

def new_invite():
    return secrets.token_urlsafe(18)


async def setup(bot: Bot):
    from aiogram.types import BotCommand
    await bot.set_my_commands([BotCommand(command="start", description="Помощь")])
    if config.WEBAPP_URL:
        await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Отчёты", web_app=WebAppInfo(url=config.WEBAPP_URL)))
        await bot.set_webhook(config.WEBAPP_URL + "tg", secret_token=config.HOOK_SECRET,
                              allowed_updates=["message", "callback_query"])
