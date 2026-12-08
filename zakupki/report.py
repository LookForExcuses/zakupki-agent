from __future__ import annotations
import json
import statistics
import time
from collections import defaultdict


def build_report(cfg, store, days):
    groups = defaultdict(list)
    unknown = 0
    for row in store.db.execute('SELECT * FROM purchases WHERE updated>=?', (time.time()-days*86400,)):
        if row['bucket'] not in ('relevant', 'review'):
            unknown += 1
            continue
        item = json.loads(row['data'])
        result = json.loads(row['result']) if row['result'] else {}
        if result.get('execution') == 'contractor':
            kind = 'Проекты с подрядчиком'
        elif any('поставк' in f['value'].lower() for f in result.get('facts', []) if f['field'] == 'work'):
            kind = 'Поставки'
        elif any(f['field'] == 'duration' for f in result.get('facts', [])):
            kind = 'Услуги с указанной длительностью (длительность нужно сравнить)'
        else:
            kind = 'Услуги без подтверждённой длительности'
        if isinstance(item.get('price'), (int, float)) and item['price'] > 0:
            groups[kind].append(item['price'])
    lines = [f'# Отчёт за {days} дней', '',
             'Выборка ограничена подключёнными источниками и успешными проходами. НМЦ не равна прибыли.', '',
             '| Категория | Количество цен | Минимум | Медиана | Максимум |',
             '|---|---:|---:|---:|---:|']
    for name, prices in groups.items():
        lines.append(f'| {name} | {len(prices)} | {min(prices):,.0f} | {statistics.median(prices):,.0f} | {max(prices):,.0f} |')
    lines.extend(['', f'Неоценённых или нерелевантных записей: {unknown}.',
                  f'API: расходы и консервативные резервы ${store.spent():.4f}.',
                  'Рекомендуемый прибыльный диапазон пока неизвестен: нужны трудозатраты, себестоимость, условия оплаты и капитал.',
                  'Выручку длительного контракта нельзя сравнивать с ценой разовой работы без длительности и объёма.'])
    return '\n'.join(lines)


def evaluate(path):
    if path is None:
        raise ValueError('Нужен --file с JSON вручную размеченной выборки')
    rows = json.loads(path.read_text())
    if len(rows) < 100:
        raise ValueError('Для приёмки требуется минимум 100 вручную размеченных примеров')
    positives = [r for r in rows if r['expected_relevant'] is True]
    if not positives:
        raise ValueError('В выборке нет релевантных примеров')
    if any(r.get('predicted') not in ('relevant', 'review', 'irrelevant', 'not_found') for r in rows):
        raise ValueError('Invalid prediction')
    # Review candidates count as discovered, not approved for participation.
    tp = sum(r['predicted'] in ('relevant','review') for r in positives)
    recall = tp / len(positives)
    return {'examples': len(rows), 'positives': len(positives), 'discovered_positives': tp,
            'recall': recall, 'passed': recall >= .95,
            'false_negatives': [r.get('id') for r in positives if r['predicted'] in ('irrelevant','not_found')]}
