"""Глубокий разбор закупки по документам («пакет контракта»).

Отвечает на вопросы, которых нет в быстром анализе: где выполняются работы,
что нужно иметь для допуска, какие обеспечения, какие документы потребует
приёмка, гарантии и схема закупки, риски и чек-лист до подачи.

Модель — сильная и дешёвая на длинном контексте (Gemini 2.5 Pro):
измерено $0,04 за документ 143 тыс. знаков.

Результат кэшируется в таблице deep_analysis по (purchase_id, hash текста),
поэтому повторный разбор того же документа не оплачивается.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import urllib.request
from pathlib import Path

MODEL = 'google/gemini-2.5-pro'
# Цены OpenRouter за 1M токенов; используются для расчёта, если API не вернул cost.
PRICES = {
    'google/gemini-2.5-pro': (1.25, 10.0),
    'anthropic/claude-sonnet-4.5': (3.0, 15.0),
    'deepseek/deepseek-v4-flash': (0.25, 1.0),
}
MAX_CHARS = 120_000

PROMPT = """Ты аналитик государственных закупок. Ниже документы закупки.
Верни СТРОГО JSON без пояснений и без markdown:
{
 "place_of_work": "у себя | у заказчика | гибрид | неизвестно",
 "place_quote": "цитата из документа, подтверждающая место",
 "remote_ok": true или false,
 "must_have": ["лицензии, допуски, требования к исполнителю"],
 "security": {"application": "сумма/процент или нет", "contract": "сумма/процент или нет", "warranty": "сумма/процент или нет"},
 "acceptance_docs": ["что нужно для приёмки: накладные, сертификаты, талоны, УКЭП"],
 "guarantees": "срок и условия гарантии, кто меняет брак",
 "scheme": "как оформляется закупка и оплата: аванс, срок, на чьё имя документы",
 "risks": ["штрафы, неустойки, жёсткие сроки, барьеры"],
 "checklist": ["что сделать до подачи, 5-10 пунктов"]
}
Правила:
- каждый факт бери из документа; если нет — пиши "неизвестно";
- не выдумывай суммы, проценты и требования;
- если документы обрывочные, отметь это в risks.

ДОКУМЕНТЫ:
"""


def _db(cfg):
    db = sqlite3.connect(Path(cfg['data_dir']) / 'monitor.sqlite3', timeout=15)
    db.row_factory = sqlite3.Row
    db.execute('''CREATE TABLE IF NOT EXISTS deep_analysis(
                    purchase_id TEXT NOT NULL,
                    doc_hash TEXT NOT NULL,
                    model TEXT NOT NULL,
                    data TEXT NOT NULL,
                    cost REAL NOT NULL,
                    tokens INTEGER NOT NULL,
                    created REAL NOT NULL,
                    PRIMARY KEY (purchase_id, doc_hash))''')
    db.commit()
    return db


def _key(cfg):
    key = os.environ.get('OPENROUTER_API_KEY') or ''
    if not key:
        raise RuntimeError('OPENROUTER_API_KEY не задан')
    return key


def _post(url, payload, key, timeout=300):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def analyze_text(text, cfg, model=MODEL):
    """Разбор текста документов. Возвращает (dict, meta)."""
    if not text or len(text.strip()) < 200:
        raise ValueError('слишком мало текста документов')
    key = _key(cfg)
    base = (cfg['ai'].get('base_url') or 'https://openrouter.ai/api/v1').rstrip('/')
    payload = {
        'model': model,
        'temperature': 0,
        'max_tokens': 3000,
        'messages': [{'role': 'user', 'content': PROMPT + text[:MAX_CHARS]}],
    }
    started = time.time()
    data = _post(base + '/chat/completions', payload, key, timeout=int(cfg['ai'].get('timeout_seconds', 300)))
    usage = data.get('usage') or {}
    prompt_tokens = int(usage.get('prompt_tokens') or 0)
    completion_tokens = int(usage.get('completion_tokens') or 0)
    cost = usage.get('cost')
    if cost is None:
        price_in, price_out = PRICES.get(model, (1.25, 10.0))
        cost = prompt_tokens * price_in / 1e6 + completion_tokens * price_out / 1e6
    content = (data.get('choices') or [{}])[0].get('message', {}).get('content') or ''
    parsed = _parse_json(content)
    meta = {
        'model': data.get('model') or model,
        'prompt_tokens': prompt_tokens,
        'completion_tokens': completion_tokens,
        'cost': float(cost),
        'seconds': round(time.time() - started, 1),
    }
    return parsed, meta


def _parse_json(content):
    text = content.strip()
    if text.startswith('```'):
        text = text.split('```')[1] if '```' in text[3:] else text
        text = text.lstrip('json').strip()
    start, end = text.find('{'), text.rfind('}')
    if start < 0 or end <= start:
        return {'raw': content[:2000], 'parse_error': 'модель вернула не JSON'}
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {'raw': text[:2000], 'parse_error': 'JSON не разобрался'}


def document_text(item, cfg):
    """Текст карточки и приложений через существующий сборщик документов."""
    from .sources import BrowserSources

    source = BrowserSources(cfg)
    with source:
        fragments, warnings = source.enrich(item, with_documents=True, with_card=True)
    parts = []
    for frag in fragments:
        body = (frag.get('text') or '').strip()
        if body:
            parts.append(f"[{frag.get('source')}]\n{body}")
    return '\n\n'.join(parts), warnings


def run_deep(purchase_id, cfg=None, store=None, item=None, model=MODEL):
    """Полный разбор: документы → модель → кэш. Возвращает результат."""
    from .app import open_store
    from .config import load as load_cfg

    cfg = cfg or load_cfg()
    store = store or open_store(cfg)
    if item is None:
        row = store.db.execute('SELECT data FROM purchases WHERE id=?', (str(purchase_id),)).fetchone()
        if not row:
            raise KeyError('закупка не найдена')
        item = json.loads(row['data'])

    text, warnings = document_text(item, cfg)
    digest = hashlib.sha256(text.encode('utf-8', 'ignore')).hexdigest()[:16]
    db = _db(cfg)
    try:
        cached = db.execute('SELECT * FROM deep_analysis WHERE purchase_id=? AND doc_hash=?',
                            (str(purchase_id), digest)).fetchone()
        if cached:
            return {'data': json.loads(cached['data']), 'cost': 0.0,
                    'cached': True, 'warnings': warnings,
                    'model': cached['model'], 'tokens': cached['tokens']}
        parsed, meta = analyze_text(text, cfg, model=model)
        db.execute('INSERT OR REPLACE INTO deep_analysis VALUES(?,?,?,?,?,?,?)',
                   (str(purchase_id), digest, meta['model'], json.dumps(parsed, ensure_ascii=False),
                    meta['cost'], meta['prompt_tokens'] + meta['completion_tokens'], time.time()))
        db.commit()
        return {'data': parsed, 'cost': meta['cost'], 'cached': False, 'warnings': warnings,
                'model': meta['model'], 'tokens': meta['prompt_tokens'] + meta['completion_tokens'],
                'seconds': meta['seconds']}
    finally:
        db.close()


def last_result(purchase_id, cfg):
    db = _db(cfg)
    try:
        row = db.execute('SELECT * FROM deep_analysis WHERE purchase_id=? ORDER BY created DESC LIMIT 1',
                         (str(purchase_id),)).fetchone()
        if not row:
            return None
        return {'data': json.loads(row['data']), 'model': row['model'],
                'cost': row['cost'], 'created': row['created']}
    finally:
        db.close()
