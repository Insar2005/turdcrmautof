"""Разбор заметок по правилам, без ИИ. Используется для архива и как запасной вариант."""
import re
from datetime import date

MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
PART = re.compile(r"свеч|проклад|герметик|предохран|реле|ламп|провод|термоусад|изолент|раз[ъь][её]м|расходник|масл|клемм", re.I)
TRAIN = re.compile(r"практикант|обучен|уч[её]б", re.I)
PAYOUT = re.compile(r"\b(аванс|зарплат\w*|зп|выдал\w*|отдал\w*|выплат\w*)\b", re.I)
METHODS = {"нал": "н", "н": "н", "мб": "мб", "м": "мб", "т": "т", "t": "т", "ккм": "qr", "qr": "qr", "кьюар": "qr"}
AMOUNT = re.compile(r"(?<![^\s\-–—])(\d{2,6})\s*(нал|мб|ккм|qr|кьюар|н|т|t|м)?(?![^\W_])(\s*сом\w*)?", re.I)
INVISIBLE = re.compile("[\u200e\u200f\u202a-\u202e]")
PHONE = re.compile(r"\+?\d[\d\s\-()]{8,}\d")


def norm(w: str) -> str:
    return re.sub(r"[:.,]", "", w).strip().lower()


def find_master(word, masters):
    w = norm(word)
    return next((m for m in masters if w == m["name"].lower() or w in m["aliases"]), None)


def parse_fragment(f: str):
    """'Фит 1000мб' -> ('Фит', [{a, t}])"""
    hits = list(AMOUNT.finditer(f))
    # Если способ оплаты указан хотя бы у одной суммы, голые числа считаем частью модели (Камри 40 1000мб).
    hits = [h for h in hits if h[2]] or hits[-1:]
    pays = [{"a": int(h[1]), "t": METHODS[h[2].lower()] if h[2] else ""} for h in hits]
    title = f
    for h in reversed(hits):
        title = title[:h.start()] + " " + title[h.end():]
    return re.sub(r"\s+", " ", title).strip(" -–—"), pays


def item(day, kind, master, title, pays, warn=""):
    return {"day": day.isoformat() if isinstance(day, date) else day, "kind": kind,
            "master_id": master["id"] if master else None, "unknown": "",
            "title": (title or "")[:200], "pays": pays, "warn": warn}


def parse_notes(text: str, day: date, masters: list, archive=False, default=None):
    """Возвращает (items, problems). В архиве problems[day] не даёт загрузить этот день."""
    items, problems, note = [], [], []
    ctx = {"cur": default, "day": day, "unknown": ""}
    last = None

    def flush():
        nonlocal note
        if archive and note and not any(i["master_id"] or i["unknown"] for i in note):
            problems.append((note[0]["day"], "skip", "заметка без мастеров пропущена: " + note[0]["title"]))
        else:
            items.extend(note)
        note = []

    for raw in text.splitlines():
        line = INVISIBLE.sub("", raw).replace("\u00a0", " ").strip()
        if not line:
            continue
        if line.startswith("="):
            if "NOTE" in line.upper():
                flush()
                ctx.update(cur=default, unknown="")
                last = None
            continue
        if m := re.match(r"Дата:\s*(\d{1,2})\s+([^\W\d_]+)\s+(\d{4})", line):
            flush()
            ctx.update(cur=default, unknown="")
            last = None
            if m[2].lower() in MONTHS:
                ctx["day"] = date(int(m[3]), MONTHS.index(m[2].lower()) + 1, int(m[1]))
            continue
        if m := re.match(r"Название:\s*(.*)", line):
            ctx["cur"] = find_master(m[1], masters) or default
            continue
        if re.search(r"[=*+]", line) or PHONE.fullmatch(line):
            continue
        line_master, first = ctx["cur"], True
        for f in re.split(r"[,;]", line):
            f = f.strip()
            if not f:
                continue
            if first and f.isdigit() and not (default and not note):
                first = False
                continue
            words = f.split()
            m = find_master(words[0], masters)
            if m:
                line_master, ctx["unknown"] = m, ""
                f = " ".join(words[1:])
                if not f:
                    ctx["cur"], last, first = m, None, False
                    continue
            title, pays = parse_fragment(f)
            if archive and not pays and not m and re.fullmatch(r"[^\W\d_]{2,}", f):
                # Слово без суммы: вероятно, имя мастера, которого нет в списке.
                ctx.update(unknown=f, cur=None)
                line_master, last, first = None, None, False
                continue
            if not title and pays and last and not m:
                last["pays"] += pays
                first = False
                continue
            method = any(p["t"] for p in pays)
            total = sum(p["a"] for p in pays)
            kind, warn = "work", ""
            if not pays:
                if archive:
                    problems.append((ctx["day"].isoformat(), "line", "нет суммы: " + f))
                    first = False
                    continue
            elif TRAIN.search(f):
                kind = "training"
            elif line_master and PAYOUT.search(f):
                kind = "payout"
            elif PART.search(title):
                kind = "part" if method and line_master else "expense"
            elif archive and not line_master and not ctx["unknown"]:
                kind = "expense"
            if kind == "work" and re.search(r"(^|\s)\d$", title) and total < 1000:
                warn = f"Проверьте: «{title[-1]} {total}» это сумма или часть модели?"
            last = item(ctx["day"], kind, line_master if kind not in ("expense", "training") else None, title, pays, warn)
            if ctx["unknown"] and not line_master and kind in ("work", "part"):
                last["unknown"] = ctx["unknown"]
                problems.append((last["day"], "block", "не знаю мастера «" + ctx["unknown"] + "»"))
            note.append(last)
            first = False
    flush()
    return items, problems
