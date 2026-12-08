from __future__ import annotations
import argparse
from contextlib import nullcontext
import importlib.util
import json
import os
import re
import signal
import shutil
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from .config import ROOT, load
from .store import Store, digest, encode, month
from .sources import (BrowserSources, MOSCOW_HINTS, OTHER_ABBR, OTHER_CITIES,
                       OTHER_REGIONS, POWER_PATTERN, PartialPass, _lower_blob,
                       region_allowed, selects, signals, snippet_fragments)
from .ai import Analyzer, Deferred, attach_contract, request_json
from .telegram import (api, authorized, set_reply_chat, keyboard, format_brief, format_details, format_short,
                       period_keyboard, reply_menu_keyboard, research_keyboard, niche_keyboard, queue_text, deliver_one, urgent, expired, deadline_datetime)


def open_store(cfg):
    directory = Path(cfg['data_dir'])
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    return Store(directory / 'monitor.sqlite3')


_CLIENT = None

# Мусорные категории, которые не должны попадать даже в обзор периода.
# Для уже проанализированных записей решает вердикт модели, а не этот фильтр.
PROFILE_HARD_STOP = re.compile(
    r'консультант\s*плюс|гарант|техэксперт|1с|игруш|лекарствен|медицинск|стоматолог|'
    r'шовн|реагент|салфетк|косметик|парфюмер|продукт|питани|рыб|мясо|яйц|блин|'
    r'топливо|шины|автомобил|мебел|столы|канцеляр|бумаг|картридж|принтер|мфу|'
    r'оргтехник|спорт|одежд|обув|хозяйствен|уборк|'
    r'освещен|лампы|пожар|сигнализац|дымоудал|вентиляц|'
    r'кругл|форум|выставк|синхронн|'
    r'декорац|мультимед|фестивал|'
    r'топливн|газобаллонн|бензин|горюч|масел|'
    r'реклам|стенд|\bрим\b|'
    r'запчаст|автотранспорт|стройматериал|'
    r'системн\w*\s+блок|обучающ\w*\s+контент|bite.?siz|'
    r'реставрац|культурн\w*\s+наслед|научно-проектн|памятник\w*\s+культур|'
    r'лицензи|право использования|предоставлен\w*\s+права|неисключительн|правообладател|'
    r'сопровожден\w*\s+программн\w*\s+обеспечен|'
    r'камис|мультифактор|стрелец|анализ счетов|'
    r'бухгалтерск|финансов\w*\s+аудит|аудиторск\w*\s+заключен|'
    r'фиброскоп|эндоскоп|гастроскоп|'
    r'капитальн\w*\s+ремонт|ремонт\w*\s+(?:помещен|здан|кровл|фасад)|'
    r'строительн\w*\s+работ|'
    r'дизельн|генератор', re.I)

from .niches import patterns as _niches_patterns


NICHE_PATTERNS = {
    'demining': re.compile(
        r'разминир|взрывоопасн\w*\s+предмет|неразорвавш|пиротехническ\w*\s+работ|'
        r'гуманитарн\w*\s+разминир|инженерн\w*\s+разминир|саперн\w*\s+сопровожден', re.I),
    'construction': re.compile(
        r'строительств|строительн|ремонт.*(?:здан|помещен|кабинет|офис|школ|детск|'
        r'административн|коридор|санузел|фасад|кровл|внутренн|аудитор|групп|класс|холл|лестниц)|'
        r'(?:здан|помещен|кабинет|офис|школ|детск|административн|коридор|санузел|фасад|кровл|'
        r'внутренн|аудитор|групп|класс|холл|лестниц).*ремонт|капитальн.*ремонт|'
        r'отделочн|косметическ.*ремонт|реконструкц', re.I),
    'power': re.compile(
        r'\bибп\b|\bups\b|бесперебойн|аккумуляторн\w*\s+батаре|батарейные модули', re.I),
    'servers': re.compile(
        r'сервер|серверн|\bсхд\b|\bцод\b|дата.?центр|стойк|виртуализац|гиперконверг', re.I),
    'ai': re.compile(
        r'искусственн\w*\s+интеллект|\bии\b|\bai\b|\bml\b|нейросет|машинн\w*\s+обучен|'
        r'нейронн\w*\s+сет|\bllm\b|\brag\b|чат-?бот|генеративн\w*\s+(?:модел|сет|ии)|'
        r'интеллектуальн\w*\s+(?:систем|анализ|обработк)|компьютерн\w*\s+зрен', re.I),
    'cctv': re.compile(
        r'видеонаблюден|видеокамер|\bcctv\b|видеорегистратор|видеоаналитик|'
        r'систем\w*\s+видеонаблюден|видеосервер|видеостен', re.I),
    'skud': re.compile(
        r'\bскуд\b|контрол\w*\s+доступа|систем\w*\s+контроля\s+доступа|турникет|'
        r'домофон|биометри\w*\s+доступ|электронн\w*\s+пропуск|считывател\w*\s+карт', re.I),
    'dev': re.compile(
        r'разработк\w*\s+(?:программн|мобильн|веб|информационн|автоматизированн)|'
        r'создани\w*\s+программн\w*\s+обеспечен|разработк\w*\s+по\b|'
        r'веб-?приложен|мобильн\w*\s+приложен|микросервис|\bapi\b|'
        r'исходн\w*\s+код|доработк\w*\s+программн', re.I),
    'it': re.compile(
        r'информацион|программ|\bит\b|компьютер|сетев|системн\w*\s+администрир|'
        r'сопровожден|обслуживан.*(?:ис|по|техник)|разработ|внедрен|интеграц|аудит', re.I),
}
# Расширенные словари (50 терминов на направление) перекрывают базовые.
NICHE_PATTERNS.update(_niches_patterns())

# Что не должно попадать в платный анализ даже после selects():
# лицензии, товарные поставки, стройка, медицина, питание, обучение, транспорт.
QUEUE_STOP = re.compile(
    r'консультант\s*плюс|гарант|техэксперт|\b1с\b|лицензи|право использования|'
    r'неисключительн|правообладател|'
    r'поставк\w*\s+(товар|оборудован|комплектующ|картридж|оргтехник|компьютер|сервер|техник|сертификат)|'
    r'закупк\w*\s+(товар|оборудован)|приобретен\w*\s+(товар|оборудован)|'
    r'картридж|расходн\w*\s+материал|бумаг|канцеляр|мебел|'
    r'капитальн\w*\s+ремонт|ремонт\w*\s+(помещен|здан|кровл|фасад)|строительн\w*\s+работ|'
    r'медицин|лекарствен|питани|охран\w*\s+услуг|уборк|обучени|образовательн|'
    r'бухгалтерск|финансов\w*\s+аудит|аудиторск|'
    r'автомобил|спецтехник|топлив|бензин|шины|пожар|сигнализац|вентиляц|кондиционер', re.I)

SERVICE_WORDS = re.compile(
    r'услуг|обслуживан|сопровожден|поддержк|администрирован|аудит|обследован|'
    r'разработ|внедрен|настройк|интеграц|автоматизац|диагностик|ремонт|'
    r'модернизац|развити|эксплуатац|установк|монтаж', re.I)


def niche_gate(item):
    """Пускает в платный анализ только услуги, попавшие в одно из направлений."""
    blob = json.dumps(item, ensure_ascii=False).lower().replace('ё', 'е')
    if QUEUE_STOP.search(blob):
        return False
    if not SERVICE_WORDS.search(blob):
        return False
    return any(pattern.search(blob) for pattern in NICHE_PATTERNS.values())

NICHE_TITLES = {'demining': '🛡 Разминирование', 'construction': '🏗 Стройка',
                'power': '🔋 Блоки питания', 'servers': '🖥 Серверы', 'it': '💼 IT',
                'ai': '🤖 ИИ', 'cctv': '📹 Видеонаблюдение',
                'skud': '🚪 СКУД', 'dev': '💻 Разработка ПО',
                'hardware': '🖥 Железо', 'gadgets': '🎥 Видеотехника'}


def shared_client(cfg):
    """Один Playwright на процесс.

    Повторный sync_playwright().start() после stop() в том же процессе
    падает с «Sync API inside the asyncio loop», поэтому loop-службы
    должны переиспользовать браузер, а не поднимать его каждый проход.
    """
    global _CLIENT
    # Тестовые/упрощённые клиенты не имеют .page: их нельзя переиспользовать
    # между вызовами, иначе monkeypatch BrowserSources перестаёт работать.
    if _CLIENT is None or getattr(_CLIENT, 'page', None) is None:
        _CLIENT = BrowserSources(cfg)
        _CLIENT.__enter__()
    return _CLIENT


def collect(cfg, store, source, days=0, client=None):
    count = matched = 0
    hours = None
    try:
        with nullcontext(client or shared_client(cfg)) as client:
            for item in client.collect(source, days):
                count += 1
                # Просроченные извещения не должны попадать в активную выдачу
                # и в разметку: они уже не участвуют.
                if not days and expired(item):
                    continue
                # Keyword signals decide what earns a paid analysis. Everything is
                # stored, but the LLM only sees plausible records: otherwise the
                # whole portal feed floods the queue and the budget.
                keep, sig = selects(item, cfg)
                if keep and not niche_gate(item):
                    keep = False
                    sig['queue_stop'] = ['1']
                matched += 1 if keep else 0
                pid = store.upsert(item, cfg['profile_version'], enqueue=keep)
                store.db.execute('INSERT OR REPLACE INTO decisions VALUES (?,?,?,?,?)',
                    (pid, store.get(pid)['version'], cfg['profile_version'], encode(sig), time.time()))
                if keep:
                    store.db.execute("UPDATE jobs SET priority=MAX(priority,10) WHERE purchase_id=? AND state='pending'", (pid,))
            hours = cfg['sources'][source].get('catchup_hours') if source == 'mos' and not days else None
            if hours:
                for item in client.collect_mos_closed(hours):
                    count += 1
                    keep, sig = selects(item, cfg)
                    if keep and not niche_gate(item):
                        keep = False
                        sig['queue_stop'] = ['1']
                    matched += 1 if keep else 0
                    pid = store.upsert(item, cfg['profile_version'], enqueue=keep)
                    store.db.execute('INSERT OR REPLACE INTO decisions VALUES (?,?,?,?,?)',
                        (pid, store.get(pid)['version'], cfg['profile_version'], encode(sig), time.time()))
        store.health(source, True, f'Получено {count}, к анализу {matched}; режим: ' +
                     ('история' if days else 'активные' + (' + завершённые' if hours else '')))
        return True
    except PartialPass as e:
        # Лимит страниц - не сбой: данные уже сохранены, охват помечен как неполный.
        store.health(source, True, f'Сохранено {count}, к анализу {matched}; неполный проход: {e}')
        return True
    except Exception as e:
        store.health(source, False, f'Сохранено {count}, сбор неполон: {type(e).__name__}: ' +
                     (str(e)[:300] if not isinstance(e, OSError) else 'сетевая ошибка'))
        # Ошибки источника пишем только в health/status. В Telegram их не
        # отправляем: при выключенном Mac они копятся и приходят пачкой.
        return False


def notify_worthy(cfg, item, result):
    """Immediate message only for records that pass the score floor.

    Weak matches stay in the database and in the daily summary, so the chat is
    not flooded with work that cannot pay for itself.
    """
    relevance = result.get('relevance')
    if relevance == 'relevant':
        pass
    elif relevance == 'review' and urgent(item, cfg['notifications']['urgent_hours']):
        pass
    else:
        return False
    floor = cfg['notifications'].get('min_score') or 0
    score = result.get('score')
    return not score or score >= floor


def notice_digest(item, result):
    """Ключ уведомления по смыслу, а не по версии записи.

    Версия меняется при любом обновлении карточки. Если включать её в ключ,
    одна и та же закупка приходит в Telegram повторно.
    """
    contract = result.get('contract') or {}
    return digest({'relevance': result.get('relevance'), 'score': result.get('score'),
                   'amount': contract.get('amount_rub'), 'deadline': item.get('deadline'),
                   'execution': result.get('execution'),
                   'unknowns': len(result.get('unknowns') or [])})[:20]


def worker_one(cfg, store, source_factory=BrowserSources, analyzer_factory=Analyzer):
    # Короткая аренда: упавший воркер не должен держать задание час.
    job = store.claim('jobs', lease_seconds=900)
    if not job:
        return False
    purchase = store.get(job['purchase_id'])
    if not purchase or purchase['version'] != job['version']:
        store.finish('jobs', job)
        return True
    with store.keep_lease('jobs', job, seconds=900):
        item = json.loads(purchase['data'])
        try:
            if job['kind'] == 'econ':
                if not cfg['api_key']:
                    raise Deferred('OPENROUTER_API_KEY не задан')
                from .market import market_report
                result = (json.loads(purchase['result'])
                          if purchase['result'] and purchase['result_version'] == purchase['version'] else {})
                # Резерв бюджета и сетевой вызов — вне транзакции БД.
                text = market_report(cfg, store, item, result)
                with store.transaction():
                    queue_text(store, 'econ:' + str(job['id']), text, chat_id=job.get('chat_id'))
                    store.finish('jobs', job)
                return True
            if (job['kind'] == 'details' and purchase['result'] and purchase['result_version'] == purchase['version']
                    and json.loads(purchase['result']).get('profile_version') == cfg['profile_version']):
                result = json.loads(purchase['result'])
            else:
                if not cfg['api_key']:
                    raise Deferred('OPENROUTER_API_KEY не задан')
                # Авто-анализ идёт по карточке: скачивание всех документов на
                # каждую закупку съедает часы и деньги. Полный разбор - по кнопке.
                read_docs = job['kind'] in ('details', 'docs') or cfg['documents'].get('read_on_analyze', False)
                read_card = read_docs or cfg['documents'].get('read_card_on_analyze', False)
                if read_card:
                    # Тот же браузер на процесс: повторный start/stop Playwright
                    # в worker-循环 ломается так же, как у коллекторов.
                    if source_factory is BrowserSources:
                        source_ctx = nullcontext(shared_client(cfg))
                    else:
                        source_ctx = source_factory(cfg)
                    with source_ctx as source:
                        fragments, warnings = source.enrich(item, with_documents=read_docs, with_card=True)
                else:
                    # Браузер не нужен: данные выдачи уже в записи. Это убирает
                    # запуск Chromium на каждую закупку.
                    fragments, warnings = snippet_fragments(item)
                store.set_meta('documents:' + purchase['id'], {
                    'version': purchase['version'], 'fragments': fragments, 'warnings': warnings, 'checked': time.time()})
                result = analyzer_factory(cfg, store).analyze(fragments, warnings)
                result['documents_hash'] = digest(fragments)
            # НМЦ из карточки площадки — фактическая сумма, если модель её не нашла.
            result = attach_contract(result, item)
            with store.transaction():
                current = store.get(purchase['id'])
                if current['version'] != job['version']:
                    store.finish('jobs', job)
                    return True
                store.db.execute('UPDATE purchases SET result=?,result_version=?,bucket=?,evaluated=? WHERE id=?',
                    (encode(result), job['version'], result['relevance'], time.time(), purchase['id']))
                if job['kind'] in ('details', 'docs'):
                    queue_text(store, 'response:' + str(job['id']), format_details(item, result), chat_id=job.get('chat_id'))
                elif (not item.get('historical') and cfg['notifications'].get('auto_send', True)
                      and notify_worthy(cfg, item, result)):
                    queue_text(store, 'notice:' + purchase['id'] + ':' + notice_digest(item, result),
                               format_brief(item, result), keyboard(store, purchase['id']), chat_id=job.get('chat_id'))
                store.finish('jobs', job)
        except Deferred as e:
            # 403/429 — отказ провайдера, а не свойство закупки. Повторяем
            # тихо через 5 минут и не шлём пользователю «анализ отложен».
            transient = 'HTTP 403' in str(e) or 'HTTP 429' in str(e)
            with store.transaction():
                store.db.execute("UPDATE purchases SET bucket='deferred' WHERE id=? AND version=?",
                                 (purchase['id'], job['version']))
                if (not transient and cfg['notifications'].get('auto_send', True)
                        and signals(item, cfg)['positive'] and not item.get('historical')):
                    queue_text(store, 'deferred:' + purchase['id'],
                               format_brief(item, {'relevance': 'deferred', 'unknowns': ['Анализ отложен: ' + str(e)]}),
                               keyboard(store, purchase['id']), chat_id=job.get('chat_id'))
                store.retry('jobs', job, delay=300 if transient else 3600, error=str(e))
        except Exception as e:
            # Тип ошибки недостаточен для разбора: храним и текст, обрезая его.
            detail = type(e).__name__ + ': ' + str(e)[:200]
            store.retry('jobs', job, error=detail)
            if job['attempts'] >= 3 and cfg['notifications'].get('auto_send', True):
                queue_text(store, 'job-error:' + purchase['id'],
                           'Не удалось проанализировать закупку после нескольких попыток: ' + item['url'] +
                           '\nЗадание сохранено, повтор запланирован. Подробности — в status.')
        return True

def _price_text(value):
    if value in (None, ''):
        return 'цена неизвестна'
    try:
        return f'{float(str(value).replace(" ", "").replace("₽", "").replace(",", ".")):,.0f}'.replace(',', ' ') + ' ₽'
    except (TypeError, ValueError):
        return str(value)


SERVICE_LOT = re.compile(
    r'обследован|аудит|автоматизац|документац|техническ\w*\s+задани|'
    r'администрир|сопровожден|обслуживан|настройк|внедрен|интеграц|'
    r'разработк|консалтинг|реинжиниринг|оптимизац|поддержк|монтаж', re.I)


def empty_keyboard():
    return {'inline_keyboard': [[
        {'text': '🔄 Собрать сейчас', 'callback_data': 'refresh'},
        {'text': '⬅️ Меню', 'callback_data': 'menu'},
    ]]}


def empty_lots_report(cfg, store, limit=40):
    """Пустые лоты: повторные объявления и статус «не состоялась»."""
    from .gaps import build_digest
    return build_digest(cfg, store, limit=limit)


def b2b_keyboard():
    return {'inline_keyboard': [[
        {'text': '🔄 Собрать B2B', 'callback_data': 'collect:b2b'},
        {'text': '⬅️ Меню', 'callback_data': 'menu'},
    ]]}


def b2b_report(cfg, store, limit=25):
    """Что сейчас есть в B2B-Center: активные закупки по сроку."""
    now = datetime.now(ZoneInfo('Europe/Moscow'))
    rows, seen = [], set()
    for row in store.db.execute('SELECT * FROM purchases ORDER BY id DESC'):
        item = json.loads(row['data'])
        if item.get('source') != 'b2b':
            continue
        name = item.get('name') or ''
        if PROFILE_HARD_STOP.search(name):
            continue
        if not region_allowed(item, cfg):
            continue
        dt = deadline_datetime(item)
        if not dt or dt <= now:
            continue
        key = item.get('url') or item.get('source_id')
        if key in seen:
            continue
        seen.add(key)
        result = (json.loads(row['result'])
                  if row['result'] and row['result_version'] == row['version'] else {})
        if result:
            if result.get('relevance') not in ('relevant', 'review'):
                continue
            if (result.get('relevance') == 'review'
                    and (result.get('score') or 0) < (cfg.get('notifications', {}).get('min_score') or 3)):
                continue
        else:
            # Без анализа показываем только то, что проходит профильный отбор:
            # в B2B много «поставить тмц» и прочего мусора.
            selected, _ = selects(item, cfg)
            if not selected:
                continue
        rows.append((dt, row, item, result))
    rows.sort(key=lambda x: x[0])
    shown = rows[:limit]
    lines = [f'🏢 B2B-Center: {len(rows)} активных'
             + (f', показаны первые {len(shown)}' if len(rows) > len(shown) else '')]
    if not rows:
        lines.append('Активных закупок нет. Нажми «🔄 Собрать B2B» — это отдельный сбор, '
                     'он идёт до 10 минут и не входит в общий цикл.')
    for dt, row, item, result in shown:
        if result:
            lines.append(format_short(item, result, row['bucket']))
        else:
            lines.append(f"• {item.get('name', 'Закупка')[:180]}\n"
                         f"Срок: {dt.strftime('%d.%m.%Y %H:%M')} · {_price_text(item.get('price'))}\n"
                         f"{item.get('url', '')}")
    return '\n\n'.join(lines)


def niche_report(cfg, store, slug, hours):
    """Активные закупки выбранного направления в окне до N часов."""
    pattern = NICHE_PATTERNS.get(slug)
    if not pattern:
        return 'Неизвестное направление.'
    floor = cfg.get('notifications', {}).get('min_score') or 3
    now = datetime.now(ZoneInfo('Europe/Moscow'))
    horizon = now + timedelta(hours=hours)
    rows = []
    seen = set()
    for row in store.db.execute('SELECT * FROM purchases ORDER BY id DESC'):
        item = json.loads(row['data'])
        dt = deadline_datetime(item)
        if not dt or dt <= now or dt > horizon:
            continue
        name = item.get('name') or ''
        if not pattern.search(name):
            continue
        if not region_allowed(item, cfg):
            continue
        # Профильный стоп-лист: направление не должно тащить пожарку,
        # топливную аппаратуру, рекламные стенды и прочее вне профиля.
        if PROFILE_HARD_STOP.search(name):
            continue
        key = item.get('url') or item.get('source_id') or item.get('id')
        if key in seen:
            continue
        seen.add(key)
        result = (json.loads(row['result']) if row['result'] and row['result_version'] == row['version'] else {})
        if result:
            relevance = result.get('relevance')
            if relevance not in ('relevant', 'review'):
                continue
            # «Уточнить» с низким score — это мусор из выдачи, не показываем.
            if relevance == 'review' and (result.get('score') or 0) < floor:
                continue
        rows.append((dt, row, item, result))
    rows.sort(key=lambda x: x[0])
    shown = rows[:60]
    title = NICHE_TITLES.get(slug, slug)
    window = f'{hours} ч' if hours < 24 else f'{hours // 24} дн.'
    lines = [f'{title} · до {window}: {len(rows)} активных по профилю' +
             (f', показаны первые {len(shown)}' if len(rows) > len(shown) else '')]
    if not rows:
        lines.append('В этом окне ничего нет. Нажми «🔄 Собрать сейчас», затем повтори.')
    for dt, row, item, result in shown:
        if result:
            lines.append(format_short(item, result, row['bucket']))
        else:
            lines.append(f"• {item.get('name', 'Закупка')[:180]}\n"
                         f"Срок: {dt.strftime('%d.%m.%Y %H:%M')} · {_price_text(item.get('price'))}\n"
                         f"{item.get('url', '')}")
    return '\n\n'.join(lines)


def sources_report(cfg, store):
    health = {r['source']: r for r in store.db.execute('SELECT * FROM health')}
    enabled = [name for name, opts in cfg['sources'].items() if opts.get('enabled')]
    lines = [f'🌐 Площадки в работе: {len(enabled)}', 'Сбор только по кнопке «🔄 Собрать сейчас».', '']
    for name in enabled:
        h = health.get(name)
        if h:
            mark = ' — отдельная кнопка' if cfg['sources'][name].get('refresh', True) is False else ''
            lines.append(f"• {name}{mark}: {'OK' if h['ok'] else 'СБОЙ'} — {h['detail'][:120]}")
        else:
            lines.append(f'• {name}: ещё не было сбора')
    return '\n'.join(lines)


def period_report(cfg, store, hours):
    now = datetime.now(ZoneInfo('Europe/Moscow'))
    cutoff = time.time() - hours * 3600
    rows = store.db.execute('SELECT * FROM purchases WHERE first_seen>=? ORDER BY first_seen DESC',
                            (cutoff,)).fetchall()
    total = 0
    active = []
    floor = cfg['notifications'].get('min_score') or 0
    for row in rows:
        item = json.loads(row['data'])
        dt = deadline_datetime(item)
        if not dt or dt <= now or item.get('historical'):
            continue
        total += 1
        if PROFILE_HARD_STOP.search(item.get('name') or ''):
            continue
        result = (json.loads(row['result']) if row['result'] and row['result_version'] == row['version']
                  else {})
        if result:
            # Уже оплаченный анализ: показываем только то, что прошло порог.
            if result.get('relevance') not in ('relevant', 'review'):
                continue
            if (result.get('score') or 0) < floor:
                continue
        else:
            # Без анализа — только профильный отбор и без мусорных категорий.
            selected, _ = selects(item, cfg)
            if not selected or PROFILE_HARD_STOP.search(item.get('name') or ''):
                continue
        active.append((row, item, result))
    shown = active[:60]
    lines = [f'За последние {hours} ч: {len(active)} по профилю (из {total} собранных)' +
             (f', показаны первые {len(shown)}' if len(active) > len(shown) else '')]
    if not active:
        lines.append('Нет закупок по профилю. Мусорные категории не показываю.')
    for row, item, result in shown:
        if result:
            lines.append(format_short(item, result, row['bucket']))
        else:
            price = item.get('price')
            money = (f'{float(price):,.0f}'.replace(',', ' ') + ' ₽') if price else 'цена неизвестна'
            deadline = item.get('deadline') or 'не указан'
            lines.append(f"• {item.get('name', 'Закупка')[:180]}\nСрок: {deadline} · {money}\n{item.get('url', '')}")
    return '\n\n'.join(lines)


def deadline_report(cfg, store, days):
    """Активные заявки, у которых срок подачи истекает в ближайшие N дней."""
    now = datetime.now(ZoneInfo('Europe/Moscow'))
    horizon = now + timedelta(days=days)
    rows = store.db.execute('SELECT * FROM purchases ORDER BY id DESC').fetchall()
    total = 0
    active = []
    floor = cfg['notifications'].get('min_score') or 0
    for row in rows:
        item = json.loads(row['data'])
        if item.get('historical') or PROFILE_HARD_STOP.search(item.get('name') or ''):
            continue
        dt = deadline_datetime(item)
        if not dt or dt <= now or dt > horizon:
            continue
        total += 1
        result = (json.loads(row['result']) if row['result'] and row['result_version'] == row['version']
                  else {})
        if result:
            if result.get('relevance') not in ('relevant', 'review'):
                continue
            if (result.get('score') or 0) < floor:
                continue
        else:
            selected, _ = selects(item, cfg)
            if not selected:
                continue
        active.append((dt, row, item, result))
    active.sort(key=lambda x: x[0])
    shown = active[:60]
    lines = [f'Заявки со сроком окончания в ближайшие {days} дн.: {len(active)} по профилю (из {total} с дедлайном)' +
             (f', показаны первые {len(shown)}' if len(active) > len(shown) else '')]
    if not active:
        lines.append('Нет активных заявок по профилю с таким сроком.')
    for dt, row, item, result in shown:
        if result:
            lines.append(format_short(item, result, row['bucket']))
        else:
            price = item.get('price')
            money = (f'{float(price):,.0f}'.replace(',', ' ') + ' ₽') if price else 'цена неизвестна'
            lines.append(f"• {item.get('name', 'Закупка')[:180]}\nСрок: {item.get('deadline') or 'не указан'} · {money}\n{item.get('url', '')}")
    return '\n\n'.join(lines)


def effort_report(cfg, store, days=10, slug=None):
    """Короткие работы: оценённые трудозатраты не больше N дней."""
    floor = cfg['notifications'].get('min_score') or 0
    rows = store.db.execute('SELECT * FROM purchases ORDER BY id DESC').fetchall()
    active = []
    for row in rows:
        item = json.loads(row['data'])
        dt = deadline_datetime(item)
        if not dt or dt <= datetime.now(ZoneInfo('Europe/Moscow')):
            continue
        if item.get('historical') or PROFILE_HARD_STOP.search(item.get('name') or ''):
            continue
        if slug and not (NICHE_PATTERNS.get(slug) or re.compile(r'(?!)')).search(item.get('name') or ''):
            continue
        if not row['result'] or row['result_version'] != row['version']:
            continue
        result = json.loads(row['result'])
        if result.get('relevance') not in ('relevant', 'review'):
            continue
        if (result.get('score') or 0) < floor:
            continue
        try:
            effort = float(result.get('effort_days'))
        except (TypeError, ValueError):
            continue
        if effort > days:
            continue
        active.append((effort, result.get('score') or 0, row, item, result))
    active.sort(key=lambda x: (x[0], -x[1]))
    lines = [f'⚡ Короткие работы до {days} дн.: {len(active)}']
    if not active:
        lines.append('Нет проанализированных закупок с трудозатратами до ' + str(days) + ' дней.')
    for effort, score, row, item, result in active[:40]:
        lines.append(format_short(item, result, row['bucket']))
    return '\n\n'.join(lines)


def shortlist_report(cfg, store, hours=24, slug=None):
    cutoff = time.time() - hours * 3600
    floor = cfg.get('economics', {}).get('min_value_per_day_rub') or 0
    rows = store.db.execute('SELECT * FROM purchases WHERE first_seen>=? ORDER BY first_seen DESC',
                            (cutoff,)).fetchall()
    shown = []
    for row in rows:
        item = json.loads(row['data'])
        dt = deadline_datetime(item)
        if not dt or dt <= datetime.now(ZoneInfo('Europe/Moscow')) or item.get('historical') or not row['result']:
            continue
        if slug and not (NICHE_PATTERNS.get(slug) or re.compile(r'(?!)')).search(item.get('name') or ''):
            continue
        if row['result_version'] != row['version']:
            continue
        result = json.loads(row['result'])
        score = result.get('score') or 0
        if result.get('relevance') not in ('relevant', 'review') or score < (cfg['notifications'].get('min_score') or 0):
            continue
        per_day = (result.get('contract') or {}).get('per_day_rub')
        if per_day is not None and floor and per_day < floor:
            continue
        shown.append((score, per_day or 0, row, item, result))
    shown.sort(key=lambda x: (x[0], x[1]), reverse=True)
    shown = shown[:30]
    lines = [f'✅ Подходящие за {hours} ч: {len(shown)}']
    if not shown:
        lines.append('Пока нет закупок с вердиктом и порогом 20 000 ₽/день. Смотри «нужно уточнить» в периодах.')
    for score, per_day, row, item, result in shown:
        lines.append(format_short(item, result, row['bucket']))
    return '\n\n'.join(lines)


def research_items(store):
    """Выбранные пользователем номера из research-файла, в порядке номеров."""
    try:
        numbers = json.loads((ROOT / 'docs' / 'research-selection.json').read_text(encoding='utf-8'))['numbers']
        mapping = json.loads((ROOT / 'docs' / 'ai-research-map.json').read_text(encoding='utf-8'))
    except (OSError, ValueError, KeyError):
        return []
    rows = {}
    for row in store.db.execute('SELECT id,version,data FROM purchases'):
        try:
            item = json.loads(row['data'])
        except ValueError:
            continue
        rows[item.get('url')] = (row, item)
    out = []
    for number in numbers:
        url = mapping.get(str(number))
        if not url or url not in rows:
            continue
        row, item = rows[url]
        out.append({'number': number, 'name': item.get('name') or 'Закупка',
                    'price': item.get('price'), 'url': url,
                    'pid': row['id'], 'version': row['version']})
    return out


def research_menu(store):
    items = research_items(store)
    if not items:
        return 'Список пуст: проверь docs/research-selection.json.', period_keyboard()
    lines = ['⭐ Мои закупки — выбери номер, пришлю карточку, документы и разбор:', '']
    for it in items:
        price = f"{it['price']:,.0f}".replace(',', ' ') + ' ₽' if it['price'] else 'цена не указана'
        lines.append(f"{it['number']}. {it['name'][:140]} — {price}")
    return '\n'.join(lines), research_keyboard(items)


def summary(cfg, store, force=False):
    now = datetime.now(ZoneInfo('Europe/Moscow'))
    day = now.strftime('%Y-%m-%d')
    if not force and (not cfg['notifications'].get('auto_summary', True)
                      or now.hour < cfg['notifications']['summary_hour_moscow']
                      or store.meta('summary-day') == day):
        return
    since = store.meta('summary-since', time.time() - 86400)
    rows = store.db.execute("SELECT * FROM purchases WHERE MAX(updated,evaluated)>=? AND bucket IN ('review','relevant','deferred')", (since,)).fetchall()
    entries = []
    seen_ids = set(store.meta('summary-seen', []) or [])
    for row in rows:
        item = json.loads(row['data'])
        if row['id'] in seen_ids or item.get('historical') or expired(item):
            continue
        result = json.loads(row['result']) if row['result'] and row['result_version'] == row['version'] else {'unknowns': ['Анализ отложен']}
        contract = result.get('contract') or {}
        entries.append((result.get('score') or 0, contract.get('amount_rub') or item.get('price') or 0, row, item, result))
    # Самые дорогие и высоко оценённые сверху: иначе сводка превращается в свалку.
    entries.sort(key=lambda e: (e[0], e[1]), reverse=True)
    limit = int(cfg['notifications'].get('summary_limit', 20) or 20)
    shown = entries[:limit]
    if not shown:
        return
    lines = ['Сводка закупок за период с ' + datetime.fromtimestamp(since, ZoneInfo('Europe/Moscow')).isoformat() +
             f' — показано {len(shown)} из {len(entries)}, по оценке и сумме']
    for score, amount, row, item, result in shown:
        lines.append(format_short(item, result, row['bucket']))
    api_limit = cfg['ai'].get('monthly_limit_usd')
    limit_text = f'${api_limit}' if api_limit is not None else 'без лимита'
    lines.append(f'API: расходы и резервы ${store.spent():.4f} / {limit_text}')
    health = store.db.execute('SELECT * FROM health').fetchall()
    lines.extend(f"Источник {r['source']}: {'OK' if r['ok'] else 'СБОЙ'}; {r['detail']}" for r in health)
    with store.transaction():
        queue_text(store, 'summary:' + day + (':' + str(time.time()) if force else ''), '\n\n'.join(lines))
        store.set_meta('summary-day', day)
        store.set_meta('summary-since', time.time())
        store.set_meta('summary-seen', list(seen_ids | {row['id'] for _, _, row, _, _ in shown})[-2000:])


def item_from_link(url):
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or '').lower()
    if host == 'zakupki.mos.ru' and re.fullmatch(r'/auction/\d+', parsed.path):
        sid = parsed.path.rsplit('/', 1)[1]
        return {'source': 'mos', 'source_id': sid, 'name': 'Закупка по ссылке', 'url': url}
    if host in ('zakupki.gov.ru', 'www.zakupki.gov.ru'):
        qs = urllib.parse.parse_qs(parsed.query)
        reg = (qs.get('regNumber') or qs.get('purchaseNoticeNumber') or [''])[0]
        if not reg.isdigit():
            return None
        return {'source': 'eis', 'source_id': reg, 'reg_number': reg,
                'name': 'Закупка по ссылке', 'url': url}
    if host in ('roseltorg.ru', 'www.roseltorg.ru') and re.fullmatch(r'/procedure/\d+', parsed.path):
        reg = parsed.path.rsplit('/', 1)[1]
        path = ('/223/purchase/public/purchase/info/common-info.html' if len(reg) == 11
                else '/epz/order/notice/ea20/view/common-info.html')
        return {'source': 'eis', 'source_id': reg, 'reg_number': reg, 'name': 'Закупка по ссылке',
                'url': 'https://zakupki.gov.ru' + path + '?regNumber=' + reg}
    return None


def handle_update(cfg, store, update):
    callback = update.get('callback_query')
    msg = callback or update.get('message') or update.get('edited_message')
    if not msg or not authorized(cfg, msg):
        return
    chat_id = (callback.get('message', {}).get('chat', {}).get('id')
               if callback else msg.get('chat', {}).get('id'))
    set_reply_chat(chat_id)
    if callback:
        api(cfg, 'answerCallbackQuery', {'callback_query_id': callback['id'], 'text': 'Принято'})
        data = callback.get('data', '')
        action, _, short = data.partition(':')
        if action == 'niche':
            parts = short.split(':')
            slug = parts[0]
            if slug not in NICHE_PATTERNS:
                return
            if len(parts) == 1:
                queue_text(store, 'niche-menu:' + str(update['update_id']) + ':' + slug,
                           NICHE_TITLES.get(slug, slug) + ': выбери срок.',
                           niche_keyboard(slug))
                return
            if parts[1] == 'shortlist':
                queue_text(store, 'niche-shortlist:' + str(update['update_id']) + ':' + slug,
                           shortlist_report(cfg, store, 24, slug), niche_keyboard(slug))
                return
            if parts[1] == 'effort':
                queue_text(store, 'niche-effort:' + str(update['update_id']) + ':' + slug,
                           effort_report(cfg, store, 10, slug), niche_keyboard(slug))
                return
            try:
                hours = int(parts[1])
            except ValueError:
                return
            queue_text(store, 'niche-report:' + str(update['update_id']) + ':' + slug + ':' + str(hours),
                       niche_report(cfg, store, slug, hours), niche_keyboard(slug))
            return
        if action == 'empty':
            queue_text(store, 'empty:' + str(update['update_id']),
                       empty_lots_report(cfg, store), empty_keyboard())
            return
        if action == 'b2b':
            queue_text(store, 'b2b:' + str(update['update_id']),
                       b2b_report(cfg, store), b2b_keyboard())
            return
        if action == 'collect' and short == 'b2b':
            if refresh_busy(store):
                queue_text(store, 'collect-busy:' + str(update['update_id']),
                           'Сбор уже идёт. Дождись сводки.')
                return
            store.set_meta('refresh:running', time.time())
            queue_text(store, 'collect-b2b-start:' + str(update['update_id']),
                       'Запускаю сбор B2B-Center. Он медленный: до 10 минут, пришлю сводку.')
            subprocess.Popen([sys.executable, '-m', 'zakupki', 'collect-one', '--source', 'b2b'],
                             cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             env=os.environ.copy(), start_new_session=True)
            return
        if action == 'sources':
            queue_text(store, 'sources:' + str(update['update_id']),
                       sources_report(cfg, store), period_keyboard())
            return
        if action == 'period':
            try:
                hours = int(short)
            except ValueError:
                return
            queue_text(store, 'period:' + str(update['update_id']) + ':' + str(hours),
                       period_report(cfg, store, hours), period_keyboard())
            return
        if action == 'link':
            queue_text(store, 'link-prompt:' + str(update['update_id']),
                       'Пришли ссылку на закупку — ЕИС, 223-ФЗ, mos.ru или Росэлторг. '
                       'Сделаю разбор карточки и документов.')
            return
        if action == 'refresh':
            if refresh_busy(store):
                queue_text(store, 'refresh-busy:' + str(update['update_id']),
                           'Сбор уже идёт. Дождись сообщения о завершении.')
                return
            store.set_meta('refresh:running', time.time())
            queue_text(store, 'refresh-start:' + str(update['update_id']),
                       'Запускаю ручной сбор всех источников. Это может занять несколько минут.')
            subprocess.Popen([sys.executable, '-m', 'zakupki', 'refresh'], cwd=str(ROOT),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             env=os.environ.copy(), start_new_session=True)
            return
        if action == 'menu':
            queue_text(store, 'menu:' + str(update['update_id']),
                       'Меню: период, подходящие, мои закупки, анализ по ссылке.',
                       period_keyboard())
            return
        if action == 'research':
            if short == 'menu':
                text, markup = research_menu(store)
                queue_text(store, 'research-menu:' + str(update['update_id']), text, markup)
                return
            try:
                number = int(short)
            except ValueError:
                return
            selected = {x['number']: x for x in research_items(store)}
            chosen = selected.get(number)
            if not chosen:
                queue_text(store, 'research-missing:' + str(update['update_id']),
                           f'Закупка №{number} не найдена в базе.')
                return
            store.enqueue(chosen['pid'], chosen['version'], 'details',
                          'research-' + str(update['update_id']), chat_id=chat_id)
            store.db.execute("UPDATE jobs SET priority=100 WHERE purchase_id=? AND state='pending'",
                             (chosen['pid'],))
            queue_text(store, 'research-queued:' + str(update['update_id']),
                       f"№{number}. {chosen['name']}\n{chosen['url']}\n\n"
                       'Анализирую карточку и документы. Результат придёт отдельным сообщением.')
            return
        if action == 'effort':
            try:
                days = int(short)
            except ValueError:
                days = 10
            queue_text(store, 'effort:' + str(update['update_id']) + ':' + str(days),
                       effort_report(cfg, store, days), period_keyboard())
            return
        if action == 'deadline':
            try:
                days = int(short)
            except ValueError:
                return
            queue_text(store, 'deadline:' + str(update['update_id']) + ':' + str(days),
                       deadline_report(cfg, store, days), period_keyboard())
            return
        if action == 'shortlist':
            try:
                hours = int(short)
            except ValueError:
                hours = 24
            queue_text(store, 'shortlist:' + str(update['update_id']) + ':' + str(hours),
                       shortlist_report(cfg, store, hours), period_keyboard())
            return
        pid = store.meta('button:' + short)
        row = store.get(pid) if pid else None
        if not row:
            return
        if action in ('yes', 'no'):
            store.db.execute('UPDATE purchases SET feedback=? WHERE id=?', (action, pid))
            queue_text(store, 'feedback:' + str(update['update_id']), 'Оценка сохранена. Изменение правил поиска требует проверки.')
        elif action in ('details', 'docs', 'econ'):
            store.enqueue(pid, row['version'], action, 'update-' + str(update['update_id']), chat_id=chat_id)
            store.db.execute("UPDATE jobs SET priority=100 WHERE purchase_id=? AND state='pending'", (pid,))
            if action == 'econ':
                queue_text(store, 'econ-queued:' + str(update['update_id']),
                           'Считаю рынок: ищу реальные предложения и цены. Отчёт придёт отдельным сообщением.')
        return
    text = msg.get('text', '')
    if text.strip() == '🧩 Меню':
        queue_text(store, 'menu:' + str(update['update_id']),
                   'Меню приложений: выбери нужную кнопку.', period_keyboard())
        return
    if text.startswith('/summary'):
        summary(cfg, store, force=True)
    elif text.startswith('/menu'):
        queue_text(store, 'menu:' + str(update['update_id']),
                   'Меню приложений: выбери нужную кнопку.', period_keyboard())
    elif text.startswith('/refresh'):
        if refresh_busy(store):
            queue_text(store, 'refresh-busy:' + str(update['update_id']),
                       'Сбор уже идёт. Дождись сообщения о завершении.')
        else:
            store.set_meta('refresh:running', time.time())
            queue_text(store, 'refresh-start:' + str(update['update_id']),
                       'Запускаю ручной сбор всех источников. Это может занять несколько минут.')
            subprocess.Popen([sys.executable, '-m', 'zakupki', 'refresh'], cwd=str(ROOT),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             env=os.environ.copy(), start_new_session=True)
    elif text.startswith('/status'):
        queue_text(store, 'status:' + str(update['update_id']), encode(status(cfg, store)))
    elif text.startswith('/period'):
        try:
            hours = int(text.split(maxsplit=1)[1]) if len(text.split()) > 1 else 4
        except ValueError:
            hours = 4
        queue_text(store, 'period:' + str(update['update_id']),
                   period_report(cfg, store, hours), period_keyboard())
    elif text.startswith('/today'):
        queue_text(store, 'shortlist:' + str(update['update_id']),
                   shortlist_report(cfg, store, 24), period_keyboard())
    elif text.startswith('/short'):
        try:
            days = int(text.split(maxsplit=1)[1]) if len(text.split()) > 1 else 10
        except ValueError:
            days = 10
        queue_text(store, 'effort:' + str(update['update_id']) + ':' + str(days),
                   effort_report(cfg, store, days), period_keyboard())
    elif text.startswith('/deadline'):
        try:
            days = int(text.split(maxsplit=1)[1]) if len(text.split()) > 1 else 3
        except ValueError:
            days = 3
        queue_text(store, 'deadline:' + str(update['update_id']) + ':' + str(days),
                   deadline_report(cfg, store, days), period_keyboard())
    elif text.startswith('/research'):
        menu_text, markup = research_menu(store)
        queue_text(store, 'research-menu:' + str(update['update_id']), menu_text, markup)
    elif text.startswith('/start') or text.startswith('/help'):
        queue_text(store, 'help:' + str(update['update_id']),
                   'Автоматические объявления отключены. Нажми «🧩 Меню» внизу или /menu — все кнопки. '
                   '/research — мои закупки по номерам, /today — подходящие, /period 4 — новые за период, '
                   '/deadline 3 — истекают за 3 дня, /status — состояние. Ссылку на закупку можно прислать в чат. '
                   'Участие и подача заявки — вручную.',
                   reply_menu_keyboard())
    else:
        import re
        match = re.search(r'https://[^\s<>]+', text)
        if not match:
            return
        url = match.group(0)
        item = item_from_link(url)
        if not item:
            queue_text(store, 'unsupported:' + str(update['update_id']),
                       'Ссылка не распознана. Поддерживаются ЕИС (включая 223-ФЗ), mos.ru и числовые ссылки Росэлторга.')
            return
        # A manual link must not overwrite a richer collected record.
        pid = 'eis:' + item['reg_number'] + ':0' if item.get('reg_number') else 'mos:' + item['source_id']
        existing = store.get(pid)
        if not existing:
            store.upsert(item, cfg['profile_version'])
            existing = store.get(pid)
        store.enqueue(pid, existing['version'], 'docs', 'update-' + str(update['update_id']), chat_id=chat_id)
        store.db.execute("UPDATE jobs SET priority=100 WHERE purchase_id=? AND state='pending'", (pid,))
        queue_text(store, 'accepted:' + str(update['update_id']), 'Закупка поставлена в очередь анализа.')


def bot_once(cfg, store):
    if not all(cfg['telegram'].values()):
        return False
    updates = api(cfg, 'getUpdates', {'offset': store.meta('bot-offset', 0), 'timeout': 30})
    for update in updates:
        # Persist only after durable enqueue. Job keys make replay safe.
        handle_update(cfg, store, update)
        store.set_meta('bot-offset', update['update_id'] + 1)
    return True


def status(cfg, store):
    return {'purchases': store.db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0],
            'jobs': dict(store.db.execute('SELECT state,COUNT(*) FROM jobs GROUP BY state').fetchall()),
            'outbox': dict(store.db.execute('SELECT state,COUNT(*) FROM outbox GROUP BY state').fetchall()),
            'api_cost_and_reservations_usd': store.spent(),
            'credentials': {'openrouter': bool(cfg['api_key']), 'telegram': all(cfg['telegram'].values())},
            'sources': [dict(r) for r in store.db.execute('SELECT * FROM health')],
            'enabled_sources': [s for s,v in cfg['sources'].items() if v['enabled']]}


def doctor(cfg):
    modules = ['playwright', 'pdfplumber', 'docx', 'openpyxl']
    return {'python_modules': {m: bool(importlib.util.find_spec(m)) for m in modules},
            'ocr': bool(shutil.which('tesseract')), 'libreoffice': bool(shutil.which('libreoffice')),
            'api_key_set': bool(cfg['api_key']), 'telegram_configured': all(cfg['telegram'].values()),
            'model': cfg['ai']['model'], 'budget_usd': cfg['ai']['monthly_limit_usd'],
            'proxy_configured': bool((cfg.get('proxy') or {}).get('server'))}


def refresh_busy(store, limit_seconds=1800):
    """Сбор считается идущим не дольше 30 минут, иначе метка устарела."""
    started = float(store.meta('refresh:running', 0) or 0)
    return bool(started) and (time.time() - started) < limit_seconds


def _collect_source(cfg, store, source, timeout):
    """Сбор одного источника отдельным процессом с жёстким таймаутом.

    Playwright умеет зависнуть внутри page.goto/evaluate навсегда: процесс
    жив, CPU почти ноль, соединений нет. Такой источник нельзя держать
    в общем цикле — он блокирует весь сбор. Поэтому каждый источник идёт
    своим процессом, а по таймауту убивается вся группа процессов.

    Возвращает 'ok' | 'timeout' | 'error'.
    """
    cmd = [sys.executable, '-m', 'zakupki', 'collect', '--source', source]
    try:
        proc = subprocess.Popen(cmd, cwd=str(ROOT), env=os.environ.copy(),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
    except Exception:
        return 'error'
    try:
        code = proc.wait(timeout=timeout)
        return 'ok' if code == 0 else 'error'
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            proc.kill()
        proc.wait(timeout=10)
        return 'timeout'


def refresh(cfg, store):
    """Ручной сбор всех включённых источников: прогресс и таймаут на каждый.

    Важно: shared_client() возвращает уже открытый браузер, поэтому
    `with shared_client(...)` вызывал второй __enter__ и Playwright падал.
    Теперь каждый источник собирается отдельным процессом — это ещё и
    спасает от зависания браузера на одном источнике.
    """
    started = time.time()
    totals, errors, timeouts = {}, {}, []
    collection = cfg.get('collection') or {}
    default_timeout = collection.get('source_timeout_seconds', 300)
    enabled = [name for name, opts in cfg['sources'].items()
               if opts.get('enabled') and opts.get('refresh', True) is not False]
    try:
        for index, source in enumerate(enabled, 1):
            before = store.db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0]
            timeout = (cfg['sources'][source] or {}).get('timeout_seconds') or default_timeout
            status = _collect_source(cfg, store, source, timeout)
            after = store.db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0]
            totals[source] = after - before
            if status == 'timeout':
                timeouts.append(source)
            elif status == 'error':
                errors[source] = 'процесс завершился с ошибкой'
            mark = ' ⏱ таймаут' if status == 'timeout' else ''
            progress = ' | '.join(f'{s} {n:+d}' for s, n in totals.items())
            queue_text(store, f'refresh-progress:{source}:{int(time.time())}',
                       f'🔄 Сбор {index}/{len(enabled)}: {source} — новых {after - before}{mark}\n{progress}')
    finally:
        store.set_meta('refresh:running', 0)

    duration = round((time.time() - started) / 60, 1)
    lines = [f'✅ Ручной сбор завершён за {duration} мин.',
             f'Новых закупок: {sum(totals.values())}.', '']
    lines += [f'{s}: {n:+d}' for s, n in totals.items()]
    if timeouts:
        lines += ['', 'По таймауту пропущены: ' + ', '.join(timeouts)]
    if errors:
        lines += ['', 'Ошибки: ' + '; '.join(f'{s} — {e}' for s, e in errors.items())]
    lines.append('Открой «10 дней» или «Короткие», чтобы посмотреть результат.')
    queue_text(store, 'refresh-done:' + str(int(time.time())), '\n'.join(lines))


def build_parser():
    """Список источников берётся из конфига, а не из захардкоженного перечня.

    Раньше `--source` ограничивался семью именами, поэтому новая площадка
    падала с «invalid choice» ещё до запуска сбора.
    """
    parser = argparse.ArgumentParser(description='Автономный монитор закупок ООО')
    parser.add_argument('command', choices=['doctor', 'status', 'collect', 'refresh', 'backfill', 'worker', 'bot', 'deliver', 'summary', 'report', 'recheck', 'evaluate', 'price', 'collect-one', 'gaps', 'panel', 'coverage', 'export'])
    parser.add_argument('--source', help='имя источника из конфига (mos, eis, etpgpb, …)')
    parser.add_argument('--days', type=int, default=30)
    parser.add_argument('--loop', action='store_true')
    parser.add_argument('--limit', type=int, help='сколько запросов проверять')
    parser.add_argument('--host', default='127.0.0.1', help='адрес панели')
    parser.add_argument('--port', type=int, default=8765, help='порт панели')
    parser.add_argument('--no-browser', action='store_true', help='не открывать браузер')
    parser.add_argument('--dry', action='store_true', help='не отправлять в Telegram')
    parser.add_argument('--timeout', type=int, help='таймаут сбора, секунд')
    parser.add_argument('--file', type=Path)
    parser.add_argument('--query', help='поиск конкретных товаров и цен')
    return parser


def main():
    args = build_parser().parse_args()
    cfg = load()
    if args.source and args.source not in cfg['sources']:
        raise SystemExit('Неизвестный источник: ' + args.source +
                         '. Доступны: ' + ', '.join(sorted(cfg['sources'])))
    if args.command == 'doctor':
        print(encode(doctor(cfg)))
        return
    if args.command == 'price':
        from .market import price_lookup
        if not args.query:
            raise SystemExit('Укажите --query')
        print(price_lookup(args.query, cfg))
        return
    if args.command == 'evaluate':
        from .report import evaluate
        print(encode(evaluate(args.file)))
        return
    store = open_store(cfg)
    while True:
        try:
            if args.command == 'export':
                # Выгрузка для CRM: печатает JSON в stdout и НИЧЕГО не отправляет
                # сам — отправляет `scripts/zakupki-push.py`. Так падение CRM не
                # ломает сбор, а тело запроса видно глазами до отправки.
                from .crm_export import carregar_do_banco, exportar
                itens = carregar_do_banco(store, horas=int(args.days or 1) * 24)
                print(json.dumps(exportar(itens), ensure_ascii=False, indent=2))
                return
            if args.command == 'gaps':
                from .gaps import run as gaps_run
                text = gaps_run(cfg, store, send=not args.dry)
                print(text)
                return
            if args.command == 'coverage':
                from .coverage import format_report, report
                rows = report(cfg, store, days=int(args.days or 7), limit=int(args.limit or 12))
                print(format_report(rows, days=int(args.days or 7)))
                return
            if args.command == 'panel':
                from .panel import serve as panel_serve
                panel_serve(host=args.host, port=args.port, open_browser=not args.no_browser)
                return
            if args.command == 'collect-one':
                source = args.source
                if not source:
                    print('нужен --source')
                    return
                timeout = (args.timeout
                           or (cfg['sources'].get(source) or {}).get('timeout_seconds')
                           or (cfg.get('collection') or {}).get('source_timeout_seconds', 300))
                store.set_meta('refresh:running', time.time())
                before = store.db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0]
                status = _collect_source(cfg, store, source, timeout)
                after = store.db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0]
                store.set_meta('refresh:running', 0)
                label = {'ok': 'завершён', 'timeout': f'остановлен по таймауту {timeout} с',
                         'error': 'завершился с ошибкой'}[status]
                queue_text(store, 'collect-one-done:' + source + ':' + str(int(time.time())),
                           f'🏢 Сбор {source} {label}.\nНовых закупок: {after - before}.')
                print(encode({'source': source, 'status': status, 'new': after - before}))
                return
            if args.command == 'refresh':
                refresh(cfg, store)
                print(encode(status(cfg, store)))
                return
            if args.command in ('collect', 'backfill'):
                for source, options in cfg['sources'].items():
                    if args.source and source != args.source:
                        continue
                    if not options['enabled'] and not args.source:
                        continue
                    if not args.loop or time.time() >= store.meta('next:' + source, 0):
                        ok = collect(cfg, store, source, args.days if args.command == 'backfill' else 0)
                        store.set_meta('next:' + source, time.time() + (options.get('interval_seconds', 3600) if ok else 60))
                if not args.loop:
                    print(encode(status(cfg, store)))
            elif args.command == 'worker':
                worker_one(cfg, store)
            elif args.command == 'deliver':
                deliver_one(cfg, store)
            elif args.command == 'bot':
                bot_once(cfg, store)
            elif args.command == 'summary':
                summary(cfg, store, force=not args.loop)
                try:
                    from .gaps import daily as gaps_daily
                    gaps_daily(cfg, store)
                except Exception as exc:
                    print('gaps daily:', type(exc).__name__, str(exc)[:120])
            elif args.command == 'status':
                print(encode(status(cfg, store)))
            elif args.command == 'report':
                from .report import build_report
                print(build_report(cfg, store, args.days))
            elif args.command == 'recheck':
                with store.transaction():
                    for row in store.db.execute('SELECT id,version FROM purchases WHERE updated>=?', (time.time() - args.days*86400,)):
                        store.enqueue(row['id'], row['version'], 'analyze', cfg['profile_version'] + ':' + datetime.now(ZoneInfo('Europe/Moscow')).strftime('%Y-%m-%d'))
        except KeyboardInterrupt:
            return
        except Exception as e:
            # RuntimeError-сообщения проекта не содержат токенов и URL с секретами;
            # без текста «Telegram недоступен» и «отклонил запрос» не различить.
            detail = type(e).__name__
            if isinstance(e, RuntimeError):
                detail += ': ' + str(e)[:160]
            stamp = datetime.now(ZoneInfo('Europe/Moscow')).strftime('%Y-%m-%d %H:%M:%S')
            print(stamp + ' Ошибка: ' + detail, flush=True)
            if not args.loop:
                raise SystemExit(1) from None
        if not args.loop:
            return
        time.sleep(1 if args.command in ('worker', 'deliver') else 15)
