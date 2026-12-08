"""Адаптеры коммерческих ЭТП.

Каждая площадка отдаёт выдачу своим способом, поэтому разбор отдельный, а общий
контракт один: функция получает открытую страницу Playwright и конфиг, отдаёт
записи в том же виде, что mos/EIS (source, source_id, name, price, customer,
deadline, url, reg_number).
"""
from __future__ import annotations
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

MSK = ZoneInfo('Europe/Moscow')

GPB = 'https://etpgpb.ru/procedures/'
TEKTORG = 'https://www.tektorg.ru/'

MONTHS = {'января': 1, 'февраля': 2, 'марта': 3, 'апреля': 4, 'мая': 5, 'июня': 6,
          'июля': 7, 'августа': 8, 'сентября': 9, 'октября': 10, 'ноября': 11, 'декабря': 12}


def parse_price(text):
    """'1 188 376,38 ₽' -> 1188376.38"""
    match = re.search(r'([\d\s\u00a0]+(?:[.,]\d+)?)', text or '')
    if not match:
        return None
    raw = re.sub(r'[\s\u00a0]', '', match.group(1)).replace(',', '.')
    try:
        return float(raw)
    except ValueError:
        return None


def parse_deadline(text):
    """'12 ноября 2026, 10:00' -> '12.11.2026 10:00' (формат urgent())."""
    match = re.search(r'(\d{1,2})\s+([а-яё]+)\s+(\d{4})(?:,\s*(\d{2}:\d{2}))?', (text or '').lower())
    if not match or match.group(2) not in MONTHS:
        return None
    day, month, year, time_part = match.groups()
    return f'{int(day):02d}.{MONTHS[month]:02d}.{year} {time_part or "23:59"}'


def utc_to_moscow(value):
    """'12.11.2026 07:00' (UTC с меткой Z) -> '12.11.2026 10:00' МСК."""
    if not value:
        return value
    try:
        naive = datetime.strptime(value, '%d.%m.%Y %H:%M')
    except ValueError:
        return value
    return naive.replace(tzinfo=timezone.utc).astimezone(MSK).strftime('%d.%m.%Y %H:%M')


def _field(lines, label, offset=1):
    for index, line in enumerate(lines):
        if line.strip().lower() == label.lower():
            if index + offset < len(lines):
                return lines[index + offset].strip()
    return ''


def parse_gpb_card(text, href, anchors):
    """Разбирает текст карточки ЭТП ГПБ."""
    lines = [line.strip() for line in (text or '').splitlines() if line.strip()]
    number = ''
    title = ''
    for name, link in anchors:
        name = (name or '').strip()
        if name.startswith('№'):
            number = re.sub(r'\D', '', name) or number
        elif len(name) > 15 and not title:
            title = name
    if not title:
        title = next((line for line in lines if len(line) > 20 and line.lower() not in
                      ('начальная цена', 'дата публикации')), lines[0] if lines else '')
    section = _field(lines, 'Секция')
    region = _field(lines, 'Регионы')
    customer = _field(lines, 'Заказчики') or _field(lines, 'Организатор')
    price = parse_price(_field(lines, 'Начальная цена'))
    deadline = parse_deadline(_field(lines, 'Подача заявок до'))
    # ГПБ печатает время в UTC и добавляет отдельную строку "Z" (Zulu).
    if deadline and re.search(r'(?m)^\s*Z\s*$', text or ''):
        deadline = utc_to_moscow(deadline)
    source_id = number or (href.rstrip('/').rsplit('/', 1)[-1] if href else '')
    if not source_id:
        return None
    item = {'source': 'etpgpb', 'source_id': source_id, 'name': title,
            'price': price, 'customer': customer, 'deadline': deadline,
            'section': section, 'region': region, 'url': href,
            'raw_text': ' | '.join(lines[:12])}
    # Номер 44/223-ФЗ позволяет склеить запись с ЕИС; короткие номера коммерческих
    # процедур остаются локальными, чтобы не объединить разные закупки.
    if number.isdigit() and len(number) >= 15:
        item['reg_number'] = number
    return item


def collect_gpb(page, cfg):
    """Поиск по ЭТП ГПБ: разделы 44-ФЗ, 223-ФЗ и коммерческие закупки."""
    section = cfg['sources'].get('etpgpb') or {}
    queries = section.get('queries') or cfg['queries']
    sections = section.get('sections') or ['fz44', 'fz223']
    max_pages = int(section.get('max_pages', 2))
    per_page = int(section.get('page_size', 20))
    delay = int(section.get('delay_ms', 800))
    seen = set()
    for query in queries:
        for page_number in range(1, max_pages + 1):
            params = [('page', page_number), ('per', per_page),
                      ('procedure[search_string]', query), ('sort', 'by_relevance')]
            for index, name in enumerate(sections):
                params.append((f'procedure[section][{index}]', name))
            url = GPB + '?' + urllib.parse.urlencode(params)
            page.goto(url, wait_until='domcontentloaded', timeout=45000)
            try:
                page.wait_for_selector('article.proceduresCard', timeout=15000)
            except Exception:
                break
            cards = page.locator('article.proceduresCard').evaluate_all('''els => els.map(el => {
                const anchors = [...el.querySelectorAll("a[href]")].map(a => [a.textContent, a.href]);
                return {text: el.innerText, anchors};
            })''')
            signature = tuple(sorted({str((card.get('anchors') or [['', '']])[0][1]) or (card['text'] or '')[:120]
                                      for card in cards}))
            if not cards or signature in seen:
                break
            seen.add(signature)
            for card in cards:
                item = parse_gpb_card(card['text'], (card['anchors'][0][1] if card['anchors'] else ''),
                                      card['anchors'])
                if item:
                    yield item
            if len(cards) < per_page:
                break
            page.wait_for_timeout(delay)

TEKTORG_CARDS = """() => {
    const links = [...document.querySelectorAll("a[href*='/procedures/']")]
        .filter(a => /\\/procedures\\/\\d+$/.test(a.href));
    const seen = new Set(), out = [];
    for (const a of links) {
        let best = a;
        for (let i = 0; i < 8; i++) {
            const p = best.parentElement;
            if (!p) break;
            if (p.querySelectorAll("a[href*='/procedures/']").length !== 1) break;
            if ((p.innerText || '').length > 1500) break;
            best = p;
        }
        if (seen.has(best) || !/^\\s*№/.test(best.innerText || '')) continue;
        seen.add(best);
        out.push({text: best.innerText, href: a.href});
    }
    return out;
}"""


def _date_after(lines, label):
    """Дата и время из строк после подписи: ['28.10.2026', '08:00', 'GMT+3']."""
    for index, line in enumerate(lines):
        if line.lower().startswith(label):
            date = time = None
            for follow in lines[index + 1:index + 4]:
                if not date and re.fullmatch(r'\d{2}\.\d{2}\.\d{4}', follow):
                    date = follow
                elif date and not time and re.fullmatch(r'\d{1,2}:\d{2}', follow):
                    time = follow
            if date:
                return f'{date} {time or "23:59"}'
    return None


def parse_tektorg_card(text, href):
    """Разбирает карточку ТЭК-Торга: номер, статус, секция, цена, срок."""
    lines = [line.strip() for line in (text or '').splitlines() if line.strip()]
    if not lines or not lines[0].startswith('№'):
        return None
    number = re.sub(r'\D', '', lines[0])
    status = lines[1] if len(lines) > 1 else ''
    section = lines[2] if len(lines) > 2 else ''
    title = ''
    for line in lines[3:]:
        if line.lower() in ('организатор', 'заказчик', 'начальная цена', 'дата публикации'):
            break
        title = line
        break
    item = {'source': 'tektorg', 'source_id': number or href.rstrip('/').rsplit('/', 1)[-1],
            'name': title, 'price': parse_price(_field(lines, 'Начальная цена')),
            'customer': _field(lines, 'Организатор') or _field(lines, 'Заказчик'),
            'deadline': _date_after(lines, 'дата окончания приема заявок'),
            'status': status, 'section': section, 'url': href,
            'raw_text': ' | '.join(lines[:14])}
    if number.isdigit() and len(number) >= 15:
        item['reg_number'] = number
    return item


def collect_tektorg(page, cfg):
    """Поиск по ТЭК-Торгу: разделы 44-ФЗ, 223-ФЗ и корпоративные секции."""
    section = cfg['sources'].get('tektorg') or {}
    queries = section.get('queries') or cfg['queries']
    sections = section.get('sections') or ['44-fz', '223-fz']
    max_pages = int(section.get('max_pages', 2))
    delay = int(section.get('delay_ms', 700))
    for name in sections:
        for query in queries:
            seen = set()
            for page_number in range(1, max_pages + 1):
                params = {'name': query}
                if page_number > 1:
                    params['page'] = page_number
                url = f'{TEKTORG}{name}/procedures?' + urllib.parse.urlencode(params)
                page.goto(url, wait_until='domcontentloaded', timeout=45000)
                # state='attached': ссылки в карточках бывают нулевого размера,
                # и проверка видимости здесь даёт ложный таймаут.
                try:
                    page.wait_for_selector("a[href*='/procedures/']", state='attached', timeout=15000)
                except Exception:
                    page.wait_for_timeout(2500)
                cards = page.evaluate(TEKTORG_CARDS)
                if not cards:
                    break
                signature = tuple(sorted({str(card.get('href') or card['text'][:80]) for card in cards}))
                if signature in seen:
                    break
                seen.add(signature)
                for card in cards:
                    item = parse_tektorg_card(card['text'], card['href'])
                    if item:
                        yield item
                if len(cards) < 15:
                    break
                page.wait_for_timeout(delay)

OTC_CARDS = """() => {
    const nodes = [...document.querySelectorAll("[class*='TenderItem-module_mainInfo']")];
    const out = [], seen = new Set();
    for (const node of nodes) {
        let card = node;
        for (let i = 0; i < 4; i++) {
            if (!card.parentElement) break;
            card = card.parentElement;
            if ((card.innerText || '').length > 150) break;
        }
        const link = card.querySelector("a[href*='/tender/']");
        const text = card.innerText || '';
        if (!link || seen.has(text)) continue;
        seen.add(text);
        out.push({text, href: link.getAttribute('href')});
    }
    return out;
}"""


def parse_otc_card(text, href, now=None):
    """Разбирает карточку ОТС: ID, закон, дата, название, цена, заказчик, обратный отсчёт."""
    text = text or ''
    identifier = re.search(r'Тендер\s*ID\s*(\d+)', text)
    if not identifier:
        return None
    law = re.search(r'Тендер\s*ID\s*\d+\s*([^\n]*)', text)
    published = re.search(r'(\d{2}\.\d{2}\.\d{4})', text)
    price = re.search(r'([\d\s\u00a0]+,\d{2})\s*₽', text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    title = ''
    for index, line in enumerate(lines):
        if published and published.group(1) in line and index + 1 < len(lines):
            title = lines[index + 1]
            break
    customer = ''
    for line in lines:
        if any(word in line.lower() for word in ('обл', 'г. ', 'г Москва', 'край', 'респ')) and '₽' not in line:
            customer = line
            break
    countdown = re.search(r'(\d+)\s*дн\w*\s*(\d+):(\d+):(\d+)', text)
    deadline = None
    if countdown:
        days, hours, minutes, seconds = (int(x) for x in countdown.groups())
        moment = (now or datetime.now(MSK)) + timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
        deadline = moment.strftime('%d.%m.%Y %H:%M')
    item = {'source': 'otc', 'source_id': identifier.group(1), 'name': title,
            'price': parse_price(price.group(1)) if price else None,
            'customer': customer, 'deadline': deadline,
            'published': published.group(1) if published else None,
            'deadline_estimated': bool(deadline),
            'law': (law.group(1) or '').strip()[:40] if law else '',
            'url': href if str(href).startswith('http') else 'https://etp.otc.ru' + str(href),
            'raw_text': ' | '.join(lines[:12])}
    return item


def collect_otc(page, cfg):
    """Коммерческие и малые закупки ОТС: публичный список с постраничной навигацией."""
    section = cfg['sources'].get('otc') or {}
    max_pages = int(section.get('max_pages', 3))
    delay = int(section.get('delay_ms', 700))
    seen = set()
    for page_number in range(1, max_pages + 1):
        url = f'https://etp.otc.ru/tenders/?page={page_number}'
        page.goto(url, wait_until='domcontentloaded', timeout=60000)
        try:
            page.wait_for_selector("[class*='TenderItem-module_mainInfo']", state='attached', timeout=20000)
        except Exception:
            break
        cards = page.evaluate(OTC_CARDS)
        if not cards:
            break
        signature = tuple(sorted({str(card.get('href') or card['text'][:80]) for card in cards}))
        if signature in seen:
            break
        seen.add(signature)
        for card in cards:
            item = parse_otc_card(card['text'], card['href'])
            if item:
                yield item
        if len(cards) < 20:
            break
        page.wait_for_timeout(delay)

B2B_CARDS = """() => [...document.querySelectorAll('.cards')].map(el => ({
    text: el.innerText,
    links: [...el.querySelectorAll('a[href]')].map(a => [a.textContent.trim(), a.href])
}))"""


def _normalize_deadline(date_part, time_part='23:59'):
    try:
        moment = datetime.strptime(f'{date_part} {time_part}', '%d.%m.%Y %H:%M')
        return moment.strftime('%d.%m.%Y %H:%M')
    except ValueError:
        return f'{date_part} {time_part}'


def parse_b2b_card(text, links):
    """Разбирает карточку B2B-Center (агрегатор ЕИС, РТС-Тендер, Росатом и др.)."""
    text = text or ''
    price = re.search(r'Начальная цена\s*\n?\s*([\d\s\u00a0]+,\d{2})\s*₽', text)
    if not price:
        price = re.search(r'([\d\s\u00a0]+,\d{2})\s*₽', text)
    deadline_match = re.search(r'Подать заявку до:\s*(\d{1,2}\.\d{2}\.\d{4})\s*(\d{1,2}:\d{2})?', text)
    published = re.search(r'Опубликовано:\s*(\d{2}\.\d{2}\.\d{4})', text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    number = ''
    title = ''
    in_eis = False
    for index, line in enumerate(lines):
        found = re.match(r'Закупка\s*№\s*(\w+)(\s*в\s*ЕИС)?', line)
        if found:
            number = found.group(1)
            in_eis = bool(found.group(2))
            title = lines[index + 1] if index + 1 < len(lines) else ''
            break
    if not number and not title:
        return None
    customer = ''
    for index, line in enumerate(lines):
        if line.lower() == 'организатор' and index + 1 < len(lines):
            customer = lines[index + 1]
            break
    law = next((line for line in lines if re.fullmatch(r'44-ФЗ|223-ФЗ|Коммерческие|Закупки Малого Объема', line)), '')
    platform = next((line for line in lines if line.upper() in ('РТС-ТЕНДЕР', 'РОСАТОМ', 'B2B-CENTER', 'ЭТП ГПБ')), '')
    url = ''
    for label, href in links or []:
        if label.strip().lower() in ('подробнее',):
            url = href
            break
    if not url:
        for label, href in links or []:
            if 'zakupki.gov.ru' in href or 'b2b-center.ru' in href:
                url = href
                break
    item = {'source': 'b2b', 'source_id': number or (url.rstrip('/').rsplit('/', 1)[-1] if url else ''),
            'name': title, 'price': parse_price(price.group(1)) if price else None,
            'customer': customer, 'url': url,
            'deadline': (_normalize_deadline(deadline_match.group(1), deadline_match.group(2) or '23:59')
                         if deadline_match else None),
            'published': published.group(1) if published else None,
            'law': law, 'platform': platform, 'raw_text': ' | '.join(lines[:10])}
    # Номер ЕИС приходит только с явной пометкой «в ЕИС» — склеиваем без догадок.
    if in_eis and number.isdigit():
        item['reg_number'] = number
    return item


def collect_b2b(page, cfg):
    """B2B-Center: поиск по словам, страницы через ?page=N."""
    section = cfg['sources'].get('b2b') or {}
    queries = section.get('queries') or cfg['queries']
    max_pages = int(section.get('max_pages', 2))
    delay = int(section.get('delay_ms', 700))
    for query in queries:
        seen = set()
        for page_number in range(1, max_pages + 1):
            params = {'text': query}
            if page_number > 1:
                params['page'] = page_number
            url = 'https://www.b2b-center.ru/search/?' + urllib.parse.urlencode(params)
            page.goto(url, wait_until='domcontentloaded', timeout=45000)
            try:
                page.wait_for_selector('.cards', state='attached', timeout=15000)
            except Exception:
                break
            cards = page.evaluate(B2B_CARDS)
            if not cards:
                break
            # Подпись страницы — ссылки, а не текст: у карточек одного времени
            # публикации первые 60 символов совпадают и ложно срабатывал guard.
            # B2B отдаёт ссылки в поле links, а не href.
            signature = tuple(sorted({str(card.get('links') or card.get('href') or card['text'][:80])
                                      for card in cards}))
            if signature in seen:
                break
            seen.add(signature)
            for card in cards:
                item = parse_b2b_card(card['text'], card['links'])
                if item:
                    yield item
            if len(cards) < 10:
                break
            page.wait_for_timeout(delay)
    if own_context is not None:
        own_context.close()


FABRIKANT_CARDS = """() => [...document.querySelectorAll('div.border-border.block.rounded-lg.border')].map(el => ({
    text: el.innerText,
    links: [...el.querySelectorAll('a[href*="/procedure/"]')].map(a => [a.innerText.trim(), a.getAttribute('href')])
})).filter(card => card.links.length > 0)"""


def parse_fabrikant_card(text, links):
    """Разбирает карточку Фабриканта (44-ФЗ, 223-ФЗ, коммерческие секции)."""
    text = text or ''
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None

    title = ''
    url = ''
    for label, href in links or []:
        if label and len(label) > 15 and href and '/procedure/' in href:
            title = label
            url = href
            break
    if not title and len(lines) >= 4:
        title = lines[3]
        for label, href in links or []:
            if href and '/procedure/' in href:
                url = href
                break
    if not title or not url:
        return None

    # Номер процедуры в первой строке вида «Электронный аукцион№ 1217505-...»
    # Номер процедуры: в innerText статус иногда приклеен к номеру без пробела,
    # поэтому берём только цифры и дефисы после «№».
    number_match = re.search(r'№\s*([0-9\-]+)', text)
    number = number_match.group(1) if number_match else ''

    law_match = re.search(r'(Закупки по 44-ФЗ|Закупки по 223-ФЗ|Коммерческие|Закупки Малого Объема)', text)
    law = law_match.group(1) if law_match else ''

    status_match = re.search(r'(Прием заявок окончен|Идёт приём заявок|Идет прием заявок|Прием заявок|Приём заявок|'
                             r'Проведена|Не состоялась|Отменена)', text)
    status = status_match.group(1) if status_match else ''

    # В сквозном прогоне innerText приходит без переводов строк, поэтому подписи
    # и значения могут быть склеены: допускаем ноль символов пробела между ними.
    cust_match = re.search(r'(?:Организатор|Заказчик)\s*(.+?)(?=(?:Дата публикации|Дата окончания|'
                           r'Организатор|Заказчик|Начальная цена|Цена не указана|Платит победитель|'
                           r'Бесплатное участие)|$)', text, re.S)
    customer = ' '.join(cust_match.group(1).split()) if cust_match else ''

    pub_match = re.search(r'Дата публикации\s*(\d{2}\.\d{2}\.\d{4}\s+\d{2}:\d{2})', text)
    published = pub_match.group(1) if pub_match else ''

    dl_match = re.search(r'Дата окончания при[её]ма заявок\s*(\d{2}\.\d{2}\.\d{4}\s+\d{2}:\d{2})', text)
    deadline = dl_match.group(1) if dl_match else None

    price = None
    price_match = re.search(r'([\d\s\u00a0]+,\d{2})\s*(?:RUB|₽)', text)
    if price_match:
        price = parse_price(price_match.group(1))

    return {'source': 'fabrikant', 'source_id': number or url.rstrip('/').rsplit('/', 1)[-1],
            'name': title, 'price': price, 'customer': customer, 'url': url,
            'deadline': deadline or None, 'published': published or None,
            'law': law, 'status': status,
            'raw_text': ' | '.join(lines[:12])}


def collect_fabrikant(page, cfg):
    """Фабрикант: поиск по словам в разделе закупок, страницы через ?page=N."""
    section = cfg['sources'].get('fabrikant') or {}
    queries = section.get('queries') or cfg['queries']
    max_pages = int(section.get('max_pages', 2))
    delay = int(section.get('delay_ms', 900))
    for query in queries:
        seen = set()
        for page_number in range(1, max_pages + 1):
            params = {'query': query}
            if page_number > 1:
                params['page'] = page_number
            url = 'https://www.fabrikant.ru/procedure/search/purchases?' + urllib.parse.urlencode(params)
            page.goto(url, wait_until='domcontentloaded', timeout=60000)
            try:
                page.wait_for_selector('div.border-border.block.rounded-lg.border', state='attached', timeout=20000)
            except Exception:
                break
            cards = page.evaluate(FABRIKANT_CARDS)
            if not cards:
                break
            signature = tuple(sorted({card['links'][0][1] for card in cards if card['links']}))
            if signature in seen:
                break
            seen.add(signature)
            for card in cards:
                item = parse_fabrikant_card(card['text'], card['links'])
                if item:
                    yield item
            if len(cards) < 5:
                break
            page.wait_for_timeout(delay)

ZAKAZRF_ROWS = """() => [...document.querySelectorAll('table tbody tr')].map(tr => ({
    cells: [...tr.querySelectorAll('td')].map(td => td.innerText.trim()),
    href: (tr.querySelector('a[href*="/NotificationEx/id/"]') || {}).getAttribute
          ? tr.querySelector('a[href*="/NotificationEx/id/"]').getAttribute('href') : ''
})).filter(row => row.cells.length >= 12)"""


def _norm_datetime(value):
    match = re.search(r'(\d{2}\.\d{2}\.\d{4})(?:\s+(\d{2}:\d{2}))?', value or '')
    if not match:
        return None
    return f'{match.group(1)} {match.group(2) or "23:59"}'


def parse_zakazrf_row(cells, href):
    """Разбирает строку сводного реестра ЗаказРФ.

    Колонки: ФЗ, номер, состояние, способ, предмет, НМЦ, организатор,
    заказчик, контактное лицо, дата размещения, дата изменения,
    окончание подачи заявок, ...
    """
    if not cells or len(cells) < 12 or not cells[1].strip():
        return None
    law = cells[0].strip()
    number = cells[1].strip()
    name = cells[4].strip()
    if not name:
        return None
    customer = cells[7].strip() or cells[6].strip()
    url = ('https://zakazrf.ru' + href) if href.startswith('/') else href
    if not url:
        return None
    item = {'source': 'zakazrf', 'source_id': number or url.rstrip('/').rsplit('/', 1)[-1],
            'name': name, 'price': parse_price(cells[5]),
            'customer': customer, 'organizer': cells[6].strip(),
            'deadline': _norm_datetime(cells[11]),
            'published': _norm_datetime(cells[9]),
            'law': law, 'status': cells[2].strip(), 'method': cells[3].strip(),
            'url': url, 'raw_text': ' | '.join(cells[:12])}
    # 44/223-ФЗ на ЗаказРФ используют номера ЕИС — их можно склеивать.
    if law in ('44-ФЗ', '223-ФЗ') and number.isdigit():
        item['reg_number'] = number
    return item


def collect_zakazrf(page, cfg):
    """Сводный реестр извещений ЗаказРФ: фильтр по предмету через URL."""
    section = cfg['sources'].get('zakazrf') or {}
    queries = section.get('queries') or cfg['queries']
    max_pages = int(section.get('max_pages', 1))
    delay = int(section.get('delay_ms', 700))
    for query in queries:
        seen_ids = set()
        for page_number in range(1, max_pages + 1):
            params = {'Filter': '1', 'SelectedTabPage': 'ALL', 'OrderName': query}
            if page_number > 1:
                params['PageNumber'] = page_number
            url = 'https://zakazrf.ru/NotificationEx?' + urllib.parse.urlencode(params)
            page.goto(url, wait_until='domcontentloaded', timeout=45000)
            try:
                # Ждём именно ячейки: <tr> появляются раньше, чем ORM
                # дорисовывает строки, и ранний evaluate возвращает пусто.
                page.wait_for_selector('table tbody tr td', state='attached', timeout=20000)
                page.wait_for_timeout(300)
            except Exception:
                break
            rows = page.evaluate(ZAKAZRF_ROWS)
            if not rows:
                break
            fresh = 0
            for row in rows:
                item = parse_zakazrf_row(row['cells'], row.get('href') or '')
                if item and item['source_id'] not in seen_ids:
                    seen_ids.add(item['source_id'])
                    fresh += 1
                    yield item
            # Пагинация ЗаказРФ управляется JS-состоянием; надёжно берём
            # только первую страницу, остальное добираем запросами.
            if fresh == 0 or len(rows) < 20:
                break
            page.wait_for_timeout(delay)

SBERBANK_API = 'https://www.sberbank-ast.ru/api/Processing/main'
SBERBANK_LIST = 'https://www.sberbank-ast.ru/UnitedPurchaseList.html'
SBERBANK_JS = """async payload => {
    const r = await fetch('/api/Processing/main', {method:'POST',
        headers:{'Content-Type':'application/json'}, body: JSON.stringify(payload)});
    if (!r.ok) throw new Error('HTTP ' + r.status);
    return await r.json();
}"""


def _xml_escape(value):
    return (value or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def parse_sberbank_item(source):
    """Разбирает элемент PurchaseList из API Сбербанк-АСТ."""
    if not isinstance(source, dict):
        return None
    code = str(source.get('purchCode') or '').strip()
    name = (source.get('purchName') or source.get('BidName') or '').strip()
    if not name:
        return None
    price = source.get('purchAmountRUB') or source.get('purchAmount')
    try:
        price = float(price) if price not in (None, '') else None
    except (TypeError, ValueError):
        price = None
    deadline = source.get('RequestAcceptDate')
    if not deadline or '2079' in str(deadline):
        deadline = source.get('EndDate') or None
    url = source.get('objectHrefTerm') or source.get('OOSHref') or ''
    item = {'source': 'sberbank_ast', 'source_id': str(source.get('purchID') or code),
            'name': name, 'price': price,
            'customer': source.get('CustomerFullName') or source.get('OrgFullName') or '',
            'deadline': deadline, 'published': source.get('PublicDate'),
            'region': source.get('RegionName') or '',
            'status': source.get('purchStateName') or '',
            'url': url, 'raw_text': ' | '.join(str(source.get(k) or '') for k in
                                                ('purchCode', 'purchStateName', 'purchName', 'purchAmountRUB'))}
    if code.isdigit():
        item['reg_number'] = code
        item['law'] = '44-ФЗ' if len(code) == 19 else '223-ФЗ'
    return item


def collect_sberbank(page, cfg):
    """Сбербанк-АСТ: публичный список через внутренний JSON API."""
    section = cfg['sources'].get('sberbank_ast') or {}
    queries = section.get('queries') or cfg['queries']
    max_pages = int(section.get('max_pages', 2))
    page_size = int(section.get('page_size', 20))
    page.goto(SBERBANK_LIST, wait_until='domcontentloaded', timeout=60000)
    page.wait_for_timeout(2500)
    seen = set()
    for query in queries:
        for page_number in range(max_pages):
            body = (f'<query><pagenum>{page_number}</pagenum><pagesize>{page_size}</pagesize>'
                    f'<mainInput>{_xml_escape(query)}</mainInput><fields><field>hasSt14</field></fields>'
                    '<targetPageCode>OTUnitedPurchaseList</targetPageCode></query>')
            payload = {'windowCode': '/EsOpenUnitedPurchaseList', 'actionType': 'MONITOR',
                       'actionCode': 'default', 'documentBody': '', 'parm': 'es',
                       'filterBody': body, 'options': {}}
            data = page.evaluate(SBERBANK_JS, payload)
            items = data.get('PurchaseList') or []
            if isinstance(items, dict):
                items = [items]
            if not items:
                break
            fresh = 0
            for entry in items:
                item = parse_sberbank_item(entry.get('_source', entry))
                if item and item['source_id'] not in seen:
                    seen.add(item['source_id'])
                    fresh += 1
                    yield item
            if fresh == 0 or len(items) < page_size:
                break


ROSELTORG = 'https://www.roseltorg.ru'

ROSELTORG_CARDS = """() => {
    const items = [...document.querySelectorAll('.js-etp-procedure-grid-item')];
    return items.map(el => {
        const titleLink = el.querySelector('.search-results__subject a');
        const lotLink = el.querySelector('.search-results__lot a');
        const section = el.querySelector('.search-results__section p');
        const region = el.querySelector('.search-results__region p');
        const customer = el.querySelector('.search-results__customer a');
        const price = el.querySelector('.search-results__sum p.desktop');
        const type = el.querySelector('.search-results__type');
        const deadline = el.querySelector('.search-results__time');
        const status = el.querySelector('.search-results__status');
        const tags = [...el.querySelectorAll('.procedure-tags a.chip')].map(a => a.innerText.trim());
        return {
            text: el.innerText,
            title: titleLink ? titleLink.innerText.trim() : '',
            href: titleLink ? titleLink.getAttribute('href') : '',
            lot: lotLink ? lotLink.innerText.trim() : '',
            section: section ? section.innerText.trim() : '',
            region: region ? region.innerText.trim() : '',
            customer: customer ? customer.innerText.trim() : '',
            price: price ? price.innerText.trim() : '',
            type: type ? type.innerText.trim() : '',
            deadline: deadline ? deadline.innerText.trim() : '',
            status: status ? status.innerText.trim() : '',
            tags: tags
        };
    });
}"""


def parse_roseltorg_card(card, base_url):
    """Разбирает карточку выдачи Росэлторга."""
    href = (card.get('href') or '').strip()
    if not href:
        return None
    if href.startswith('/'):
        href = urllib.parse.urljoin(base_url, href)
    title = (card.get('title') or '').strip()
    if not title:
        title = (card.get('text') or '')[:200].strip()
    match = re.search(r'/procedure/([^/]+)/', href)
    procedure_number = match.group(1) if match else ''
    price = parse_price(card.get('price') or '')
    if price is not None and price <= 0:
        price = None
    deadline_text = card.get('deadline') or ''
    deadline = None
    if deadline_text:
        found = re.search(r'(\d{2}\.\d{2}\.\d{4})\s+в\s+(\d{2}:\d{2})', deadline_text)
        if found:
            deadline = f'{found.group(1)} {found.group(2)}'
        else:
            deadline = parse_deadline(deadline_text)
    item = {'source': 'roseltorg', 'source_id': procedure_number or href.rstrip('/').rsplit('/', 1)[-1],
            'name': title, 'price': price, 'customer': (card.get('customer') or '').strip(),
            'deadline': deadline, 'url': href, 'section': (card.get('section') or '').strip(),
            'region': (card.get('region') or '').strip(), 'procedure_type': (card.get('type') or '').strip(),
            'status': (card.get('status') or '').strip(), 'tags': card.get('tags') or [],
            'raw_text': (card.get('text') or '')[:1000]}
    if procedure_number.isdigit() and len(procedure_number) >= 15:
        item['reg_number'] = procedure_number
    return item


def collect_roseltorg(page, cfg):
    """Поиск по Росэлторгу: общий поиск по всем секциям."""
    section = cfg['sources'].get('roseltorg') or {}
    queries = section.get('queries') or cfg['queries']
    max_pages = int(section.get('max_pages', 1))
    delay = int(section.get('delay_ms', 700))
    # WAF Росэлторга блокирует headless Chromium с дефолтным User-Agent.
    # Отдельный контекст с реалистичным UA обходит блок, не затрагивая другие ЭТП.
    browser = page.context.browser
    own_context = None
    if browser is not None:
        from .sources import source_proxy
        extra = {}
        proxy = source_proxy(cfg, 'roseltorg')
        if proxy:
            extra['proxy'] = proxy
        own_context = browser.new_context(
            locale='ru-RU', timezone_id='Europe/Moscow', **extra,
            user_agent='Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
                       '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
        page = own_context.new_page()
    for query in queries:
        seen = set()
        for page_number in range(1, max_pages + 1):
            params = {'query_field': query}
            if page_number > 1:
                params['page'] = page_number
            url = ROSELTORG + '/procedures/search?' + urllib.parse.urlencode(params)
            page.goto(url, wait_until='domcontentloaded', timeout=45000)
            try:
                page.wait_for_selector('.search-results', timeout=10000)
            except Exception:
                break
            cards = page.evaluate(ROSELTORG_CARDS)
            if not cards:
                break
            signature = tuple(sorted({str(c.get('href') or (c.get('text') or '')[:80]) for c in cards}))
            if signature in seen:
                break
            seen.add(signature)
            for card in cards:
                item = parse_roseltorg_card(card, ROSELTORG)
                if item:
                    yield item
            if len(cards) < 10:
                break
            page.wait_for_timeout(delay)
