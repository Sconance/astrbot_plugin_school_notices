"""Transactional state migrated from the previous state.json format."""
import json
import math
import sqlite3
import time
from pathlib import Path

from .publication import is_recent_publication, normalize_publication_date, retention_cutoff

# 状态结构版本：4=保留发布时间精度，并拒绝写入更高版本状态。
SCHEMA_VERSION = 4


class StateStore:
    def __init__(self, legacy_path):
        self.legacy = Path(legacy_path)
        self.path = self.legacy.with_suffix('.sqlite3')
        self._sources = set()
        self._history = None
        self._schema_ready = False

    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=15)
        try:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=FULL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS history(source TEXT, url TEXT, PRIMARY KEY(source,url));
                CREATE TABLE IF NOT EXISTS article_versions(
                    source TEXT NOT NULL, url TEXT NOT NULL, published_at TEXT NOT NULL,
                    PRIMARY KEY(source,url,published_at));
                CREATE TABLE IF NOT EXISTS sent(id TEXT PRIMARY KEY, timestamp REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS snapshot(id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL);
            ''')
            self._schema_ready = True
        except BaseException:
            db.close()
            raise
        return db

    def read_connect(self):
        if not self._schema_ready:
            db = self.connect()
            db.close()
        return sqlite3.connect(self.path, timeout=15)

    @staticmethod
    def validate(state):
        if not isinstance(state, dict):
            raise ValueError('状态文件格式错误')
        version = state.get('schema_version', 1)
        if isinstance(version, bool) or not isinstance(version, int) or version < 0:
            raise ValueError('状态版本号格式错误')
        if version > SCHEMA_VERSION:
            raise ValueError(f'状态版本{version}高于当前支持版本{SCHEMA_VERSION}，已停止加载以保护数据')
        for key in ('sources', 'pending', 'sent'):
            state.setdefault(key, {})
            if not isinstance(state[key], dict):
                raise ValueError(f'状态字段{key}格式错误')
        if any(not isinstance(source, str) or not source for source in state['sources']):
            raise ValueError('文章来源标识格式错误')
        for urls in state['sources'].values():
            if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
                raise ValueError('文章历史格式错误')
        for delivery, timestamp in state['sent'].items():
            if not isinstance(delivery, str) or isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
                raise ValueError('发送指纹格式错误')
            if not math.isfinite(timestamp) or timestamp < 0:
                raise ValueError('发送指纹时间格式错误')
        for delivery, item in state['pending'].items():
            if not isinstance(delivery, str) or not delivery:
                raise ValueError('待发任务标识格式错误')
            StateStore._validate_article_task(item, '待发任务')
            StateStore._validate_task_metadata(item, '待发任务')
            rule_ids = item.get('rule_ids')
            if rule_ids is not None and (not isinstance(rule_ids, list)
                                         or any(not isinstance(rule_id, str) or not rule_id for rule_id in rule_ids)):
                raise ValueError('待发任务订阅标识格式错误')
        deferred = state.get('deferred', {})
        if not isinstance(deferred, dict):
            raise ValueError('待解析任务格式错误')
        for task_id, item in deferred.items():
            if not isinstance(task_id, str) or not task_id or not isinstance(item, dict):
                raise ValueError('待解析任务标识格式错误')
            StateStore._validate_article_task(item, '待解析任务', require_target=False)
            if not isinstance(item.get('rule_id'), str) or not item['rule_id']:
                raise ValueError('待解析任务订阅标识格式错误')
            targets = item.get('targets')
            if not isinstance(targets, list) or any(not isinstance(target, str) or not target for target in targets):
                raise ValueError('待解析任务接收目标格式错误')
            StateStore._validate_task_metadata(item, '待解析任务')
        for field in ('cursors', 'latest', 'metrics', 'baseline_sources', 'groups', 'active_groups',
                      'article_versions', 'publication_starts', 'validators'):
            value = state.get(field)
            if value is not None and not isinstance(value, dict):
                raise ValueError(f'状态字段{field}格式错误')
        validators = state.get('validators') or {}
        for url in list(validators):
            entry = validators[url]
            if (not isinstance(url, str) or not url or not isinstance(entry, dict)
                    or not isinstance(entry.get('etag', ''), str)
                    or not isinstance(entry.get('last_modified', ''), str)
                    or isinstance(entry.get('fetched_at'), bool)
                    or not isinstance(entry.get('fetched_at'), (int, float))
                    or not math.isfinite(entry['fetched_at'])):
                # 校验值只决定要不要重新下载，坏条目直接丢掉，不能挡住启动。
                validators.pop(url, None)
        for source, versions in state.get('article_versions', {}).items():
            if not isinstance(source, str) or not source or not isinstance(versions, list):
                raise ValueError('文章版本状态格式错误')
            for version in versions:
                if (not isinstance(version, dict) or not isinstance(version.get('url'), str)
                        or not version['url'] or not isinstance(version.get('published_at'), str)
                        or normalize_publication_date(version['published_at']) != version['published_at']):
                    raise ValueError('文章版本格式错误')
        for source, cursor in state.get('cursors', {}).items():
            if not isinstance(source, str) or not isinstance(cursor, dict):
                raise ValueError('分页游标格式错误')
            kind = cursor.get('kind')
            if kind == 'html' and not isinstance(cursor.get('url'), str):
                raise ValueError('HTML分页游标格式错误')
            if kind == 'ajax' and (isinstance(cursor.get('number'), bool)
                                   or not isinstance(cursor.get('number'), int) or cursor['number'] < 1):
                raise ValueError('动态分页游标格式错误')
            if kind not in ('html', 'ajax'):
                raise ValueError('分页游标类型错误')
        for source, article in state.get('latest', {}).items():
            if (not isinstance(source, str) or not isinstance(article, dict)
                    or not isinstance(article.get('title'), str) or not isinstance(article.get('url'), str)
                    or not isinstance(article.get('date', ''), str)):
                raise ValueError('最新文章状态格式错误')
        for source, metric in state.get('metrics', {}).items():
            if not isinstance(source, str) or not isinstance(metric, dict):
                raise ValueError('运行指标格式错误')
            for field in ('checked_at', 'last_success', 'duration'):
                value = metric.get(field)
                if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                                          or not math.isfinite(value) or value < 0):
                    raise ValueError('运行指标数值格式错误')
        for source, baseline in state.get('baseline_sources', {}).items():
            if (not isinstance(source, str) or not isinstance(baseline, dict)
                    or not isinstance(baseline.get('home_recorded'), bool)):
                raise ValueError('历史建档状态格式错误')
            started_at = baseline.get('started_at')
            if (isinstance(started_at, bool) or not isinstance(started_at, (int, float))
                    or not math.isfinite(started_at) or started_at < 0):
                raise ValueError('历史建档时间格式错误')
        for source, started_at in state.get('publication_starts', {}).items():
            if (not isinstance(source, str) or not source or isinstance(started_at, bool)
                    or not isinstance(started_at, (int, float)) or not math.isfinite(started_at)
                    or started_at < 0):
                raise ValueError('发布时间基线格式错误')
        for field in ('groups', 'active_groups'):
            if any(not isinstance(label, str) or not isinstance(origin, str)
                   for label, origin in state.get(field, {}).items()):
                raise ValueError(f'状态字段{field}格式错误')
        return state

    @staticmethod
    def _validate_article_task(item, label, require_target=True):
        if not isinstance(item, dict):
            raise ValueError(f'{label}字段格式错误')
        if require_target and (not isinstance(item.get('target'), str) or not item['target']):
            raise ValueError(f'{label}接收目标格式错误')
        article = item.get('article')
        if not isinstance(article, dict) or not isinstance(article.get('title'), str) or not isinstance(article.get('url'), str):
            raise ValueError(f'{label}文章格式错误')
        if not article['title'] or not article['url']:
            raise ValueError(f'{label}文章缺少标题或链接')
        if 'date' in article and not isinstance(article['date'], str):
            raise ValueError(f'{label}文章日期格式错误')

    @staticmethod
    def _validate_task_metadata(item, label):
        for field in ('created_at', 'next_retry', 'last_attempt'):
            value = item.get(field)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError(f'{label}{field}格式错误')
        attempts = item.get('attempts')
        if attempts is not None and (isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0):
            raise ValueError(f'{label}重试次数格式错误')
        if 'last_error' in item and not isinstance(item['last_error'], str):
            raise ValueError(f'{label}错误信息格式错误')

    def load(self, include_sent=True, include_sources=True):
        db = self.connect()
        try:
            row = db.execute('SELECT data FROM snapshot WHERE id=1').fetchone()
            if row:
                state = json.loads(row[0])
                state['sources'] = {key: [] for key in state.pop('_source_keys', [])}
                if include_sources:
                    for source, url in db.execute('SELECT source,url FROM history ORDER BY source,url'):
                        state['sources'].setdefault(source, []).append(url)
                    for source, url in db.execute(
                            'SELECT DISTINCT source,url FROM article_versions WHERE published_at>=? ORDER BY source,url',
                            (retention_cutoff(),)):
                        urls = state['sources'].setdefault(source, [])
                        if url not in urls:
                            urls.append(url)
                else:
                    for (source,) in db.execute('SELECT DISTINCT source FROM history'):
                        state['sources'].setdefault(source, [])
                    for (source,) in db.execute('SELECT DISTINCT source FROM article_versions'):
                        state['sources'].setdefault(source, [])
                state['sent'] = dict(db.execute('SELECT id,timestamp FROM sent')) if include_sent else {}
                self._sources = set(state['sources'])
                self._history = None
                return self.validate(state)
        finally:
            db.close()
        # Preserve the old file intact as a rollback artifact. Import is committed
        # before the caller can fetch articles or send any messages.
        state = self.validate(json.loads(self.legacy.read_text('utf-8-sig')) if self.legacy.exists()
                              else {'sources': {}, 'pending': {}, 'sent': {}})
        self.save(state)
        if not include_sources:
            state['sources'] = {source: [] for source in state['sources']}
        if not include_sent:
            state['sent'] = {}
        return state

    def save(self, state):
        self.validate(state)
        snapshot = {k: v for k, v in state.items() if k not in ('sources', 'sent', 'article_versions')}
        if isinstance(snapshot.get('latest'), dict):
            snapshot['latest'] = {
                source: article for source, article in snapshot['latest'].items()
                if isinstance(article, dict) and is_recent_publication(article.get('date'))
            }
        snapshot['_source_keys'] = list(state['sources'])
        encoded = json.dumps(snapshot, ensure_ascii=False, allow_nan=False)
        version_rows = ((source, item['url'], item['published_at'])
                        for source, items in state.get('article_versions', {}).items()
                        for item in items if is_recent_publication(item['published_at']))
        db = self.connect()
        try:
            with db:
                for source in self._sources - set(state['sources']):
                    db.execute('DELETE FROM history WHERE source=?', (source,))
                    db.execute('DELETE FROM article_versions WHERE source=?', (source,))
                # URL-only history has no publication-time identity; retaining it could
                # suppress a later republication or keep unbounded stale content.
                db.execute('DELETE FROM history')
                db.executemany('INSERT OR IGNORE INTO article_versions VALUES (?,?,?)', version_rows)
                db.execute('DELETE FROM article_versions WHERE published_at<?', (retention_cutoff(),))
                db.executemany('INSERT INTO sent VALUES (?,?) ON CONFLICT(id) DO NOTHING', state['sent'].items())
                db.execute('DELETE FROM sent WHERE timestamp<?', (time.time() - 30 * 86400,))
                db.execute('INSERT OR REPLACE INTO snapshot VALUES (1,?)', (encoded,))
            self._sources = set(state['sources'])
            self._history = None
        finally:
            db.close()

    def has_sent(self, delivery):
        db = self.read_connect()
        try:
            return db.execute('SELECT 1 FROM sent WHERE id=?', (delivery,)).fetchone() is not None
        finally:
            db.close()

    def existing_articles(self, source, urls):
        urls = list(set(urls))
        if not urls:
            return set()
        db = self.read_connect()
        try:
            existing = set()
            for offset in range(0, len(urls), 500):
                chunk = urls[offset:offset + 500]
                placeholders = ','.join('?' for _ in chunk)
                query = (f'SELECT DISTINCT url FROM article_versions WHERE source=? '
                         f'AND published_at>=? AND url IN ({placeholders})')
                existing.update(row[0] for row in db.execute(query, (source, retention_cutoff(), *chunk)))
            return existing
        finally:
            db.close()

    def existing_article_versions(self, source, versions):
        versions = list(set(versions))
        if not versions:
            return set()
        db = self.read_connect()
        try:
            existing = set()
            for offset in range(0, len(versions), 300):
                chunk = versions[offset:offset + 300]
                predicate = ' OR '.join('(url=? AND published_at=?)' for _ in chunk)
                parameters = [source]
                for url, published_at in chunk:
                    parameters.extend((url, published_at))
                query = (f'SELECT url,published_at FROM article_versions WHERE source=? '
                         f'AND published_at>=? AND ({predicate})')
                existing.update(db.execute(query, (source, retention_cutoff(), *parameters[1:])))
            return existing
        finally:
            db.close()

    def rename_source(self, old_source, new_source):
        if old_source == new_source:
            return
        db = self.connect()
        try:
            with db:
                db.execute('INSERT OR IGNORE INTO history(source,url) '
                           'SELECT ?,url FROM history WHERE source=?', (new_source, old_source))
                db.execute('DELETE FROM history WHERE source=?', (old_source,))
                db.execute('INSERT OR IGNORE INTO article_versions(source,url,published_at) '
                           'SELECT ?,url,published_at FROM article_versions WHERE source=?',
                           (new_source, old_source))
                db.execute('DELETE FROM article_versions WHERE source=?', (old_source,))
            self._sources.discard(old_source)
            self._sources.add(new_source)
            self._history = None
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
