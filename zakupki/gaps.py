"""Пустые лоты и повторные объявления.

Зачем: конкуренция в наших нишах высокая, но часть закупок не состоялась.
ЕИС в поиске не отдаёт статус «не состоялась» и число заявок, поэтому
используем два доступных сигнала:

1. Прямой статус площадки («Не состоялась», «Отменено») — есть у
   Сбербанк-АСТ, ТЭК-Торг, ЗаказРФ, Фабриканта.
2. Повторное объявление: та же закупка (заказчик + предмет) объявлена
   снова после того, как первый срок истёк. Значит, первый раз не
   состоялся — конкурентов не было или был один.

Оба сигнала — только Москва и область.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .sources import (MOSCOW_HINTS, OTHER_ABBR, OTHER_CITIES, OTHER_REGIONS,
                      POWER_PATTERN, _lower_blob)

MSK = ZoneInfo('Europe/Moscow')
FAIL_WORDS = ('не состоял', 'отмен')
GENERIC = set('оказание услуг выполнение работ поставка товаров для нужд '
              'системы информационной в на по и с'.split())


def normalize(name):
    """Ключ предмета закупки: без пунктуации, регионов и служебных слов."""
    text = (name or '').lower().replace('ё', 'е')
    text = re.sub(r'[^а-яa-z0-9 ]+', ' ', text)
    words = [w for w in text.split() if len(w) > 3 and w not in GENERIC]
    return ' '.join(sorted(words))


def deadline_of(item):
    raw = item.get('deadline') or ''
    for fmt in ('%d.%m.%Y %H:%M', '%d.%m.%Y'):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=MSK)
        except ValueError:
            continue
    return None


def in_moscow(item):
    blob = _lower_blob(item)
    if not MOSCOW_HINTS.search(blob):
        return False
    return not (OTHER_REGIONS.search(blob) or OTHER_CITIES.search(blob) or OTHER_ABBR.search(blob))


def failed_lots(cfg, store):
    """Лоты с прямым статусом «не состоялась» / «отменено»."""
    from .app import PROFILE_HARD_STOP, SERVICE_LOT  # локально: избегаем цикла

    now = datetime.now(MSK)
    out = []
    for row in store.db.execute('SELECT * FROM purchases ORDER BY id DESC'):
        item = json.loads(row['data'])
        name = item.get('name') or ''
        status = (item.get('status') or '').lower()
        if not any(w in status for w in FAIL_WORDS):
            continue
        if PROFILE_HARD_STOP.search(name) or not in_moscow(item):
            continue
        if not (SERVICE_LOT.search(name) or POWER_PATTERN.search(name)):
            continue
        url = item.get('url') or ''
        if 'sberb2b.ru/needs' in url or 'sberb2b.ru/request' in url:
            continue
        out.append(item)
    return out


def reannounced(cfg, store, horizon_days=45):
    """Активные лоты, которые объявлены повторно после истёкшего срока.

    Возвращает список (новый item, старый item). Новый — то, на что можно
    подать сейчас; старый — доказательство, что первый раз не состоялся.
    """
    from .app import PROFILE_HARD_STOP, SERVICE_LOT

    now = datetime.now(MSK)
    groups = {}
    for row in store.db.execute('SELECT * FROM purchases ORDER BY id DESC'):
        item = json.loads(row['data'])
        name = item.get('name') or ''
        if PROFILE_HARD_STOP.search(name):
            continue
        customer = item.get('customer') or ''
        if isinstance(customer, list):
            customer = ' '.join(str(x) for x in customer)
        key = (normalize(name), str(customer)[:80].lower())
        if not key[0]:
            continue
        groups.setdefault(key, []).append(item)

    pairs = []
    for key, items in groups.items():
        if len(items) < 2:
            continue
        dated = [(deadline_of(i), i) for i in items]
        dated = [(d, i) for d, i in dated if d]
        if len(dated) < 2:
            continue
        dated.sort(key=lambda x: x[0])
        first_deadline, first = dated[0]
        last_deadline, last = dated[-1]
        if last_deadline <= now:
            continue
        # Первый срок должен уже истечь, а новый — сдвинуться хотя бы на день.
        # Иначе это просто дубль одной и той же карточки, а не переобъявление.
        if first_deadline >= now:
            continue
        if (last_deadline - first_deadline) < timedelta(days=1):
            continue
        if (last_deadline - first_deadline) > timedelta(days=horizon_days):
            continue
        if not in_moscow(last):
            continue
        if not (SERVICE_LOT.search(last.get('name') or '') or POWER_PATTERN.search(last.get('name') or '')):
            continue
        pairs.append((last, first))
    return pairs


def build_digest(cfg, store, limit=40):
    """Текст для утренней отправки: повторные + несостоявшиеся."""
    from .app import _price_text, format_short

    now = datetime.now(MSK)
    lines = ['🕳 Пустые лоты · Москва и область · ' + now.strftime('%d.%m.%Y')]

    pairs = reannounced(cfg, store)
    if pairs:
        lines.append('')
        lines.append(f'🔁 Повторные объявления: {len(pairs)}')
        for last, first in pairs[:limit]:
            price = _price_text(last.get('price'))
            lines.append(f"• {last.get('name', '')[:150]}\n"
                         f"  {price} · срок {last.get('deadline') or '?'} · "
                         f"первый раз до {first.get('deadline') or '?'}\n"
                         f"  {last.get('url', '')}")

    failed = failed_lots(cfg, store)
    if failed:
        lines.append('')
        lines.append(f'⚠️ Не состоялись (статус площадки): {len(failed)}')
        for item in failed[:limit]:
            lines.append(f"• {item.get('name', '')[:150]}\n"
                         f"  {_price_text(item.get('price'))} · {item.get('deadline') or '?'}\n"
                         f"  {item.get('url', '')}")

    if len(lines) == 1:
        lines.append('')
        lines.append('Пока ничего не набралось. Собери закупки кнопкой «🔄 Собрать сейчас».')
    return '\n'.join(lines)


def run(cfg, store, send=True):
    text = build_digest(cfg, store)
    if send:
        from .telegram import api
        chats = [c.strip() for c in str(cfg['telegram'].get('chat_id') or '').split(',') if c.strip()]
        for chat in chats:
            try:
                api(cfg, 'sendMessage', {'chat_id': chat, 'text': text[:4000]})
            except Exception:
                pass
    return text


def daily(cfg, store, hour=9, force=False):
    """Утренняя отправка пустых лотов: раз в день, после указанного часа.

    Служба summary работает циклом и догоняет пропущенное после
    пробуждения Mac, поэтому отдельный launchd-таймер не нужен.
    """
    now = datetime.now(MSK)
    day = now.strftime('%Y-%m-%d')
    if not force and (now.hour < hour or store.meta('gaps-day') == day):
        return None
    text = run(cfg, store, send=True)
    store.set_meta('gaps-day', day)
    return text
