"""ИИ превращает свободный текст в записи. Суммы и имена после него проверяет код."""
import json
import logging
import re
from datetime import date, timedelta

import httpx

from . import config
from .notes import PHONE, item, parse_notes

log = logging.getLogger("ai")
KINDS = {"work", "part", "training", "expense", "payout"}
SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["items"],
    "properties": {"items": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["kind", "master", "title", "payments", "date"],
        "properties": {
            "kind": {"type": "string"}, "master": {"type": "string"}, "title": {"type": "string"},
            "date": {"type": "string"},
            "payments": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["amount", "method"],
                "properties": {"amount": {"type": "integer"}, "method": {"type": "string"}}}}}}}},
}
PROMPT = """Ты разбираешь записи учёта автосервиса в Бишкеке. Текст на русском, кыргызском или вперемешку.
Верни записи из текста. Ничего не придумывай и ничего не считай за автора.

kind:
- work: работа мастера с машиной, в том числе диагностика
- part: клиент оплатил запчасть
- training: оплата за обучение от практиканта
- expense: расход сервиса (герметик, прокладка, обед)
- payout: мастеру выдали деньги (аванс, зарплата)

master: имя точно из списка. Если человека нет в списке, верни имя как в тексте. Если имя не названо, верни "".
Если машину делали несколько мастеров и у каждого своя сумма, это отдельные записи.
title: машина и что сделали, коротко, без имени и суммы.
payments: суммы в сомах. Нет суммы: пустой список. method: "н" наличные, "мб", "т", "qr" (ККМ, Бакай Бизнес), "" если не сказано.
Число в названии модели (Камри 40, RX330) это не сумма.
date: YYYY-MM-DD, только если день назван в тексте, иначе "".

Сегодня {today}. Мастера: {masters}."""


def numbers_in(text: str) -> set[int]:
    joined = re.sub(r"(?<=\d)[ \u00a0](?=\d{3}(?!\d))", "", text)
    return {int(x) for t in (text, joined) for x in re.findall(r"\d+", t)}


def clean(data: dict, text: str, day: date, masters: list, default=None) -> list:
    out, low, nums = [], text.lower(), numbers_in(text)
    for r in data.get("items", [])[:40]:
        kind = str(r.get("kind", "")).lower()
        kind = kind if kind in KINDS else "work"
        warn, master, unknown = [], None, ""
        name = str(r.get("master", "")).strip()
        if name and kind in ("work", "part", "payout"):
            m = next((m for m in masters if name.lower() == m["name"].lower() or name.lower() in m["aliases"]), None)
            if not m:
                unknown = name[:60]
            # Имя принимаем, только если оно действительно есть в тексте.
            elif any(re.search(r"(?<!\w)" + re.escape(a), low) for a in [m["name"].lower(), *m["aliases"]]):
                master = m
        if not master and not unknown and kind in ("work", "part", "payout"):
            master = default
        pays = []
        for p in r.get("payments", []):
            a = int(p.get("amount", 0))
            if a > 0:
                method = str(p.get("method", "")).lower()
                pays.append({"a": a, "t": method if method in ("н", "мб", "т", "qr") else ""})
                if a not in nums:
                    warn.append(f"Суммы {a} нет в тексте цифрами, проверьте")
        d = day
        try:
            got = date.fromisoformat(r.get("date") or "")
            if config.today() - timedelta(days=400) <= got <= config.today():
                d = got
        except ValueError:
            pass
        i = item(d, kind, master, str(r.get("title", "")).strip(), pays, ". ".join(warn))
        i["unknown"] = unknown
        out.append(i)
    return out


async def ask(text: str, masters: list) -> dict:
    body = {
        "model": config.AI_MODEL, "max_tokens": 4000,
        "system": PROMPT.replace("{today}", config.today().isoformat()).replace(
            "{masters}", "; ".join(m["name"] + " (" + ", ".join(m["aliases"]) + ")" for m in masters)),
        "messages": [{"role": "user", "content": PHONE.sub("[телефон]", text)}],
        "output_config": {"format": {"type": "json_schema", "schema": SCHEMA}},
    }
    async with httpx.AsyncClient(timeout=25) as c:
        r = await c.post("https://api.anthropic.com/v1/messages", json=body, headers={
            "x-api-key": config.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01"})
    r.raise_for_status()
    return json.loads("".join(b["text"] for b in r.json()["content"] if b["type"] == "text"))


async def parse(text: str, day: date, masters: list, default=None):
    """Возвращает (items, сработал_ли_ИИ)."""
    if config.ANTHROPIC_API_KEY:
        try:
            return clean(await ask(text, masters), text, day, masters, default), True
        except Exception as e:  # бот должен работать и без ИИ
            log.warning("ИИ недоступен, разбираю по правилам: %s", type(e).__name__)
    return parse_notes(text, day, masters, default=default)[0], False
