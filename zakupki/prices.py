"""Проверка цен по карточкам магазинов.

Схема: модель с веб-поиском находит ссылки на товары, а этот модуль
открывает каждую карточку и снимает цену из разметки. Так в отчёте
остаются только подтверждённые цены, а не догадки модели.

Поиск внутри магазинов не используется: у большинства он на JS и
headless-браузер блокируется. Карточки отдаются обычным GET.
"""
from __future__ import annotations

import html as htmlmod
import re
import urllib.parse

import requests

UA = {
    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
                  '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml',
    'Accept-Language': 'ru-RU,ru;q=0.9',
}

BAD_URL = re.compile(r'/catalog/?$|/category/|/search|\?page=|/tag/|/brand/|'
                    r'/catalog/[a-z0-9\-]+/?$|akkumulyatornyie-batarei|'
                    r'/catalog/battery/[a-z0-9\-]+/?$', re.I)
PRICE_RE = re.compile(r'(\d[\d\s\u00a0]{2,8})\s*(?:₽|руб\.?|р\.)', re.I)
URL_RE = re.compile(r'https?://[^\s<>"\')\]]+')


def is_product_url(url):
    """Карточка товара, а не категория: есть цифра в пути или .html."""
    if BAD_URL.search(url):
        return False
    path = urllib.parse.urlparse(url).path
    if not path or path == '/':
        return False
    if path.endswith('.html'):
        return True
    return bool(re.search(r'\d', path))


def _get(url, timeout=20):
    return requests.get(url, headers=UA, timeout=timeout, verify=False, allow_redirects=True)


def _text(html):
    html = re.sub(r'<(script|style).*?</\1>', ' ', html, flags=re.S | re.I)
    html = re.sub(r'<[^>]+>', ' ', html)
    return htmlmod.unescape(re.sub(r'\s+', ' ', html))


def _title(html):
    m = re.search(r'<title[^>]*>(.*?)</title>', html, re.S | re.I)
    return htmlmod.unescape(m.group(1)).strip()[:160] if m else ''


def extract_price(html):
    """Цена из карточки: JSON-LD, microdata, og:price, затем текст."""
    for m in re.finditer(r'"price"\s*:\s*"?(\d+[.,]?\d*)"?', html):
        try:
            value = float(m.group(1).replace(',', '.'))
        except ValueError:
            continue
        if 100 <= value <= 2_000_000:
            return int(value)
    for pat in (r'itemprop=["\']price["\'][^>]*content=["\']([\d.,]+)',
                r'property=["\']og:price:amount["\'][^>]*content=["\']([\d.,]+)',
                r'data-price=["\']([\d.,]+)'):
        for m in re.finditer(pat, html):
            try:
                value = float(m.group(1).replace(',', '.').replace(' ', ''))
            except ValueError:
                continue
            if 100 <= value <= 2_000_000:
                return int(value)
    text = _text(html)
    values = []
    for m in PRICE_RE.finditer(text):
        digits = re.sub(r'[^\d]', '', m.group(1))
        if digits and 100 <= int(digits) <= 2_000_000:
            values.append(int(digits))
    return min(values) if values else None


def fetch_card(url):
    """Открывает карточку и возвращает {title, price, url} или None."""
    try:
        r = _get(url)
    except Exception:
        return None
    if r.status_code >= 400:
        return None
    price = extract_price(r.text)
    if not price:
        return None
    return {'title': _title(r.text), 'price': price, 'url': url}


def urls_from_text(text):
    """Достаёт ссылки из ответа модели, отбрасывая мусор."""
    out = []
    for raw in URL_RE.findall(text or ''):
        url = raw.rstrip('.,;:)')
        if url in out or not is_product_url(url):
            continue
        out.append(url)
    return out


def verify_urls(urls, limit=10):
    """Проверяет ссылки: оставляет только карточки с ценой."""
    offers = []
    for url in urls[:limit]:
        if not is_product_url(url):
            continue
        card = fetch_card(url)
        if card:
            offers.append(card)
    offers.sort(key=lambda x: x['price'])
    return offers


def format_offers(offers, note=''):
    if not offers:
        return 'Цены не подтверждены: карточки не отдали цену.' + (('\n' + note) if note else '')
    lines = ['Подтверждённые цены с карточек:']
    for o in offers:
        lines.append(f"• {o['price']:,} ₽ — {o['title'][:90]}\n  {o['url']}".replace(',', ' '))
    if note:
        lines.append(note)
    return '\n'.join(lines)
