from __future__ import annotations
import json
import re
import tempfile
import time
import urllib.parse
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from .documents import read_document, document_hash

MOS = 'https://zakupki.mos.ru'
EIS = 'https://zakupki.gov.ru'
# Домены, с которых разрешено скачивать приложения. Список должен совпадать
# с рабочими источниками из docs/sources.md, иначе кнопка «Документы»
# молча отклоняет ссылки коммерческих ЭТП.
DOCUMENT_HOSTS = ('zakupki.mos.ru', 'zakupki.gov.ru', 'tektorg.ru', 'etpgpb.ru',
                  'otc.ru', 'b2b-center.ru', 'fabrikant.ru', 'zakazrf.ru',
                  'sberbank-ast.ru', 'roseltorg.ru', 'rts-market.ru', 'lot-online.ru', 'etp.gpb.ru')


def document_host_allowed(host):
    host = (host or '').lower()
    return any(host == d or host.endswith('.' + d) for d in DOCUMENT_HOSTS)


SNIPPET_FIELDS = ('name', 'price', 'customer', 'deadline', 'law', 'reg_number', 'url', 'raw_text')


def snippet_fragments(item):
    """Фрагменты для быстрого отбора: только данные выдачи, без браузера."""
    fields = {key: item.get(key) for key in SNIPPET_FIELDS}
    price = item.get('price')
    price_text = f'{price:,.0f} ₽'.replace(',', ' ') if isinstance(price, (int, float)) and price else 'не указана'
    plain = '\n'.join([
        f"Название: {item.get('name') or 'не указано'}",
        f"Заказчик: {item.get('customer') or 'не указан'}",
        f"НМЦ: {price_text}",
        f"Срок подачи: {item.get('deadline') or 'не указан'}",
        f"Закон: {item.get('law') or 'не указан'}",
        f"Номер: {item.get('reg_number') or item.get('source_id') or 'не указан'}",
        f"Ссылка: {item.get('url') or 'не указана'}",
        f"Описание: {item.get('raw_text') or 'не указано'}",
    ])
    return ([{'source': 'карточка:выдача', 'text': json.dumps(fields, ensure_ascii=False)},
             {'source': 'карточка:текст', 'text': plain},
             {'source': 'режим', 'text': 'Первичный отбор по данным выдачи поиска. '
                                         'Карточка и приложения не открывались: полный разбор по кнопке «Документы».'}],
            [])


class PartialPass(RuntimeError):
    """Проход остановлен лимитом страниц: данные сохранены, охват неполный.

    Это не сбой транспорта, поэтому такой проход не должен выглядеть как СБОЙ
    в status и не должен порождать уведомление об ошибке источника.
    """


def signals(item, cfg):
    text = json.dumps(item, ensure_ascii=False).lower().replace('ё', 'е')
    return {'positive': [x for x in cfg['positive_patterns'] if re.search(x, text)],
            'soft_stops': [x for x in cfg['soft_stop_patterns'] if re.search(x, text)]}


POWER_PATTERN = re.compile(
    r'\bибп\b|\bups\b|бесперебойн|аккумуляторн\w*\s+батаре|батарейные модули|'
    r'источник\w*\s+бесперебойн', re.I)


def _lower_blob(item):
    return json.dumps(item, ensure_ascii=False).lower().replace('ё', 'е')


def excluded_site(item, cfg):
    """Площадка в списке исключений: запись не сохраняем и не анализируем."""
    sites = ((cfg.get('excluded') or {}).get('sites') or [])
    if not sites:
        return False
    host = (urllib.parse.urlparse(item.get('url') or '').hostname or '').lower()
    if not host:
        return False
    return any(host == s.lower() or host.endswith('.' + s.lower()) for s in sites)


# Субъекты РФ, кроме Москвы и области. Нужны, чтобы блокировать региональные
# закупки ИБП, но не терять московские, в названии которых нет слова «Москва».
OTHER_REGIONS = re.compile(
    r'\b(?:петербург|ленинградск|новосибирск|екатеринбург|свердловск|нижегородск|'
    r'казанск|татарстан|челябинск|самарск|омск|ростовск|уфимск|башкортостан|'
    r'красноярск|воронежск|пермск|волгоградск|краснодарск|саратовск|тюменск|'
    r'иркутск|бурят|забайкальск|амурск|сахалинск|хабаровск|приморск|'
    r'калининградск|архангельск|мурманск|вологодск|ярославск|тверск|'
    r'тульск|калужск|рязанск|смоленск|брянск|орловск|курск|белгородск|'
    r'липецк|тамбовск|пензенск|ульяновск|саратовск|оренбургск|'
    r'курганск|кемеровск|томск|алтайск|хакас|тыва|якутск|саха\b|'
    r'чукотск|камчатск|магаданск|еврейск|ненецк|ханты|мансийск|ямал|'
    r'коми\b|карели|адыге|калмык|карачаев|кабардин|осети|'
    r'ингушет|чечен|дагестан|ставрополь|крым|севастополь|'
    r'петербургск)', re.I)

# «Московская» не содержит «москв» (там «московск») — нужны оба варианта.
# Города и области вне Москвы: нужны, когда в карточке нет поля region
# (Фабрикант отдаёт только название и заказчика).
OTHER_CITIES = re.compile(
    r'\b(?:казан|новосибирск|челябинск|екатеринбург|красноярск|самар|нижегородск|татарстан|'
    r'башкорт|воронежск|иркутск|хабаровск|приморск|краснодарск|ростовск|тюменск|омск|'
    r'томск|пермск|волгоградск|саратовск|ульяновск|оренбургск|астраханск|'
    r'калининградск|архангельск|мурманск|вологодск|ярославск|тверск|тульск|'
    r'калужск|рязанск|смоленск|брянск|орловск|курск|белгородск|липецк|тамбовск|'
    r'пензенск|псковск|петрозаводск|черномор|упрдор)', re.I)

# Короткие сокращения регионов — только целым словом.
OTHER_ABBR = re.compile(r'\b(?:нсо|хмао|янао|рт|рб|спб)\b', re.I)


MOSCOW_HINTS = re.compile(r'москв|московск', re.I)


def region_allowed(item, cfg):
    """Региональное ограничение по направлению.

    Для направлений, где нужен выезд (ИБП, видеонаблюдение, СКУД),
    допускаем только Москву и область. Режим задаётся флагом
    geography.strict_niches:

    * True  — нужен явный признак Москвы/области, иначе блок (по умолчанию);
    * False — блокируем только явный другой регион, неизвестный пропускаем.

    Так «ГБУЗ НСО» и «Упрдор Черноморье» без поля region не проходят:
    ехать туда не нужно.
    """
    niches = ((cfg.get('geography') or {}).get('niche_regions') or {})
    if not niches:
        return True
    strict = (cfg.get('geography') or {}).get('strict_niches', True)
    blob = _lower_blob(item)
    from .niches import patterns as _build_patterns
    niche_patterns = _build_patterns()
    for slug, regions in niches.items():
        pattern = niche_patterns.get(slug) or (POWER_PATTERN if slug == 'power' else None)
        if pattern is None or not pattern.search(blob):
            continue
        region = str(item.get('region') or '').strip().lower().replace('ё', 'е')
        if region and region not in ('россия', 'рф', 'российская федерация'):
            if MOSCOW_HINTS.search(region):
                return True
            if strict:
                return False
        if MOSCOW_HINTS.search(blob):
            return True
        if OTHER_REGIONS.search(blob) or OTHER_CITIES.search(blob) or OTHER_ABBR.search(blob):
            return False
        if strict:
            return False
    return True


SERVICE_WORDS = re.compile(
    r'услуг|обслуживан|сопровожден|администрирован|аудит|обследован|разработ|'
    r'консультац|настройк|поддержк|диагностик|интеграц|автоматизац|документац|'
    r'реинжиниринг|оптимизац|внедрен|ремонт', re.I)


def selects(item, cfg):
    """Отбор записи для платного анализа.

    Заголовки на портале часто состоят из названий групп ОКПД2 («ТОВАРЫ
    ИНФОРМАЦИОННО-ТЕХНОЛОГИЧЕСКИЕ ... ОРГТЕХНИКА»), поэтому одного совпадения
    ключевого слова мало: стоп-сигнал отменяет отбор, если в названии нет
    явного признака услуги или работы.
    """
    sig = signals(item, cfg)
    if excluded_site(item, cfg):
        sig['excluded_site'] = True
        return False, sig
    if not sig['positive']:
        return False, sig
    name = item.get('name') or ''
    if sig['soft_stops'] and not SERVICE_WORDS.search(name):
        return False, sig
    if not region_allowed(item, cfg):
        sig['region_blocked'] = True
        return False, sig
    return True, sig


def page_guard(items, seen_pages):
    signature = tuple(str(i.get('source_id', i.get('auctionId'))) for i in items)
    if signature and signature in seen_pages:
        raise RuntimeError('Источник повторил страницу: сбор неполон')
    seen_pages.add(signature)


def source_proxy(cfg, source):
    """Прокси для отдельной площадки.

    Глобальный cfg['proxy'] применяется ко всему браузеру. Если площадка
    задаёт собственный proxy в своей секции, он перекрывает глобальный:
    так РТС можно вести через VPN, а ЕИС и Москву оставить напрямую.
    """
    section = (cfg.get('sources') or {}).get(source) or {}
    proxy = section.get('proxy')
    if not proxy:
        return None
    if isinstance(proxy, str):
        return {'server': proxy}
    server = (proxy.get('server') or '').strip()
    if not server:
        return None
    result = {'server': server}
    for key in ('username', 'password', 'bypass'):
        if proxy.get(key):
            result[key] = proxy[key]
    return result


def proxy_config(cfg):
    """Прокси для площадок, недоступных напрямую.

    Часть ЭТП не отвечает по TCP из домашних сетей. Прокси задаётся в конфиге
    (proxy.server / username / password) и применяется только к браузеру
    монитора, а не ко всей системе.
    """
    proxy = cfg.get('proxy') or {}
    server = (proxy.get('server') or '').strip()
    if not server:
        return None
    result = {'server': server}
    if proxy.get('username'):
        result['username'] = proxy['username']
    if proxy.get('password'):
        result['password'] = proxy['password']
    if proxy.get('bypass'):
        result['bypass'] = proxy['bypass']
    return result


class BrowserSources:
    def __init__(self, cfg):
        self.cfg = cfg
        self.playwright = self.browser = self.context = self.page = None

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self.playwright = sync_playwright().start()
        proxy = proxy_config(self.cfg)
        self.browser = self.playwright.chromium.launch(proxy=proxy) if proxy else self.playwright.chromium.launch()
        # Часовой пояс площадки: без него ГПБ отдаёт время в UTC с меткой Z,
        # и дедлайн уезжает на 3 часа относительно московского.
        self.context = self.browser.new_context(locale='ru-RU', timezone_id='Europe/Moscow')
        self.page = self.context.new_page()
        return self

    def __exit__(self, *args):
        if self.browser:
            self.browser.close()
        if self.playwright:
            self.playwright.stop()

    def mos_fetch(self, url):
        if urllib.parse.urlparse(self.page.url).hostname != 'zakupki.mos.ru':
            self.page.goto(MOS + '/ru', wait_until='domcontentloaded', timeout=60000)
        return self.page.evaluate('''async url => {
          const r = await fetch(url, {headers:{Accept:'application/json'}});
          if(!r.ok) throw new Error('HTTP ' + r.status);
          return await r.json();
        }''', url)

    def collect_mos(self, historical_days=0):
        cfg = self.cfg['sources']['mos']
        cutoff = datetime.now(ZoneInfo('Europe/Moscow')) - timedelta(days=historical_days)
        seen = set()
        for number in range(cfg['max_pages']):
            dto = {'filter': {'typeIn': {'values': [1]}, 'auctionSpecificFilter': {
                'stateIdIn': [19000003, 19000004] if historical_days else [19000002]}},
                'order': [{'field': 'EndDate' if historical_days else 'BeginDate', 'desc': True}],
                'withCount': False, 'take': cfg['page_size'], 'skip': number * cfg['page_size']}
            body = self.mos_fetch('https://old.zakupki.mos.ru/api/Cssp/Purchase/Query?queryDto=' +
                                  urllib.parse.quote(json.dumps(dto)))
            if not isinstance(body, dict) or not isinstance(body.get('items'), list):
                raise RuntimeError('Неожиданный ответ поиска mos.ru')
            items = body['items']
            page_guard(items, seen)
            older = False
            for i in items:
                if historical_days:
                    try:
                        end = datetime.strptime(i['endDate'], '%d.%m.%Y %H:%M:%S').replace(tzinfo=ZoneInfo('Europe/Moscow'))
                        if end < cutoff:
                            older = True
                            continue
                    except (ValueError, KeyError):
                        pass
                yield {'source': 'mos', 'source_id': str(i['auctionId']), 'name': i.get('name', ''),
                       'price': i.get('startPrice'), 'customer': (i.get('customers') or [{}])[0].get('name', ''),
                       'deadline': i.get('endDate'), 'published_at': i.get('beginDate'),
                       'url': MOS + '/auction/' + str(i['auctionId']),
                       'historical': bool(historical_days), 'raw': i}
            if len(items) < cfg['page_size'] or older:
                return
        raise PartialPass('лимит страниц mos.ru: сбор неполон, увеличьте max_pages')

    STATE_LABEL = {19000003: 'не состоялась', 19000004: 'проведена'}

    def collect_mos_closed(self, hours=24):
        """Завершённые котировочные сессии за последние часы.

        Сессия живёт от нескольких часов до суток, поэтому опрос только активных
        закупок теряет всё, что открылось и закрылось между проходами (или пока
        компьютер спал). Завершённые сессии забираются отдельным проходом.
        """
        cfg = self.cfg['sources']['mos']
        since = datetime.now(ZoneInfo('Europe/Moscow')) - timedelta(hours=hours)
        seen = set()
        for number in range(cfg['max_pages']):
            dto = {'filter': {'typeIn': {'values': [1]},
                              'auctionSpecificFilter': {'stateIdIn': [19000003, 19000004]}},
                   'order': [{'field': 'EndDate', 'desc': True}],
                   'withCount': False, 'take': cfg['page_size'], 'skip': number * cfg['page_size']}
            body = self.mos_fetch('https://old.zakupki.mos.ru/api/Cssp/Purchase/Query?queryDto=' +
                                  urllib.parse.quote(json.dumps(dto)))
            if not isinstance(body, dict) or not isinstance(body.get('items'), list):
                raise RuntimeError('Неожиданный ответ завершённых сессий mos.ru')
            items = body['items']
            page_guard(items, seen)
            older = False
            for i in items:
                try:
                    end = datetime.strptime(i['endDate'], '%d.%m.%Y %H:%M:%S').replace(tzinfo=ZoneInfo('Europe/Moscow'))
                except (ValueError, KeyError):
                    continue
                if end < since:
                    older = True
                    continue
                yield {'source': 'mos', 'source_id': str(i['auctionId']), 'name': i.get('name', ''),
                       'price': i.get('startPrice'), 'customer': (i.get('customers') or [{}])[0].get('name', ''),
                       'deadline': i.get('endDate'), 'url': MOS + '/auction/' + str(i['auctionId']),
                       'historical': True, 'closed': True,
                       'outcome': i.get('stateName') or self.STATE_LABEL.get(i.get('stateId'), 'завершена'),
                       'raw': i}
            if len(items) < cfg['page_size'] or older:
                return

    def collect_eis(self, historical_days=0):
        cfg = self.cfg['sources']['eis']
        extra = {'proxy': source_proxy(self.cfg, 'eis')} if source_proxy(self.cfg, 'eis') else {}
        context = self.browser.new_context(ignore_https_errors=cfg.get('ignore_https_errors', False),
                                           locale='ru-RU', timezone_id='Europe/Moscow', **extra)
        page = context.new_page()
        try:
            searches = [(q, None) for q in self.cfg['queries']]
            searches += [('', code) for code in self.cfg['okpd2_prefixes']]
            for query, code in searches:
                seen = set()
                for number in range(1, cfg['max_pages'] + 1):
                    params = {'searchString': query, 'morphology': 'on', 'sortBy': 'UPDATE_DATE',
                              'sortDirection': 'false', 'recordsPerPage': '_50', 'pageNumber': number,
                              'fz44': 'on', 'fz223': 'on'}
                    if not historical_days:
                        params['af'] = 'on'
                    # customerPlace filters by the customer's region: 249 records for
                    # "сопровождение ИС" (Москва+область) vs 1800 across Russia.
                    # delKladrIds filters delivery place instead and cuts it to 4, so
                    # it must not be used here.
                    if cfg.get('region_kladr'):
                        params['customerPlace'] = ','.join(cfg['region_kladr'])
                    if code:
                        # Search classifier by published code string as well as
                        # title queries. Precise classifier IDs require portal mapping.
                        params['searchString'] = code
                    if historical_days:
                        params['publishDateFrom'] = (datetime.now(ZoneInfo('Europe/Moscow')) -
                            timedelta(days=historical_days)).strftime('%d.%m.%Y')
                        params['publishDateTo'] = datetime.now(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y')
                    page.goto(EIS + '/epz/order/extendedsearch/results.html?' + urllib.parse.urlencode(params),
                              wait_until='domcontentloaded', timeout=45000)
                    page.locator('.search-registry-entry-block, .search-results__total, .search-results__empty').first.wait_for(timeout=15000)
                    items = page.locator('.search-registry-entry-block').evaluate_all('''els => els.map(el => {
                      const t = s => el.querySelector(s)?.textContent.trim() || '';
                      const a = el.querySelector('.registry-entry__header-mid__number a');
                      const titles = [...el.querySelectorAll('.data-block__title')];
                      const values = [...el.querySelectorAll('.data-block__value')];
                      const ix = titles.findIndex(x=>x.textContent.includes('Окончание'));
                      return {source:'eis', source_id:t('.registry-entry__header-mid__number a').replace(/\\D/g,''),
                        reg_number:t('.registry-entry__header-mid__number a').replace(/\\D/g,''),
                        name:t('.registry-entry__body-value'), customer:t('.registry-entry__body-href a'),
                        price:parseFloat(t('.price-block__value').replace(/[^\\d,.]/g,'').replace(',','.')) || null,
                        law:t('.registry-entry__header-top__title'),
                        deadline:ix>=0 ? values[ix]?.textContent.trim() : null,
                        published_at:(el.innerText.split('Размещено')[1]||'').trim().slice(0,10) || null,
                        url:a ? a.href : '', raw_text:el.innerText};
                    })''')
                    if any(not i['source_id'] or not i['url'] for i in items):
                        raise RuntimeError('Изменился формат карточек ЕИС')
                    page_guard(items, seen)
                    for item in items:
                        item['historical'] = bool(historical_days)
                        yield item
                    if len(items) < 50:
                        break
                else:
                    raise PartialPass('лимит страниц ЕИС: сбор неполон')
        finally:
            context.close()

    def collect(self, source, historical_days=0):
        if source == 'mos':
            yield from self.collect_mos(historical_days)
        elif source == 'eis':
            yield from self.collect_eis(historical_days)
        elif source == 'etpgpb':
            from .sources_etp import collect_gpb
            yield from collect_gpb(self.page, self.cfg)
        elif source == 'tektorg':
            from .sources_etp import collect_tektorg
            yield from collect_tektorg(self.page, self.cfg)
        elif source == 'otc':
            from .sources_etp import collect_otc
            yield from collect_otc(self.page, self.cfg)
        elif source == 'b2b':
            from .sources_etp import collect_b2b
            yield from collect_b2b(self.page, self.cfg)
        elif source == 'fabrikant':
            from .sources_etp import collect_fabrikant
            yield from collect_fabrikant(self.page, self.cfg)
        elif source == 'zakazrf':
            from .sources_etp import collect_zakazrf
            yield from collect_zakazrf(self.page, self.cfg)
        elif source == 'sberbank_ast':
            from .sources_etp import collect_sberbank
            yield from collect_sberbank(self.page, self.cfg)
        elif source == 'roseltorg':
            from .sources_etp import collect_roseltorg
            yield from collect_roseltorg(self.page, self.cfg)
        else:
            raise RuntimeError('Интеграция ' + source + ' не проверена; источник не подключён')

    def enrich(self, item, with_documents=True, with_card=True):
        if not with_card:
            return snippet_fragments(item)
        fragments = [{'source': 'карточка:метаданные', 'text': json.dumps(item, ensure_ascii=False)}]
        warnings = []
        links = []
        ctx = self.context
        own_ctx = None
        if item['source'] == 'mos':
            card = self.mos_fetch(MOS + '/newapi/api/Auction/Get?auctionId=' + item['source_id'])
            fragments.append({'source': 'карточка:mos', 'text': json.dumps(card, ensure_ascii=False)})
            # File metadata is nested; collect file storage identifiers, deduplicate below.
            def walk(obj):
                if isinstance(obj, dict):
                    fid = obj.get('fileStorageId') or obj.get('fileId')
                    if fid:
                        links.append((MOS + '/newapi/api/FileStorage/Download?id=' + str(fid),
                                      obj.get('name') or obj.get('fileName') or str(fid)))
                    for val in obj.values():
                        walk(val)
                elif isinstance(obj, list):
                    for val in obj:
                        walk(val)
            for f in card.get('files') or []:
                if f.get('id'):
                    links.append((MOS + '/newapi/api/FileStorage/Download?id=' + str(f['id']), f.get('name', str(f['id']))))
            walk(card)
        elif item['source'] == 'eis':
            own_ctx = self.browser.new_context(ignore_https_errors=self.cfg['sources']['eis'].get('ignore_https_errors', False),
                                               locale='ru-RU', timezone_id='Europe/Moscow')
            ctx = own_ctx
            page = ctx.new_page()
            try:
                page.goto(item['url'], wait_until='domcontentloaded', timeout=45000)
                page.locator('body').wait_for()
                text = page.locator('body').inner_text()
                if not item.get('reg_number') or item['reg_number'] not in text:
                    raise RuntimeError('Карточка ЕИС не подтверждена номером извещения')
                fragments.append({'source': 'карточка:ЕИС', 'text': text})
                docs_url = item['url'].replace('common-info.html', 'documents.html')
                page.goto(docs_url, wait_until='domcontentloaded', timeout=45000)
                links = page.locator("a[href*='filestore']").evaluate_all('els=>els.map(e=>[e.href,e.textContent.trim()])')
            except BaseException:
                own_ctx.close()
                raise
        elif item['source'] in ('tektorg', 'etpgpb', 'otc', 'b2b', 'fabrikant',
                                 'zakazrf', 'sberbank_ast', 'roseltorg'):
            # У коммерческих ЭТП нет единого API карточки: читаем страницу
            # и собираем приложения по расширению или подписи ссылки.
            own_ctx = self.browser.new_context(ignore_https_errors=True, locale='ru-RU',
                                               timezone_id='Europe/Moscow')
            ctx = own_ctx
            page = own_ctx.new_page()
            try:
                page.goto(item['url'], wait_until='domcontentloaded', timeout=45000)
                page.wait_for_timeout(1200)
                text = page.locator('body').inner_text()
                fragments.append({'source': 'карточка:' + item['source'], 'text': text})
                for anchor in page.query_selector_all('a[href]'):
                    try:
                        if anchor.evaluate("e => !!e.closest('footer')"):
                            continue
                        href = anchor.get_attribute('href') or ''
                        label = (anchor.inner_text() or '').strip()
                        if any(word in label.lower() for word in
                               ('политик', 'согласие', 'презентация о компании', 'противодействие коррупции')):
                            continue
                        full = urllib.parse.urljoin(page.url, href)
                        is_file = bool(re.search(r'\.(pdf|docx?|xlsx?|zip|rtf|odt|txt|csv)(\?|$)', full, re.I))
                        is_doc = any(word in label.lower() for word in
                                     ('скачать', 'документац', 'приложен', 'техническое задание', 'проект договора'))
                        if full.startswith('https://') and (is_file or is_doc):
                            links.append((full, label or full.rsplit('/', 1)[-1]))
                    except Exception:
                        continue
            except Exception as e:
                warnings.append('Карточка источника не прочитана: ' + type(e).__name__)
        else:
            warnings.append('Полная карточка этого источника не подключена')
        cfg = self.cfg['documents']
        unique = list(dict.fromkeys((str(url), str(name)) for url, name in links))
        # Dedup by URL, not display name.
        unique = list({url: (url, name) for url, name in unique}.values())
        if not with_documents:
            # Первичный отбор идёт по карточке: скачивание всех приложений на
            # каждую закупку занимает минуты. Полный разбор - по кнопке.
            fragments.append({'source': 'документы',
                              'text': 'Приложения при первичном отборе не скачивались; решение принято по карточке. '
                                      'Полный разбор приложений доступен по кнопке «Документы».'})
            return fragments, warnings
        if not unique:
            warnings.append('Документы отсутствуют либо ссылки не удалось распознать; анализ предварительный')
        if len(unique) > cfg['max_files']:
            warnings.append('Количество документов превышает лимит; часть не прочитана')
        try:
            with tempfile.TemporaryDirectory() as tmp:
                deadline = time.monotonic() + float(cfg.get('max_total_seconds', 90))
                for index, (url, name) in enumerate(unique[:cfg['max_files']]):
                    if time.monotonic() > deadline:
                        warnings.append('Лимит времени на документы исчерпан; часть файлов не прочитана')
                        break
                    try:
                        parsed = urllib.parse.urlparse(url)
                        if parsed.scheme != 'https' or not document_host_allowed(parsed.hostname):
                            warnings.append('Ссылка документа за пределами разрешённых доменов: ' + name)
                            continue
                        # ЭТП часто отдаёт 302 на filestore ЕИС: идём по
                        # редиректу, но проверяем конечный домен по allowlist.
                        resp = ctx.request.get(url, timeout=25000, max_redirects=5)
                        final_host = urllib.parse.urlparse(resp.url).hostname
                        if not document_host_allowed(final_host):
                            warnings.append('Редирект документа за пределы разрешённых доменов: ' + name)
                            continue
                        if not resp.ok:
                            raise RuntimeError('HTTP ' + str(resp.status))
                        size = resp.headers.get('content-length')
                        if size and int(size) > cfg['max_download_bytes']:
                            raise RuntimeError('Файл превышает лимит размера')
                        body = resp.body()
                        if len(body) > cfg['max_download_bytes']:
                            raise RuntimeError('Файл превышает лимит размера')
                        cd = urllib.parse.unquote(resp.headers.get('content-disposition', ''))
                        match = re.search(r'\.(pdf|docx?|xlsx?|zip|rtf|odt|txt|csv|png|jpe?g|tiff?)(?:[";\s]|$)', cd, re.I)
                        ext = '.' + match.group(1).lower() if match else Path(name).suffix.lower()
                        if not ext:
                            ext = '.pdf' if body.startswith(b'%PDF') else '.bin'
                        path = Path(tmp) / (str(index) + ext)
                        path.write_bytes(body)
                        text, notes = read_document(path, cfg)
                        warnings.extend(name + ': ' + n for n in notes)
                        if text:
                            fragments.append({'source': 'документ:' + name + ':' + document_hash(path), 'text': text})
                    except Exception as e:
                        warnings.append('Не скачан документ ' + name + ': ' + type(e).__name__)
        finally:
            if own_ctx:
                own_ctx.close()
        return fragments, warnings
