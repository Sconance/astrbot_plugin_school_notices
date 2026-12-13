"""Transactional state, with lossless import of the previous state.json format."""
import json
import sqlite3
import time
from pathlib import Path

# 状态结构版本：1=JSON 迁移期，2=SQLite + schema_version 校验（1.6.0）。
SCHEMA_VERSION = 2
# Sent fingerprints are only delivery deduplication records. Keeping 180 days
# bounds SQLite growth while article history remains retained indefinitely.
SENT_RETENTION_SECONDS = 180 * 24 * 60 * 60


class StateStore:
    def __init__(self, legacy_path):
        self.legacy = Path(legacy_path)
        self.path = self.legacy.with_suffix('.sqlite3')
        self._history = {}
        self._sent = set()

    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=15)
        try:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=FULL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS history(source TEXT, url TEXT, PRIMARY KEY(source,url));
                CREATE TABLE IF NOT EXISTS sent(id TEXT PRIMARY KEY, timestamp REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS snapshot(id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL);
            ''')
        except BaseException:
            db.close()
            raise
        return db

    @staticmethod
    def validate(state):
        if not isinstance(state, dict):
            raise ValueError('状态文件格式错误')
        version = state.get('schema_version', 1)
        if isinstance(version, bool) or not isinstance(version, int) or not 0 <= version <= 1000:
            raise ValueError('状态版本号格式错误')
        for key in ('sources', 'pending', 'sent'):
            state.setdefault(key, {})
            if not isinstance(state[key], dict):
                raise ValueError(f'状态字段{key}格式错误')
        for urls in state['sources'].values():
            if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
                raise ValueError('文章历史格式错误')
        for delivery, timestamp in state['sent'].items():
            if not isinstance(delivery, str) or isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
                raise ValueError('发送指纹格式错误')
        for item in state['pending'].values():
            if not isinstance(item, dict) or not isinstance(item.get('article'), dict) or not isinstance(item.get('target'), str):
                raise ValueError('待发任务格式错误')
        return state

    @staticmethod
    def _prune_sent_records(state, now=None):
        cutoff = (time.time() if now is None else now) - SENT_RETENTION_SECONDS
        state['sent'] = {
            delivery: timestamp
            for delivery, timestamp in state['sent'].items()
            if timestamp >= cutoff
        }
        return state

    def load(self):
        db = self.connect()
        try:
            row = db.execute('SELECT data FROM snapshot WHERE id=1').fetchone()
            if row:
                state = json.loads(row[0])
                state['sources'] = {key: [] for key in state.pop('_source_keys', [])}
                for source, url in db.execute('SELECT source,url FROM history ORDER BY source,url'):
                    state['sources'].setdefault(source, []).append(url)
                state['sent'] = dict(db.execute('SELECT id,timestamp FROM sent'))
                cutoff = time.time() - SENT_RETENTION_SECONDS
                db.execute('DELETE FROM sent WHERE timestamp<?', (cutoff,))
                state = self._prune_sent_records(state)
                self._history = {key: set(urls) for key, urls in state['sources'].items()}
                self._sent = set(state['sent'])
                return self.validate(state)
        finally:
            db.close()
        # Preserve the old file intact as a rollback artifact. Import is committed
        # before the caller can fetch articles or send any messages.
        state = self.validate(json.loads(self.legacy.read_text('utf-8-sig')) if self.legacy.exists()
                              else {'sources': {}, 'pending': {}, 'sent': {}})
        self.save(state)
        return state

    def save(self, state):
        self.validate(state)
        state = self._prune_sent_records(state)
        cutoff = time.time() - SENT_RETENTION_SECONDS
        snapshot = {k: v for k, v in state.items() if k not in ('sources', 'sent')}
        snapshot['_source_keys'] = list(state['sources'])
        encoded = json.dumps(snapshot, ensure_ascii=False, allow_nan=False)
        db = self.connect()
        try:
            with db:
                db.execute('DELETE FROM sent WHERE timestamp<?', (cutoff,))
                db.executemany('INSERT OR IGNORE INTO history VALUES (?,?)',
                    ((source, url) for source, urls in state['sources'].items() for url in set(urls) - self._history.get(source, set())))
                for source in set(self._history) - set(state['sources']):
                    db.execute('DELETE FROM history WHERE source=?', (source,))
                db.executemany('INSERT INTO sent VALUES (?,?) ON CONFLICT(id) DO NOTHING', ((key, stamp) for key, stamp in state['sent'].items() if key not in self._sent))
                db.execute('INSERT OR REPLACE INTO snapshot VALUES (1,?)', (encoded,))
            self._history = {key: set(urls) for key, urls in state['sources'].items()}
            self._sent = set(state['sent'])
        finally:
            db.close()

    def export(self, destination):
        """Explicit portable backup; regular operation uses SQLite transactions."""
        import os
        destination = Path(destination)
        temporary = destination.with_suffix(destination.suffix + '.tmp')
        with temporary.open('w', encoding='utf-8') as stream:
            json.dump(self.load(), stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(destination)
