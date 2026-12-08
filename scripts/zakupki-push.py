#!/usr/bin/env python3
"""Отправка закупок из монитора в CRM (направление «Закупки»).

Что делает: берёт закупки из JSON и кладёт их в CRM по токену приёма. CRM
создаёт сделку в воронке «Закупки» на этапе «Найдена» — дальше её ведёт
человек руками (разбор, решение, заявка).

Почему скрипт, а не прямой парсер внутри CRM: `zakupki.gov.ru`, `torgi.gov.ru`
и площадки отдают данные только из российской сети. Монитор живёт там, где есть
российский выход, а CRM получает готовые строки.

Формат файла — массив объектов или один объект. Обязательные поля — только
`reg_number` и `title`:

    [
      {
        "reg_number": "0123456789012345678",   // реестровый номер, ключ дедупликации
        "title": "Поставка серверного оборудования",
        "platform": "eis",                      // eis | torgi_gov | rts | roseltorg | ...
        "customer": "АДМИНИСТРАЦИЯ ...",
        "nmck_rub": 4850000,                    // рубли; можно сразу nmck_cents
        "deadline": "2026-11-25T09:00:00+03:00",
        "url": "https://zakupki.gov.ru/...",
        "okpd2": "26.20.11",
        "profile": "железо",                    // профиль монитора
        "raw": { }                              // исходная запись, хранится целиком
      }
    ]

Использование:

    python3 scripts/zakupki-push.py --endpoint https://crm.example.ru/api/v1/zakupki/ingest/TOKEN lots.json
    python3 scripts/zakupki-push.py --endpoint ... lots.json --dry-run

Повторный запуск безопасен: ключ — реестровый номер, на повтор CRM отвечает
`reutilizado: true` и второй сделки не создаёт.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def centavos(zakupka: dict[str, Any]) -> dict[str, Any]:
    """Рубли → копейки: в CRM деньги всегда целые копейки."""
    saida = dict(zakupka)
    if "nmck_rub" in saida and "nmck_cents" not in saida:
        saida["nmck_cents"] = int(round(float(saida.pop("nmck_rub")) * 100))
    return saida


def enviar(endpoint: str, zakupka: dict[str, Any], timeout: float) -> tuple[int, dict[str, Any] | str]:
    corpo = json.dumps(zakupka, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=corpo,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as erro:
        return erro.code, erro.read().decode("utf-8", "replace")[:400]
    except urllib.error.URLError as erro:
        return 0, f"сеть недоступна: {erro.reason}"


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description="Отправить закупки в CRM")
    p.add_argument("--endpoint", required=True, help="URL вида .../api/v1/zakupki/ingest/<token>")
    p.add_argument("arquivo", help="JSON-файл со списком закупок")
    p.add_argument("--dry-run", action="store_true", help="показать, что будет отправлено, и выйти")
    p.add_argument("--timeout", type=float, default=30.0)
    args = p.parse_args(argv)

    caminho = Path(args.arquivo)
    try:
        dados = json.loads(caminho.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as erro:
        print(f"не прочитал {caminho}: {erro}", file=sys.stderr)
        return 2

    if isinstance(dados, dict):
        dados = [dados]
    if not isinstance(dados, list):
        print("ожидал массив закупок или один объект", file=sys.stderr)
        return 2

    criados = repetidos = recusados = 0

    for indice, zakupka in enumerate(dados, start=1):
        if not isinstance(zakupka, dict):
            print(f"[{indice}] пропуск: не объект")
            recusados += 1
            continue

        payload = centavos(zakupka)
        rotulo = payload.get("reg_number") or f"закупка {indice}"

        if args.dry_run:
            print(f"[{indice}] {rotulo}: {json.dumps(payload, ensure_ascii=False)}")
            continue

        status, corpo = enviar(args.endpoint, payload, args.timeout)

        if status in (200, 201):
            repetido = isinstance(corpo, dict) and corpo.get("data", {}).get("reutilizado")
            if repetido:
                repetidos += 1
                print(f"[{indice}] {rotulo}: уже был (повтор не создал копию)")
            else:
                criados += 1
                print(f"[{indice}] {rotulo}: принят")
        else:
            recusados += 1
            print(f"[{indice}] {rotulo}: отказ {status} — {corpo}", file=sys.stderr)

    if not args.dry_run:
        print(f"\nитого: принято {criados}, повторно {repetidos}, отказов {recusados}")
    return 0 if recusados == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
