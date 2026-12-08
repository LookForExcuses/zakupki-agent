from __future__ import annotations
import hashlib
import json
import sqlite3
import time
import uuid
import threading
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def month():
    return datetime.now(ZoneInfo('Europe/Moscow')).strftime('%Y-%m')


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(str(path), timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA busy_timeout=30000')
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS purchases(
          id TEXT PRIMARY KEY, version TEXT NOT NULL, data TEXT NOT NULL,
          first_seen REAL NOT NULL, updated REAL NOT NULL, result TEXT, result_version TEXT,
          feedback TEXT, evaluated REAL DEFAULT 0, bucket TEXT NOT NULL DEFAULT 'pending');
        CREATE TABLE IF NOT EXISTS aliases(source TEXT, source_id TEXT, purchase_id TEXT,
          PRIMARY KEY(source,source_id));
        CREATE TABLE IF NOT EXISTS jobs(
          id INTEGER PRIMARY KEY, unique_key TEXT UNIQUE, purchase_id TEXT, version TEXT,
          kind TEXT, priority INTEGER DEFAULT 0, state TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0,
          available REAL DEFAULT 0, lease REAL DEFAULT 0, token TEXT, error TEXT, chat_id TEXT);
        CREATE TABLE IF NOT EXISTS outbox(
          id INTEGER PRIMARY KEY, unique_key TEXT UNIQUE, payload TEXT,
          state TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0,
          available REAL DEFAULT 0, lease REAL DEFAULT 0, token TEXT, message_id INTEGER);
        CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY, result TEXT);
        CREATE TABLE IF NOT EXISTS expenses(
          id TEXT PRIMARY KEY, month TEXT, reserved REAL, cost REAL, usage TEXT, created REAL);
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS health(source TEXT PRIMARY KEY, checked REAL,
          ok INTEGER, detail TEXT);
        CREATE TABLE IF NOT EXISTS decisions(
          purchase_id TEXT, version TEXT, profile_version TEXT, reason TEXT, created REAL,
          PRIMARY KEY(purchase_id,version,profile_version));
        ''')

        job_columns = {r[1] for r in self.db.execute('PRAGMA table_info(jobs)')}
        if 'priority' not in job_columns:
            self.db.execute('ALTER TABLE jobs ADD COLUMN priority INTEGER DEFAULT 0')
        # chat_id появился позже: без миграции INSERT в enqueue падает
        # с OperationalError на уже созданной базе, и бот зацикливается.
        if 'chat_id' not in job_columns:
            self.db.execute('ALTER TABLE jobs ADD COLUMN chat_id TEXT')
        columns = {r[1] for r in self.db.execute('PRAGMA table_info(purchases)')}
        if 'evaluated' not in columns:
            self.db.execute('ALTER TABLE purchases ADD COLUMN evaluated REAL DEFAULT 0')

    @contextmanager
    def transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            self.db.execute('COMMIT')
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    def meta(self, key, default=None):
        row = self.db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self, key, value):
        self.db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, encode(value)))

    def upsert(self, item, profile_version, enqueue=True):
        # Registration + lot identify a procedure across platforms. Without it,
        # retain source identity rather than risk merging unrelated contracts.
        pid = ('eis:' + str(item['reg_number']) + ':' + str(item.get('lot', '0'))
               if item.get('reg_number') else item['source'] + ':' + str(item['source_id']))
        data = dict(item)
        # Расчётный дедлайн ОТС меняется от прохода к проходу. Если включить
        # его в версию, каждая закупка считается «новой» и уведомление
        # отправляется повторно. Оставляем его только как отображаемое поле.
        skip = {'source', 'source_id', 'url', 'query'}
        if data.get('deadline_estimated'):
            skip.add('deadline')
        stable = {k: v for k, v in data.items() if k not in skip}
        version = digest(stable)
        with self.transaction():
            old = self.get(pid)
            self.db.execute('INSERT OR REPLACE INTO aliases VALUES (?,?,?)',
                            (item['source'], str(item['source_id']), pid))
            if not old or old['version'] != version:
                self.db.execute('''INSERT INTO purchases(id,version,data,first_seen,updated)
                  VALUES (?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET version=excluded.version,
                  data=excluded.data,updated=excluded.updated,bucket='pending' ''',
                  (pid, version, encode(data), time.time(), time.time()))
            if enqueue:
                self.enqueue(pid, version, 'analyze', profile_version)
        return pid

    def get(self, pid):
        return self.db.execute('SELECT * FROM purchases WHERE id=?', (pid,)).fetchone()

    def enqueue(self, pid, version, kind, revision='1', chat_id=None):
        # Отменённое задание с тем же ключом должно оживать: иначе очистка
        # очереди навсегда блокирует повторный анализ этой версии закупки.
        self.db.execute("""INSERT INTO jobs(unique_key,purchase_id,version,kind,state,available,attempts,chat_id)
          VALUES (?,?,?,?,'pending',0,0,?)
          ON CONFLICT(unique_key) DO UPDATE SET
            state='pending', available=0, lease=0, token=NULL, error=NULL, attempts=0, chat_id=excluded.chat_id
          WHERE jobs.state='cancelled'""", (f'{pid}:{version}:{kind}:{revision}', pid, version, kind, chat_id))

    def claim(self, table, lease_seconds=1800):
        if table not in ('jobs', 'outbox'):
            raise ValueError(table)
        now, token = time.time(), uuid.uuid4().hex
        ordering = 'priority DESC,id' if table == 'jobs' else 'id'
        with self.transaction():
            row = self.db.execute(f'''SELECT * FROM {table} WHERE
              (state='pending' AND available<=?) OR (state='running' AND lease<?)
              ORDER BY {ordering} LIMIT 1''', (now, now)).fetchone()
            if not row:
                return None
            self.db.execute(f'''UPDATE {table} SET state='running',lease=?,token=?,
              attempts=attempts+1 WHERE id=?''', (now + lease_seconds, token, row['id']))
            return dict(self.db.execute(f'SELECT * FROM {table} WHERE id=?', (row['id'],)).fetchone())

    @contextmanager
    def keep_lease(self, table, row, seconds=3600):
        if table not in ('jobs', 'outbox'):
            raise ValueError(table)
        path = self.db.execute('PRAGMA database_list').fetchone()[2]
        stop = threading.Event()
        def heartbeat():
            conn = sqlite3.connect(path, timeout=30, isolation_level=None)
            try:
                while not stop.wait(30):
                    conn.execute(f"UPDATE {table} SET lease=? WHERE id=? AND token=? AND state='running'",
                                 (time.time() + seconds, row['id'], row['token']))
            finally:
                conn.close()
        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=2)

    def finish(self, table, row):
        self.db.execute(f"UPDATE {table} SET state='done' WHERE id=? AND token=?",
                        (row['id'], row['token']))

    def retry(self, table, row, delay=None, error=''):
        delay = delay if delay is not None else min(3600, 15 * 2 ** min(row['attempts'], 8))
        extra = ',error=?' if table == 'jobs' else ''
        values = [time.time() + delay]
        if table == 'jobs':
            values.append(error[:500])
        values.extend((row['id'], row['token']))
        self.db.execute(f"UPDATE {table} SET state='pending',available=?{extra} WHERE id=? AND token=?", values)

    def send(self, key, payload):
        self.db.execute('INSERT OR IGNORE INTO outbox(unique_key,payload) VALUES (?,?)',
                        (key, encode(payload)))

    def spent(self, billing_month=None):
        return self.db.execute('SELECT COALESCE(SUM(COALESCE(cost,reserved)),0) FROM expenses WHERE month=?',
                               (billing_month or month(),)).fetchone()[0]

    def reserve(self, amount, limit):
        rid = uuid.uuid4().hex
        with self.transaction():
            if amount <= 0:
                return None
            if limit is not None and self.spent() + amount > limit:
                return None
            self.db.execute('INSERT INTO expenses VALUES (?,?,?,?,?,?)',
                            (rid, month(), amount, None, None, time.time()))
        return rid

    def settle(self, rid, cost, usage):
        self.db.execute('UPDATE expenses SET cost=?,usage=? WHERE id=?', (cost, encode(usage), rid))

    def health(self, source, ok, detail):
        self.db.execute('INSERT OR REPLACE INTO health VALUES (?,?,?,?)',
                        (source, time.time(), int(ok), detail[:1000]))
