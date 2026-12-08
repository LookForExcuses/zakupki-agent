"""Веб-панель закупок: лента с анализом и воронкой статусов.

Запуск: `./panel` — поднимает 127.0.0.1:8765 и открывает браузер.
Остановка: Ctrl+C (данные уже в SQLite, ничего не теряется).

Специально без зависимостей: только стандартная библиотека. FastAPI в
проектном venv нет, а PYTHONPATH тянет arm64-пакеты в x86-процесс — панель
не должна от этого зависеть.
"""
from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from .app import NICHE_PATTERNS, PROFILE_HARD_STOP
from .config import load
from .gaps import deadline_of, in_moscow
from .sources import POWER_PATTERN

MSK = ZoneInfo('Europe/Moscow')
STATUSES = ('new', 'deferred', 'pool', 'work', 'submitted', 'won', 'lost', 'skip')
_deep_jobs = {}
_deep_lock = threading.Lock()
_collect_lock = threading.Lock()
_collect_proc = None
_collect_started = 0.0
ROOT = Path(__file__).resolve().parent.parent
_stats_cache = {'ts': 0.0, 'data': None}


def collect_state():
    global _collect_proc
    with _collect_lock:
        proc = _collect_proc
        if proc is None:
            path = Path(load()['data_dir']) / 'logs' / 'panel-collect.json'
            if path.exists():
                try:
                    data = json.loads(path.read_text(encoding='utf-8'))
                    os.kill(int(data['pid']), 0)
                    return {'state': 'running', 'started': data.get('started', 0)}
                except (OSError, ValueError, KeyError, json.JSONDecodeError):
                    path.unlink(missing_ok=True)
            return {'state': 'idle'}
        code = proc.poll()
        if code is None:
            return {'state': 'running', 'started': _collect_started}
        _collect_proc = None
        (Path(load()['data_dir']) / 'logs' / 'panel-collect.json').unlink(missing_ok=True)
        return {'state': 'done' if code == 0 else 'error', 'code': code,
                'started': _collect_started}


def _collect_watchdog(proc, seconds):
    try:
        proc.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def start_collect():
    global _collect_proc, _collect_started
    with _collect_lock:
        if _collect_proc is not None and _collect_proc.poll() is None:
            return False
        cfg = load()
        log_dir = Path(cfg['data_dir']) / 'logs'
        log_dir.mkdir(parents=True, exist_ok=True)
        log = open(log_dir / 'panel-collect.log', 'ab')
        _collect_proc = subprocess.Popen(
            [sys.executable, '-u', '-m', 'zakupki', 'collect'],
            cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT,
            env=os.environ.copy(), start_new_session=True)
        _collect_started = time.time()
        timeout = int(cfg.get('collection', {}).get('panel_timeout_seconds', 900))
        threading.Thread(target=_collect_watchdog, args=(_collect_proc, timeout),
                         daemon=True).start()
        (log_dir / 'panel-collect.json').write_text(
            json.dumps({'pid': _collect_proc.pid, 'started': _collect_started}),
            encoding='utf-8')
        return True


def _connect():
    cfg = load()
    db = sqlite3.connect(Path(cfg['data_dir']) / 'monitor.sqlite3', timeout=10)
    db.row_factory = sqlite3.Row
    # id закупки — строка (digest), поэтому status хранит TEXT, не INTEGER.
    exists = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='panel_status'").fetchone()
    if exists:
        col = db.execute('PRAGMA table_info(panel_status)').fetchall()
        kind = next((c['type'] for c in col if c['name'] == 'purchase_id'), '')
        if 'INT' in (kind or '').upper():
            db.execute('ALTER TABLE panel_status RENAME TO panel_status_old')
            exists = None
    if not exists:
        db.execute('''CREATE TABLE panel_status(
                        purchase_id TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        updated REAL NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS panel_margin(
                    purchase_id TEXT PRIMARY KEY,
                    margin_percent REAL,
                    updated REAL NOT NULL)''')
    db.commit()
    return db


def _price(item):
    try:
        return float(item.get('price')) if item.get('price') else 0.0
    except (TypeError, ValueError):
        return 0.0


def _matches_niche(item, slug):
    if not slug or slug == 'all':
        return True
    if slug == 'power':
        return bool(POWER_PATTERN.search(item.get('name') or ''))
    pattern = NICHE_PATTERNS.get(slug)
    return bool(pattern and pattern.search(item.get('name') or ''))


EXIT_NICHES = ('cctv', 'skud', 'power', 'hardware', 'gadgets')
REGION_WORDS = ('москв', 'московск', 'подмосков', 'московская')


def region_label(item):
    """Регион для карточки: поле, иначе поиск по заказчику и названию."""
    raw = item.get('region')
    if isinstance(raw, list):
        raw = ' '.join(str(x) for x in raw)
    raw = (raw or '').strip()
    if raw and raw.lower() not in ('none', 'null', '?', 'неизвестно'):
        return raw[:60]
    blob = ' '.join(str(item.get(k) or '') for k in ('customer', 'name', 'url')).lower()
    for word in REGION_WORDS:
        if word in blob:
            return 'Москва/МО'
    return 'регион не указан'


def fact_lines(result, limit=3):
    """Факты анализа приходят объектами {field, value, quote}."""
    skip_fields = ('deadline', 'volume', 'price', 'cost', 'amount', 'срок', 'дата')
    lines, seen = [], set()
    for fact in (result.get('facts') or []):
        if len(lines) >= limit:
            break
        if isinstance(fact, dict):
            text = fact.get('value') or fact.get('quote') or ''
            field = fact.get('field') or ''
            text = str(text).strip()
            if field and field.lower() in skip_fields:
                continue
            if not text or text.lower().startswith(('описание работ не предоставлено',
                                                    'не указано', 'нет данных')):
                continue
            if text in seen:
                continue
            seen.add(text)
            lines.append(f'{field}: {text}'[:300] if field else text[:300])
        elif str(fact).strip() and str(fact) not in seen:
            seen.add(str(fact))
            lines.append(str(fact)[:300])
    return lines


def realistic_rank(amount):
    """1 — рабочий диапазон, 2 — слишком мелко, 3 — слишком крупно/неизвестно."""
    if 100_000 <= amount <= 5_000_000:
        return 1
    if 0 < amount < 100_000:
        return 2
    return 3


def load_items(niche='all', status='all', days=None, query=None, limit=150, region='all', offset=0):
    db = _connect()
    try:
        status_map = {r['purchase_id']: r['status'] for r in db.execute('SELECT * FROM panel_status')}
        margin_map = {r['purchase_id']: r['margin_percent'] for r in db.execute('SELECT * FROM panel_margin')}
        now = datetime.now(MSK)
        out = []
        for row in db.execute('SELECT id, data, result, result_version, version, first_seen FROM purchases ORDER BY id DESC'):
            item = json.loads(row['data'])
            name = item.get('name') or ''
            if PROFILE_HARD_STOP.search(name) or not _matches_niche(item, niche):
                continue
            if query and query.lower() not in name.lower():
                continue
            dl = deadline_of(item)
            # Просроченные не показываем в ленте: подать по ним уже нельзя.
            # Но портфель и архив статусов не должны исчезать после дедлайна.
            keep_expired = status in ('portfolio', 'pool', 'work', 'won', 'submitted', 'lost')
            if not dl or (dl <= now and not keep_expired):
                continue
            if days and dl > now + timedelta(days=days):
                continue
            moscow = in_moscow(item)
            # Выездные направления — только Москва и область.
            if niche in EXIT_NICHES and not moscow:
                continue
            # Ручной переключатель «только Москва/МО» для всех ниш.
            if region == 'moscow' and not moscow:
                continue
            result = (json.loads(row['result'])
                      if row['result'] and row['result_version'] == row['version'] else {})
            relevance = result.get('relevance') or ('none' if not result else 'unknown')
            if relevance == 'irrelevant':
                continue
            st = status_map.get(row['id'], 'new')
            if status and status != 'all':
                if status == 'portfolio':
                    if st not in ('pool', 'work', 'won'):
                        continue
                elif st != status:
                    continue
            elif st == 'skip':
                # «Пропустить» убирает лот из ленты, но он остаётся в базе
                # и доступен через фильтр статуса.
                continue
            contract = (result.get('contract') or {}).get('amount_rub')
            customer = item.get('customer')
            if isinstance(customer, list):
                customer = ' '.join(str(x) for x in customer)
            out.append({
                'id': row['id'],
                'name': name[:220],
                'price': _price(item),
                'amount': contract or _price(item),
                'customer': (customer or '')[:120],
                'region': region_label(item),
                'deadline': item.get('deadline') or '',
                'deadline_ts': dl.timestamp() if dl else None,
                'url': item.get('url') or '',
                'source': item.get('source') or '',
                'relevance': relevance,
                'score': result.get('score') or 0,
                'effort_days': result.get('effort_days'),
                'moscow': moscow,
                'status': st,
                'first_seen': row['first_seen'],
                'published_at': item.get('published_at') or item.get('publish_date') or '',
                'margin_percent': margin_map.get(row['id']),
                'net_profit': (round((contract or _price(item)) * margin_map[row['id']] / 100)
                               if margin_map.get(row['id']) is not None and (contract or _price(item)) else None),
                'facts': fact_lines(result, 3),
                'summary': result.get('summary') or '',
                'unknowns': (result.get('unknowns') or [])[:3],
            })
        # Сначала реалистичные суммы, затем оценка: иначе лента начинается
        # с контрактов на сотни миллионов, которые один человек не возьмёт.
        out.sort(key=lambda x: (realistic_rank(x['amount'] or 0),
                                -(x['score'] or 0), -(x['amount'] or 0)))
        return out[offset:offset + limit]
    finally:
        db.close()


def _amount(item, result):
    contract = (result.get('contract') or {}).get('amount_rub')
    return float(contract or _price(item) or 0)


def stats(force=False):
    if not force and _stats_cache['data'] is not None and time.time() - _stats_cache['ts'] < 5:
        return _stats_cache['data']
    db = _connect()
    try:
        counts = {s: 0 for s in STATUSES}
        for row in db.execute('SELECT status, COUNT(*) c FROM panel_status GROUP BY status'):
            if row['status'] in counts:
                counts[row['status']] = row['c']
        margins = {r['purchase_id']: r['margin_percent'] for r in db.execute('SELECT * FROM panel_margin')}
        status_rows = {r['purchase_id']: r for r in db.execute('SELECT * FROM panel_status')}
        total = db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0]
        now = datetime.now(MSK)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        active = relevant = review = 0
        collected_today = analyzed_today = relevant_today = review_today = 0
        portfolio_count = 0
        contracts_sum = net_profit = 0.0
        without_margin = 0
        today_selected = today_sum = 0.0
        by_source = {}
        by_niche = {slug: 0 for slug in NICHE_PATTERNS}
        hist_collected = [0] * 7
        hist_analyzed = [0] * 7
        hist_relevant = [0] * 7
        hist_selected = [0] * 7
        hist_sum = [0.0] * 7
        week_start = today_start - 6 * 86400
        for row in db.execute('SELECT id, data, result, result_version, version, first_seen, evaluated FROM purchases'):
            item = json.loads(row['data'])
            name = item.get('name') or ''
            if PROFILE_HARD_STOP.search(name):
                continue
            result = (json.loads(row['result'])
                      if row['result'] and row['result_version'] == row['version'] else {})
            rel = result.get('relevance')
            if rel == 'irrelevant':
                continue
            status = status_rows.get(row['id'])
            st = status['status'] if status else 'new'
            if st in ('pool', 'work', 'won'):
                amount = _amount(item, result)
                portfolio_count += 1
                contracts_sum += amount
                margin = margins.get(row['id'])
                if margin is None:
                    without_margin += 1
                else:
                    net_profit += amount * margin / 100
                if status and status['updated'] >= today_start:
                    today_selected += 1
                    today_sum += amount
                if status and status['updated'] >= week_start:
                    idx = int((today_start - status['updated']) // 86400)
                    if 0 <= idx < 7:
                        hist_selected[idx] += 1
                        hist_sum[idx] += amount
            dl = deadline_of(item)
            if not dl or dl <= now:
                continue
            active += 1
            source = item.get('source') or 'неизвестно'
            by_source[source] = by_source.get(source, 0) + 1
            for slug, pattern in NICHE_PATTERNS.items():
                if pattern.search(name):
                    by_niche[slug] = by_niche.get(slug, 0) + 1
            if rel == 'relevant':
                relevant += 1
            elif rel == 'review':
                review += 1
            if row['first_seen'] and row['first_seen'] >= week_start:
                idx = int((today_start - row['first_seen']) // 86400)
                if 0 <= idx < 7:
                    hist_collected[idx] += 1
            if row['evaluated'] and row['evaluated'] >= week_start:
                idx = int((today_start - row['evaluated']) // 86400)
                if 0 <= idx < 7:
                    hist_analyzed[idx] += 1
                    if rel == 'relevant':
                        hist_relevant[idx] += 1
            if row['first_seen'] and row['first_seen'] >= today_start:
                collected_today += 1
            if row['evaluated'] and row['evaluated'] >= today_start:
                analyzed_today += 1
                if rel == 'relevant':
                    relevant_today += 1
                elif rel == 'review':
                    review_today += 1
        result = {
            'statuses': counts,
            'purchases': total,
            'active': active,
            'relevant': relevant,
            'review': review,
            'portfolio': {'count': portfolio_count, 'contracts_sum': round(contracts_sum),
                          'net_profit': round(net_profit), 'without_margin': without_margin,
                          'target': 6_000_000},
            'today': {'collected': collected_today, 'analyzed': analyzed_today,
                      'relevant': relevant_today, 'review': review_today,
                      'selected': int(today_selected), 'contracts_sum': round(today_sum)},
            'by_source': by_source,
            'by_niche': by_niche,
            'history': [{'date': datetime.fromtimestamp(today_start - i * 86400, MSK).strftime('%d.%m'),
                         'collected': hist_collected[i], 'analyzed': hist_analyzed[i],
                         'relevant': hist_relevant[i], 'selected': hist_selected[i],
                         'contracts_sum': round(hist_sum[i])}
                        for i in range(6, -1, -1)],
        }
        _stats_cache.update(ts=time.time(), data=result)
        return result
    finally:
        db.close()


def set_margin(purchase_id, margin_percent):
    if margin_percent is None:
        margin_percent = None
    elif not 0 <= float(margin_percent) <= 100:
        raise ValueError('margin must be 0..100')
    db = _connect()
    try:
        if margin_percent is None:
            db.execute('DELETE FROM panel_margin WHERE purchase_id=?', (str(purchase_id),))
        else:
            db.execute('INSERT INTO panel_margin(purchase_id, margin_percent, updated) VALUES(?,?,?) '
                       'ON CONFLICT(purchase_id) DO UPDATE SET margin_percent=excluded.margin_percent, '
                       'updated=excluded.updated',
                       (str(purchase_id), float(margin_percent), time.time()))
        db.commit()
        _stats_cache['data'] = None
        return True
    finally:
        db.close()


def export_crm():
    """Выгружает портфель в JSON/CSV для CRM. Не пишет в чужую базу."""
    cfg = load()
    items = load_items(status='portfolio', limit=100000)
    out_dir = Path(cfg['data_dir']) / 'crm'
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(MSK).strftime('%Y%m%d-%H%M')
    rows = []
    for item in items:
        rows.append({
            'external_id': item['id'], 'title': item['name'], 'customer': item['customer'],
            'amount_rub': item['amount'], 'deadline': item['deadline'], 'url': item['url'],
            'source': item['source'], 'relevance': item['relevance'], 'score': item['score'],
            'effort_days': item['effort_days'], 'margin_percent': item['margin_percent'],
            'net_profit_rub': item['net_profit'], 'status': item['status'],
            'first_seen': item['first_seen'], 'published_at': item['published_at'],
            'summary': item['summary'], 'unknowns': item['unknowns'],
        })
    json_path = out_dir / f'zakupki-{stamp}.json'
    json_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf-8')
    csv_path = out_dir / f'zakupki-{stamp}.csv'
    import csv
    with csv_path.open('w', encoding='utf-8-sig', newline='') as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ['external_id'])
        writer.writeheader()
        writer.writerows(rows)
    return {'count': len(rows), 'json': str(json_path), 'csv': str(csv_path)}


def set_status(purchase_id, status):
    if status not in STATUSES:
        raise ValueError('unknown status')
    db = _connect()
    try:
        db.execute('INSERT INTO panel_status(purchase_id, status, updated) VALUES(?,?,?) '
                   'ON CONFLICT(purchase_id) DO UPDATE SET status=excluded.status, updated=excluded.updated',
                   (str(purchase_id), status, time.time()))
        db.commit()
        _stats_cache['data'] = None
        return True
    finally:
        db.close()


PAGE = (Path(__file__).resolve().parent.parent / 'panel_page.html').read_text(encoding='utf-8')


class Handler(BaseHTTPRequestHandler):
    server_version = 'zakupki-panel'

    def log_message(self, format, *args):
        pass

    def _send(self, code, body, ctype='application/json; charset=utf-8'):
        data = body.encode('utf-8') if isinstance(body, str) else body
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ('/', '/index.html'):
            return self._send(200, PAGE, 'text/html; charset=utf-8')
        if parsed.path == '/api/items':
            qs = parse_qs(parsed.query)
            days = qs.get('days', [None])[0]
            limit = qs.get('limit', ['150'])[0]
            offset = qs.get('offset', ['0'])[0]
            try:
                days = int(days) if days else None
                limit = min(int(limit), 300)
                offset = max(int(offset), 0)
            except ValueError:
                days, limit, offset = None, 150, 0
            items = load_items(qs.get('niche', ['all'])[0], qs.get('status', ['all'])[0],
                               days, qs.get('q', [None])[0], limit,
                               qs.get('region', ['all'])[0], offset)
            data = stats()
            return self._send(200, json.dumps({'items': items, 'count': len(items),
                                               'offset': offset, 'stats': data},
                                              ensure_ascii=False))
        if parsed.path == '/api/stats':
            return self._send(200, json.dumps(stats(), ensure_ascii=False))
        if parsed.path == '/api/collect':
            return self._send(200, json.dumps(collect_state(), ensure_ascii=False))
        if parsed.path == '/api/deep':
            pid = (parse_qs(parsed.query).get('id') or [''])[0]
            if not pid:
                return self._send(400, json.dumps({'error': 'id required'}))
            with _deep_lock:
                job = _deep_jobs.get(pid)
            if job and job.get('state') == 'running':
                return self._send(200, json.dumps({'state': 'running'}))
            from .deep import last_result
            try:
                saved = last_result(pid, load())
            except Exception as exc:
                return self._send(200, json.dumps({'state': 'error',
                                                   'error': f'{type(exc).__name__}: {exc}'},
                                                  ensure_ascii=False))
            if saved:
                payload = {'state': 'done', 'data': saved['data'], 'model': saved['model'],
                           'cost': 0.0, 'cached': True}
                return self._send(200, json.dumps(payload, ensure_ascii=False))
            if job and job.get('state') == 'error':
                return self._send(200, json.dumps({'state': 'error', 'error': job.get('error')},
                                                  ensure_ascii=False))
            return self._send(200, json.dumps({'state': 'none'}))
        return self._send(404, json.dumps({'error': 'not found'}))

    def do_POST(self):
        if urlparse(self.path).path == '/api/deep':
            try:
                length = int(self.headers.get('Content-Length') or 0)
                payload = json.loads(self.rfile.read(length) or b'{}')
                pid = str(payload['id'])
            except (KeyError, ValueError, json.JSONDecodeError) as exc:
                return self._send(400, json.dumps({'error': str(exc)}))
            with _deep_lock:
                if _deep_jobs.get(pid, {}).get('state') == 'running':
                    return self._send(200, json.dumps({'state': 'running'}))
                _deep_jobs[pid] = {'state': 'running', 'started': time.time()}

            def worker():
                from .deep import run_deep
                try:
                    result = run_deep(pid)
                    with _deep_lock:
                        _deep_jobs[pid] = {'state': 'done', 'result': result}
                except Exception as exc:
                    with _deep_lock:
                        _deep_jobs[pid] = {'state': 'error',
                                           'error': f'{type(exc).__name__}: {exc}'}

            threading.Thread(target=worker, daemon=True).start()
            return self._send(200, json.dumps({'state': 'running'}))

        if urlparse(self.path).path == '/api/crm/export':
            try:
                return self._send(200, json.dumps(export_crm(), ensure_ascii=False))
            except Exception as exc:
                return self._send(500, json.dumps({'error': f'{type(exc).__name__}: {exc}'},
                                                  ensure_ascii=False))
        if urlparse(self.path).path == '/api/collect':
            started = start_collect()
            return self._send(200, json.dumps({'started': started, **collect_state()},
                                              ensure_ascii=False))
        if urlparse(self.path).path == '/api/margin':
            try:
                length = int(self.headers.get('Content-Length') or 0)
                payload = json.loads(self.rfile.read(length) or b'{}')
                set_margin(payload['id'], payload.get('margin_percent'))
                return self._send(200, json.dumps({'ok': True}))
            except (KeyError, ValueError, json.JSONDecodeError, sqlite3.Error) as exc:
                return self._send(400, json.dumps({'error': f'{type(exc).__name__}: {exc}'},
                                                  ensure_ascii=False))
        if urlparse(self.path).path != '/api/status':
            return self._send(404, json.dumps({'error': 'not found'}))
        try:
            length = int(self.headers.get('Content-Length') or 0)
            payload = json.loads(self.rfile.read(length) or b'{}')
            set_status(payload['id'], payload['status'])
            return self._send(200, json.dumps({'ok': True}))
        except (KeyError, ValueError, json.JSONDecodeError, sqlite3.Error) as exc:
            return self._send(400, json.dumps({'error': f'{type(exc).__name__}: {exc}'},
                                              ensure_ascii=False))


def serve(host='127.0.0.1', port=8765, open_browser=True):
    import webbrowser
    httpd = ThreadingHTTPServer((host, port), Handler)
    url = f'http://{host}:{port}'
    print(f'Панель: {url} — остановить Ctrl+C')
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print('\nОстановлено. Данные сохранены в SQLite.')
    finally:
        httpd.server_close()
