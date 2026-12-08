"""Выгрузка найденных закупок в CRM (направление «Закупки»).

Зачем отдельный модуль, а не «сразу POST в CRM из воркера»:

* воркер бота живёт в своей очереди и своих повторах — падение HTTP в CRM
  не должно возвращать закупку в очередь анализа;
* CRM может быть выключена (стенд, переезд, обновление), а закупки найдены —
  они остаются в базе монитора и уйдут на следующем запуске;
* проверить разметку полей можно без сети: `para_lote` — чистая функция.

Поток: `python3 -m zakupki export --hours 48` печатает JSON, который принимает
`scripts/zakupki-push.py` (или `curl -X POST` в `/api/v1/zakupki/ingest/<token>`).

Деньги: в CRM — КОПЕЙКИ. Монитор хранит рубли во float, поэтому перевод
округляется до целого: 240000.0 ₽ → 24000000 копеек, без «240000.00000001».
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Iterable
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")

# Коды площадок в CRM (`platform` в карточке закупки) — фиксированный список.
# Всё, чего нет в таблице, уходит как `drugoe`: лучше «другое», чем выдуманный
# код, который в интерфейсе не выберется и сломает фильтр.
PLATAFORMAS = {
    "eis": "eis",
    "mos": "easuz",
    "easuz": "easuz",
    "torgi": "torgi_gov",
    "torgi.gov.ru": "torgi_gov",
    "rts": "rts",
    "ртс-тендер": "rts",
    "roseltorg": "roseltorg",
    "sber": "sber_ast",
    "sberbank-ast": "sber_ast",
    "etpgpb": "etpgpb",
}


def prazo_iso(texto: str | None) -> str | None:
    """`20.11.2026 06:00` (московское) → `2026-11-20T06:00:00+03:00`.

    Монитор хранит срок строкой без часового пояса; в CRM время с зоной, иначе
    «срок завтра» на сервере в UTC наступал бы на три часа позже, чем ждёт
    человек. Непонятный формат — None: без срока закупка не попадёт в
    напоминания, но и с выдуманной датой не попадёт тоже.
    """
    if not texto:
        return None
    for formato in ("%d.%m.%Y %H:%M", "%d.%m.%Y"):
        try:
            momento = datetime.strptime(texto.strip(), formato)
        except ValueError:
            continue
        return momento.replace(tzinfo=MSK).isoformat()
    return None


def plataforma(source: str | None, platform_text: str | None = None) -> str:
    """Код площадки для CRM по имени источника монитора."""
    for chave in (source, platform_text):
        if not chave:
            continue
        codigo = PLATAFORMAS.get(chave.strip().lower())
        if codigo:
            return codigo
    return "drugoe"


def reg_number(item: dict[str, Any]) -> str | None:
    """Реестровый номер в том виде, в каком его принимает CRM (11–25 цифр)."""
    bruto = str(item.get("reg_number") or "").strip()
    digitos = "".join(ch for ch in bruto if ch.isdigit())
    return digitos if 11 <= len(digitos) <= 25 else None


def para_lote(item: dict[str, Any]) -> dict[str, Any] | None:
    """Запись монитора → тело для `/api/v1/zakupki/ingest/<token>`.

    None означает «в CRM это отправлять нечем»: без реестрового номера или без
    названия закупка не станет строкой, которую человек узнает.
    """
    numero = reg_number(item)
    titulo = (item.get("name") or "").strip()
    if not numero or not titulo:
        return None

    preco = item.get("price")
    try:
        centavos = int(round(float(preco) * 100)) if preco not in (None, "") else None
    except (TypeError, ValueError):
        centavos = None

    lote: dict[str, Any] = {
        "reg_number": numero,
        "title": titulo[:500],
        "platform": plataforma(item.get("source"), item.get("platform")),
        "url": item.get("url") or None,
        "profile": item.get("source") or None,
        "raw": item,
    }
    if item.get("customer"):
        lote["customer"] = str(item["customer"])[:300]
    if centavos is not None:
        lote["nmck_cents"] = centavos
    prazo = prazo_iso(item.get("deadline"))
    if prazo:
        lote["deadline"] = prazo
    return lote


def exportar(itens: Iterable[dict[str, Any]], agora: datetime | None = None) -> list[dict[str, Any]]:
    """Список записей монитора → список тел для CRM, без дублей и просроченных.

    Просроченные отбрасываются здесь, а не в CRM: закупка, по которой срок уже
    вышел, в списке «что пришло» только мешает, а задача по ней не создастся.
    """
    agora = agora or datetime.now(MSK)
    vistos: set[str] = set()
    saida: list[dict[str, Any]] = []

    for item in itens:
        lote = para_lote(item)
        if not lote:
            continue
        if lote["reg_number"] in vistos:
            continue
        prazo = lote.get("deadline")
        if prazo:
            try:
                if datetime.fromisoformat(prazo) <= agora:
                    continue
            except ValueError:
                pass
        vistos.add(lote["reg_number"])
        saida.append(lote)

    return saida


def carregar_do_banco(store: Any, horas: int, limite: int = 500) -> list[dict[str, Any]]:
    """Записи монитора за последние N часов (по первому появлению)."""
    import time as _time

    corte = _time.time() - horas * 3600
    linhas = store.db.execute(
        "SELECT data FROM purchases WHERE first_seen >= ? ORDER BY first_seen DESC LIMIT ?",
        (corte, limite),
    ).fetchall()
    itens = []
    for linha in linhas:
        try:
            itens.append(json.loads(linha["data"]))
        except (TypeError, ValueError):
            continue
    return itens
