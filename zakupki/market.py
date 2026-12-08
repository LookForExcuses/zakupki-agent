from __future__ import annotations
import json
import math
import re
import statistics
import urllib.parse

from .ai import request_json
from .store import month


from pathlib import Path

_PROMPT = Path(__file__).resolve().parent.parent / 'prompts' / 'market.md'
SYSTEM = (_PROMPT.read_text(encoding='utf-8') if _PROMPT.exists() else
          'Не придумывай ссылки и цены. Верни JSON с реальными товарными страницами.')


def _queries(item, result):
    work = '; '.join(f.get('value', '') for f in result.get('facts', [])
                     if f.get('field') == 'work' and f.get('value'))
    base = work or item.get('name') or ''
    # Убираем слова процедуры и хвост с заказчиком: они ломают товарный поиск.
    for noise in ('Оказание услуг по', 'Поставка', 'Выполнение работ по', 'на право заключения',
                  'в электронной форме', 'для нужд'):
        base = base.replace(noise, ' ')
    base = base.split('_')[0]
    base = re.sub(r'\b(АО|ООО|ПАО|ФГБУ|ГБУЗ|ГКУ|МБУ|МУП|ГУП)\b.*$', ' ', base)
    base = ' '.join(base.replace('"', ' ').split())[:180]
    return [base + ' купить цена', base + ' аналог цена']


def _extract_json(text):
    text = (text or '').strip()
    start, end = text.find('{'), text.rfind('}')
    if start < 0 or end <= start:
        return {}
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {}


def _clean_offers(data, limit=5, excluded=()):
    offers = []
    for raw in (data.get('offers') or [])[:limit * 3]:
        try:
            price = float(raw.get('price_rub'))
        except (TypeError, ValueError):
            continue
        url = str(raw.get('url') or '')
        if not url.startswith('http') or price <= 0:
            continue
        # Площадки из excluded.sites не годятся как доказательство цены:
        # поиск по ним не работает, карточки не открываются.
        host = (urllib.parse.urlparse(url).hostname or '').lower()
        if any(host == d or host.endswith('.' + d) for d in excluded):
            continue
        path = urllib.parse.urlparse(url).path.lower()
        # Категория/поиск — не доказательство наличия конкретной позиции.
        if (path in ('', '/') or '/catalog/' in path or '/category/' in path
                or '/search/' in path or path.endswith('/servers/')):
            continue
        offers.append({'title': str(raw.get('title') or '')[:200], 'price': price,
                       'url': url, 'shop': str(raw.get('shop') or '')[:80]})
        if len(offers) >= limit:
            break
    return offers


def _market_call(cfg, store, query):
    ai = cfg['ai']
    limit = float((cfg.get('market') or {}).get('max_usd_per_request', 0.03))
    rid = store.reserve(limit, ai.get('monthly_limit_usd'))
    if not rid:
        raise RuntimeError('Месячный бюджет API исчерпан')
    payload = {
        'model': (cfg.get('market') or {}).get('model', 'perplexity/sonar'),
        'temperature': 0.1,
        'max_tokens': 700,
        'messages': [
            {'role': 'system', 'content': SYSTEM},
            {'role': 'user', 'content': (
                f'Найди предложения: {query}. Верни строго JSON: '
                '{"offers":[{"title":"","price_rub":0,"url":"","shop":""}],"summary":""}. '
                'Ссылка должна вести на карточку товара, а не на категорию. '
                'Цены — в рублях, только если они есть на странице. '
                'URL обязательно должен вести на карточку товара с моделью/артикулом, '
                'не на /catalog/, /category/ или поиск.')},
        ],
    }
    try:
        response = request_json(ai['base_url'] + '/chat/completions', payload,
                                cfg['api_key'], ai['timeout_seconds'])
    except Exception:
        store.settle(rid, limit, {'failed': True})
        raise
    usage = response.get('usage') or {}
    cost = usage.get('cost')
    store.settle(rid, cost if isinstance(cost, (int, float)) else limit, usage)
    content = response['choices'][0]['message']['content']
    data = _extract_json(content)
    excluded = tuple(str(s).lower() for s in
                    ((cfg.get('excluded') or {}).get('sites') or []))
    return _clean_offers(data, excluded=excluded), str(data.get('summary') or ''), response.get('citations') or []


def shop_links(query, cfg, limit=8):
    """Прямые поисковые ссылки в магазинах: цена проверяется вручную.

    Магазины закрывают автоматические запросы антиботом, поэтому вместо
    парсинга отдаём готовые ссылки на поиск по конкретной позиции.
    """
    shops = ((cfg.get('market') or {}).get('shops') or [])
    q = urllib.parse.quote_plus(query[:120])
    links = []
    for shop in shops[:limit]:
        template = shop.get('search') or ''
        if '{q}' not in template:
            continue
        links.append((shop.get('name') or shop.get('domain') or 'магазин',
                      template.replace('{q}', q)))
    return links

def price_lookup(query, cfg):
    """Товары и цены: модель находит ссылки, парсер подтверждает цену.

    Модель с веб-поиском даёт список карточек, но путает цены и габариты.
    Поэтому каждая ссылка открывается напрямую, и в отчёт попадает только
    цена, снятая с разметки карточки.
    """
    ai = cfg['ai']
    ws = (cfg.get('market') or {}).get('web_search') or {}
    model = ws.get('model') or 'google/gemini-2.5-flash:online'
    prompt = (f'Найди в российских интернет-магазинах товар: {query}. '
              'Верни только прямые ссылки на карточки товаров (5-8 штук), '
              'по одной в строке, без цен и описаний. '
              'Только карточки товара, не категории и не поиск.')
    payload = {'model': model, 'temperature': 0.0, 'max_tokens': 700,
               'messages': [{'role': 'user', 'content': prompt}]}
    response = request_json(ai['base_url'] + '/chat/completions', payload,
                            cfg['api_key'], ai['timeout_seconds'])
    answer = response['choices'][0]['message']['content']
    from .prices import urls_from_text, verify_urls, format_offers
    urls = urls_from_text(answer)
    offers = verify_urls(urls, limit=10)
    if offers:
        return format_offers(offers)
    return ('Цены не подтверждены: модель вернула ссылки, но карточки не отдали цену.'
            + chr(10) + 'Ссылки от модели:' + chr(10) + chr(10).join(urls[:8]))


def build_report(item, result, offers, summary, citations=None, cfg=None, query=None):
    contract = result.get('contract') or {}
    amount = contract.get('amount_rub') or item.get('price')
    if offers:
        prices = sorted(o['price'] for o in offers)
        low, median, high = prices[0], statistics.median(prices), prices[-1]
        if amount:
            delta = float(amount) - low
            verdict = ('Предварительно выгодно' if delta > 0 else 'По рынку дороже закупки')
            money = (f'Сумма закупки: {amount:,.0f} ₽\n'
                     f'Рынок: от {low:,.0f} до {high:,.0f} ₽, медиана {median:,.0f} ₽\n'
                     f'Разница до минимальной цены: {delta:,.0f} ₽\n').replace(',', ' ')
        else:
            verdict = 'Сумма закупки неизвестна'
            money = f'Рынок: от {low:,.0f} до {high:,.0f} ₽\n'.replace(',', ' ')
    else:
        verdict = 'Недостаточно данных'
        money = ('Реальных карточек товара с ценой не найдено. Для расчёта нужна '
                 'спецификация: модель, количество и допустимые аналоги.\n')
    lines = ['💰 ЭКОНОМИКА: ' + verdict, item.get('name', 'Закупка'), money.rstrip(),
             'Оценка без доставки, монтажа, НДС и трудозатрат — это не гарантия маржи.']
    if offers:
        lines.append('Предложения:')
        for o in offers:
            shop = o['shop'] or urllib.parse.urlparse(o['url']).hostname
            lines.append(f"• {o['title']} — {o['price']:,.0f} ₽ ({shop})\n  {o['url']}".replace(',', ' '))
    if summary:
        lines.append('Пояснение: ' + summary[:500])
    for url in (citations or [])[:3]:
        lines.append('Источник: ' + str(url))
    if cfg and query:
        links = shop_links(query, cfg)
        if links:
            lines.append('Где проверить цену:')
            for name, link in links:
                lines.append(f'• {name}: {link}')
    lines.append('Ссылка на закупку: ' + (item.get('url') or 'не указана'))
    return '\n'.join(lines)


def market_report(cfg, store, item, result):
    queries = _queries(item, result)
    all_offers, summaries, cites = [], [], []
    for query in queries[:2]:
        offers, summary, citations = _market_call(cfg, store, query)
        all_offers.extend(offers)
        if summary:
            summaries.append(summary)
        cites.extend(citations)
        if all_offers:
            break
    # Дедупликация по ссылке.
    unique = {o['url']: o for o in all_offers}
    return build_report(item, result, list(unique.values())[:5], ' '.join(summaries),
                       cites, cfg=cfg, query=queries[0] if queries else '')
