from __future__ import annotations
import html
import http.client
import json
import socket
import ssl
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo
from .store import digest

# Bot API отдаётся теми же дата-центрами Telegram. Если маршрут к
# api.telegram.org заблокирован (типичный случай при split tunneling, где
# telegram.org идёт через VPN, а api — напрямую), пробуем IP из VPN-подсети.
# Сертификат проверяется по имени api.telegram.org через SNI.
import contextvars
_reply_chat = contextvars.ContextVar('reply_chat', default=None)


def set_reply_chat(chat_id):
    _reply_chat.set(str(chat_id) if chat_id else None)

TELEGRAM_IPS = ('149.154.167.99', '149.154.167.220')


def _via_ip(ip, token, method, body, timeout=45):
    """POST к Bot API по конкретному IP с корректным SNI.

    Токен не попадает в сообщения об ошибках: наружу отдаётся только тип сбоя.
    """
    context = ssl.create_default_context()
    sock = socket.create_connection((ip, 443), timeout=timeout)
    conn = None
    try:
        sock = context.wrap_socket(sock, server_hostname='api.telegram.org')
        conn = http.client.HTTPSConnection('api.telegram.org', timeout=timeout, context=context)
        conn.sock = sock
        conn.request('POST', f'/bot{token}/{method}', body=body,
                     headers={'Content-Type': 'application/json', 'Host': 'api.telegram.org'})
        response = conn.getresponse()
        return json.loads(response.read())
    finally:
        if conn is not None:
            conn.close()
        else:
            sock.close()


_direct_ok = None


def api(cfg, method, payload):
    global _direct_ok
    token = cfg['telegram']['bot_token']
    if not token:
        raise RuntimeError('TELEGRAM_BOT_TOKEN не задан')
    body = json.dumps(payload).encode()
    configured = (cfg['telegram'].get('api_ip') or '').strip()
    data = None
    # Явно заданный IP дата-центра используем сразу: это дешевле, чем ждать
    # таймаут заблокированного прямого маршрута на каждом сообщении.
    if not configured and _direct_ok is not False:
        request = urllib.request.Request(f'https://api.telegram.org/bot{token}/{method}',
            data=body, headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                data = json.load(response)
            _direct_ok = True
        except Exception:
            # Первый сбой запоминаем: дальше в этом процессе идём через IP.
            _direct_ok = False
            data = None
    if data is None:
        for ip in ([configured] if configured else list(TELEGRAM_IPS)):
            try:
                data = _via_ip(ip, token, method, body)
                break
            except Exception:
                continue
        if data is None:
            # urllib-исключения могут содержать URL с токеном — не пробрасываем их.
            raise RuntimeError('Telegram недоступен') from None
    if not data.get('ok'):
        raise RuntimeError('Telegram отклонил запрос: ' + str(data.get('description', ''))[:200])
    return data['result']


def authorized(cfg, update):
    actor = update.get('from', {})
    msg = update.get('message', update)
    tg = cfg['telegram']
    users = [x.strip() for x in str(tg.get('user_id', '')).split(',') if x.strip()]
    chats = [x.strip() for x in str(tg.get('chat_id', '')).split(',') if x.strip()]
    return bool(users and chats and
                str(actor.get('id')) in users and
                str(msg.get('chat', {}).get('id')) in chats)


def keyboard(store, pid):
    short = digest(pid)[:20]
    store.set_meta('button:' + short, pid)
    return {'inline_keyboard': [
        [{'text': 'Подробный анализ', 'callback_data': 'details:' + short},
         {'text': 'Документы', 'callback_data': 'docs:' + short}],
        [{'text': 'Подходит', 'callback_data': 'yes:' + short},
         {'text': 'Не подходит', 'callback_data': 'no:' + short}],
        [{'text': '💰 Экономика', 'callback_data': 'econ:' + short}],
        [{'text': '🧩 Меню', 'callback_data': 'menu'}]]}


def _money(value):
    if value is None or value == '':
        return 'неизвестно'
    try:
        return f'{float(value):,.0f}'.replace(',', ' ') + ' ₽'
    except (TypeError, ValueError):
        return str(value)


def _clean_deadline(value):
    text = str(value or '').strip()
    if not text or text.lower() in ('none', 'null', 'неизвестно'):
        return 'не указан'
    # ISO -> dd.mm.yyyy hh:mm
    try:
        if 'T' in text:
            dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
            return dt.strftime('%d.%m.%Y %H:%M')
    except ValueError:
        pass
    # Убираем секунды и пояс, оставляем дату и время.
    text = text.replace('(МСК)', '').strip()
    if len(text) >= 19 and text[2] == '.' and text[5] == '.':
        return text[:16]
    return text


def _fact(result, field):
    values = [f.get('value', '').strip() for f in result.get('facts', [])
              if f.get('field') == field and f.get('value')]
    return '; '.join(dict.fromkeys(values)) or 'неизвестно'


def _verdict(relevance):
    return {'relevant': '✅ ПОДХОДИТ', 'review': '⚠️ НУЖНО УТОЧНИТЬ',
            'irrelevant': '❌ НЕ ПОДХОДИТ'}.get(relevance, '⏸ АНАЛИЗ ОТЛОЖЕН')


def format_brief(item, result):
    contract = result.get('contract') or {}
    amount = contract.get('amount_rub')
    per_day = contract.get('per_day_rub')
    source = contract.get('amount_source') or 'источник не указан'
    if amount is not None:
        money_line = f'Стоимость контракта: {_money(amount)} ({source})'
    elif item.get('price') is not None:
        money_line = f'НМЦ: {_money(item.get("price"))}'
    else:
        money_line = 'Стоимость контракта: неизвестна'
    effort = result.get('effort_days')
    score = result.get('score')
    deadline = _clean_deadline(item.get('deadline') or _fact(result, 'deadline'))
    execution = {'self': 'основной профиль; проверить объём и требования',
                 'skill': 'нужен дополнительный навык', 'contractor': 'нужен подрядчик',
                 'unknown': 'нужно уточнить'}.get(result.get('execution'), 'нужно уточнить')
    lines = [
        _verdict(result.get('relevance')) + (' · ⭐ ' + str(score) + '/5' if score else ''),
        item.get('name', 'Закупка'),
        'Срок подачи заявки: ' + deadline,
        money_line,
    ]
    if per_day is not None:
        lines.append('Арифметика: ' + _money(per_day) + ' за день работы')
    if effort:
        lines.append('Трудозатраты: ' + f'{effort:g} дн.')
    lines += [
        'Что делать: ' + _fact(result, 'work'),
        'Место: ' + _fact(result, 'location'),
        'Исполнение: ' + execution,
        'Почему: ' + (str(result.get('summary') or 'без пояснения')[:300]).replace('\n', ' '),
        'Риски: ' + _fact(result, 'risks'),
        'Неизвестно: ' + ('; '.join(result.get('unknowns', [])[:4]) or 'нет'),
        'Ссылка: ' + (item.get('url') or 'не указана'),
    ]
    return '\n'.join(line[:700] for line in lines)


def deadline_datetime(item):
    text = str(item.get('deadline') or '').strip()
    if not text:
        return None
    for fmt in ('%d.%m.%Y %H:%M:%S', '%d.%m.%Y %H:%M', '%d.%m.%Y'):
        try:
            dt = datetime.strptime(text[:19], fmt).replace(tzinfo=ZoneInfo('Europe/Moscow'))
            if fmt == '%d.%m.%Y':
                dt = dt.replace(hour=23, minute=59)
            return dt
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo('Europe/Moscow'))
        return dt
    except ValueError:
        return None


def expired(item):
    dt = deadline_datetime(item)
    return bool(dt and dt < datetime.now(ZoneInfo('Europe/Moscow')))


def format_short(item, result, bucket=''):
    score = result.get('score')
    contract = result.get('contract') or {}
    amount = contract.get('amount_rub') or item.get('price')
    return (_verdict(result.get('relevance') or bucket) + (f' · ⭐{score}/5' if score else '') +
            ' ' + (item.get('name') or 'Закупка')[:180] + '\n' +
            'Срок: ' + _clean_deadline(item.get('deadline')) + ' · ' + _money(amount) + '\n' +
            (item.get('url') or ''))


def reply_menu_keyboard():
    """Постоянная нижняя кнопка, чтобы меню было доступно из любого чата."""
    return {'keyboard': [[{'text': '🧩 Меню'}]], 'resize_keyboard': True, 'is_persistent': True}


def period_keyboard():
    return {'inline_keyboard': [[
        {'text': '🛡 Разминирование', 'callback_data': 'niche:demining'},
        {'text': '🏗 Стройка', 'callback_data': 'niche:construction'},
    ], [
        {'text': '🔋 Блоки питания', 'callback_data': 'niche:power'},
        {'text': '🖥 Серверы', 'callback_data': 'niche:servers'},
    ], [
        {'text': '💼 IT', 'callback_data': 'niche:it'},
        {'text': '🤖 ИИ', 'callback_data': 'niche:ai'},
        {'text': '📹 Видеонаблюдение', 'callback_data': 'niche:cctv'},
        {'text': '🚪 СКУД', 'callback_data': 'niche:skud'},
        {'text': '💻 Разработка ПО', 'callback_data': 'niche:dev'},
        {'text': '🌐 Площадки', 'callback_data': 'sources'},
        {'text': '🏢 B2B-Center', 'callback_data': 'b2b'},
        {'text': '🕳 Пустые лоты', 'callback_data': 'empty'},
    ], [
        {'text': '🔄 Собрать сейчас', 'callback_data': 'refresh'},
        {'text': '🔗 Анализ по ссылке', 'callback_data': 'link'},
    ], [
        {'text': '⭐ Мои закупки', 'callback_data': 'research:menu'},
    ]]}



def niche_keyboard(slug):
    """Подменю направления: сроки, подходящие и короткие работы."""
    def b(label, value):
        return {'text': label, 'callback_data': f'niche:{slug}:{value}'}
    return {'inline_keyboard': [
        [b('1 час', 1), b('2 часа', 2), b('3 часа', 3)],
        [b('4 часа', 4), b('12 часов', 12), b('24 часа', 24)],
        [b('1 день', 24), b('2 дня', 48), b('3 дня', 72)],
        [b('4 дня', 96), b('5 дней', 120), b('7 дней', 168)],
        [b('10 дней', 240), b('✅ Подходящие 24ч', 'shortlist')],
        [b('⚡ Короткие ≤10д', 'effort')],
        [{'text': '⬅️ Меню', 'callback_data': 'menu'}],
    ]}



def research_keyboard(items):
    rows = []
    for it in items:
        label = f"{it['number']}. {it['name'][:32]}"
        rows.append([{'text': label, 'callback_data': 'research:' + str(it['number'])}])
    rows.append([{'text': '⬅️ Меню', 'callback_data': 'menu'}])
    return {'inline_keyboard': rows}


def format_details(item, result):
    lines = [item.get('name', 'Закупка'), item.get('url', '')]
    for f in result.get('facts', []):
        lines.append(f"{f['field']}: {f['value']}\nИсточник: {f['source']}\nЦитата: {f['quote']}")
    lines.append('Неизвестно:\n' + '\n'.join(result.get('unknowns', [])))
    return '\n\n'.join(lines)


def queue_text(store, key, text, markup=None, chat_id=None):
    # Escape after slicing; plain text is also safe from model-supplied HTML.
    chat_id = chat_id or _reply_chat.get()
    chunks = [text[i:i+3000] for i in range(0, len(text), 3000)] or ['Нет данных']
    for n, chunk in enumerate(chunks):
        payload = {'text': chunk}
        if chat_id:
            payload['chat_id'] = str(chat_id)
        if n == len(chunks)-1 and markup:
            payload['reply_markup'] = markup
        store.send(key + ':' + str(n), payload)


def deliver_one(cfg, store):
    chats = [x.strip() for x in str(cfg['telegram'].get('chat_id', '')).split(',') if x.strip()]
    if not chats or not cfg['telegram']['bot_token']:
        return False
    row = store.claim('outbox', lease_seconds=120)
    if not row:
        return False
    try:
        payload = json.loads(row['payload'])
        payload['disable_web_page_preview'] = True
        payload.pop('chat_id', None)
        result = None
        failed = []
        for chat in chats:
            payload['chat_id'] = chat
            try:
                result = api(cfg, 'sendMessage', payload)
            except Exception as e:
                # Один недоступный получатель не должен блокировать остальных
                # и держать задание в вечном повторе.
                failed.append(f'{chat}: {e}')
        if result is None:
            raise RuntimeError('; '.join(failed))
        if failed:
            print('[tg] не доставлено ' + '; '.join(failed), flush=True)
        store.db.execute('UPDATE outbox SET message_id=? WHERE id=? AND token=?',
                         (result['message_id'], row['id'], row['token']))
        store.finish('outbox', row)
    except Exception:
        store.retry('outbox', row)
    return True


def urgent(item, hours):
    if item.get('historical'):
        return False
    text = item.get('deadline') or ''
    for fmt in ('%d.%m.%Y %H:%M:%S', '%d.%m.%Y %H:%M', '%d.%m.%Y'):
        try:
            deadline = datetime.strptime(text, fmt).replace(tzinfo=ZoneInfo('Europe/Moscow'))
            if fmt == '%d.%m.%Y':
                deadline = deadline.replace(hour=23, minute=59)
            return 0 < (deadline - datetime.now(ZoneInfo('Europe/Moscow'))).total_seconds() <= hours*3600
        except ValueError:
            pass
    return False
