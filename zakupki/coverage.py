"""Контроль покрытия: сколько закупок есть в ЕИС и сколько сохранили мы.

Смысл: жалоба «не все закупки приходят» проверяема. Берём наши поисковые
запросы, спрашиваем у ЕИС общее число извещений за период и сравниваем с
тем, что лежит в базе. Разрыв показывает, какие запросы проваливаются.

ЕИС отдаёт «более 77 000 записей» на широкие ОКПД2 — такие числа помечаем
как нижнюю границу, а не точное значение.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone

import requests
import urllib3

urllib3.disable_warnings()

BASE = 'https://zakupki.gov.ru/epz/order/extendedsearch/results.html'
UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
TOTAL_RE = re.compile(r'(более\s+)?([\d\s\xa0]{1,12})\s*запис', re.I)
MSK = timezone(timedelta(hours=3))
# Коды регионов в фильтре customerPlace ЕИС: Москва и Московская область.
REGION_PLACES = (('77000000000', 'Москва'), ('50000000000', 'Московская область'))


def parse_total(html):
    """('более 77 000 записей') -> (77000, True). Не найдено -> (None, False)."""
    block = ''
    marker = html.find('search-results__total')
    if marker >= 0:
        block = html[marker:marker + 400]
    match = TOTAL_RE.search(block) or TOTAL_RE.search(html)
    if not match:
        return None, False
    digits = re.sub(r'[^\d]', '', match.group(2) or '')
    if not digits:
        return None, False
    return int(digits), bool(match.group(1))


def eis_total(query, days=7, timeout=45, places=None):
    """Число извещений ЕИС по запросу в выбранных регионах.

    Без regions считает всю Россию — для наших ниш это завышает знаменатель,
    потому что база собирается по Москве и области.

    Возвращает (число|None, нижняя_граница, ошибка).
    """
    today = datetime.now(MSK).date()
    params = {
        'searchString': query,
        'morphology': 'on',
        'pageNumber': '1',
        'sortDirection': 'false',
        'recordsPerPage': '_10',
        'sortBy': 'UPDATE_DATE',
        'fz44': 'on',
        'af': 'on',
        'ca': 'on',
        'publishDateFrom': (today - timedelta(days=days)).strftime('%d.%m.%Y'),
        'publishDateTo': today.strftime('%d.%m.%Y'),
    }
    targets = places if places is not None else [None]
    totals, any_lower, errors = 0, False, []
    for place in targets:
        params_place = dict(params)
        if place:
            params_place['customerPlace'] = place
        try:
            resp = requests.get(BASE, params=params_place, verify=False, timeout=timeout,
                                headers={'User-Agent': UA})
            if resp.status_code != 200:
                errors.append(f'HTTP {resp.status_code}')
                continue
            total, lower_bound = parse_total(resp.text)
            if total is None:
                errors.append('счётчик не найден')
                continue
            totals += total
            any_lower = any_lower or lower_bound
        except Exception as exc:
            errors.append(f'{type(exc).__name__}')
    if not totals and errors:
        return None, False, errors[0]
    return totals, any_lower, None


def our_count(store, query, days=7):
    """Сколько закупок по этому запросу у нас, за тот же период."""
    words = [w for w in re.split(r'\W+', query.lower()) if len(w) > 3]
    if not words:
        return 0
    since = time.time() - days * 86400
    found = 0
    for (data, seen) in store.db.execute('SELECT data, first_seen FROM purchases'):
        if (seen or 0) < since:
            continue
        try:
            import json
            name = (json.loads(data).get('name') or '').lower()
        except Exception:
            continue
        if all(word in name for word in words):
            found += 1
    return found


def report(cfg, store, days=7, limit=12, pause=1.0):
    """Сравнение по первым запросам профиля. Возвращает список строк отчёта."""
    queries = [q for q in (cfg.get('queries') or []) if isinstance(q, str) and len(q) > 3]
    rows = []
    for query in queries[:limit]:
        total, lower_bound, error = eis_total(
            query, days=days, places=[code for code, _ in REGION_PLACES])
        ours = our_count(store, query, days=days)
        ratio = None
        if total:
            ratio = round(min(ours / total, 1.0) * 100)
        rows.append({'query': query, 'eis': total, 'lower_bound': lower_bound,
                     'ours': ours, 'percent': ratio, 'error': error})
        time.sleep(pause)
    rows.sort(key=lambda r: (r['percent'] is None, r['percent'] if r['percent'] is not None else 100))
    return rows


def format_report(rows, days=7):
    lines = [f'📊 Покрытие за {days} дней: Москва и область',
             '(ЕИС по региону против того, что лежит в базе)', '']
    for row in rows:
        if row['error']:
            lines.append(f"• {row['query'][:60]} — ошибка: {row['error']}")
            continue
        total = row['eis'] or 0
        mark = '≥' if row['lower_bound'] else ''
        percent = '—' if row['percent'] is None else f"{row['percent']}%"
        lines.append(f"• {row['query'][:60]}: ЕИС {mark}{total}, у нас {row['ours']} → {percent}")
    known = [r for r in rows if r['percent'] is not None]
    if known:
        average = round(sum(r['percent'] for r in known) / len(known))
        lines.append('')
        lines.append(f'Среднее покрытие по запросам: {average}%')
    return '\n'.join(lines)
