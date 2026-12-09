"""Bounded source checks; commit discovery before any external delivery."""
import asyncio
import copy
import time
import aiohttp
from astrbot.api import logger
from .rules import configured_interval
from .urls import canonical_url
from .fetcher import FetchError


def error_category(exc):
    if isinstance(exc, FetchError):
        return exc.category
    if isinstance(exc, (aiohttp.ClientError, asyncio.TimeoutError, OSError)):
        return 'network'
    return 'parsing'


class SchedulerMixin:
    async def check(self):
        async with self.lock:
            self.clean_pending()
            self.save()
            await self.flush_pending()
            groups = {}
            for rule in self.rules():
                groups.setdefault(self.source_key(rule), []).append(rule)
            valid_sources = set(groups)
            cursors = self.state.setdefault('cursors', {})
            for stale in list(cursors):
                if stale not in valid_sources:
                    cursors.pop(stale, None)
            baselines = self.state.setdefault('baseline_sources', {})
            for stale in list(baselines):
                if stale not in valid_sources:
                    baselines.pop(stale, None)
            gate = asyncio.Semaphore(3)
            self.metrics = self.state.setdefault('metrics', {})

            async def discover(key, group):
                async with gate:
                    started = time.monotonic()
                    previous = self.state['sources'].get(key)
                    seen = {canonical_url(url) for url in previous or []}
                    request_rule = copy.deepcopy(group[0])
                    request_rule.setdefault('advanced', {})['complete_metadata'] = False
                    saved_cursor = copy.deepcopy(self.state.get('cursors', {}).get(key))
                    worker = copy.copy(self)
                    worker._http = self.http()
                    worker.state = {'sources': {}, 'pending': {}, 'sent': {}, 'cursors': {}}
                    if saved_cursor is not None:
                        worker.state['cursors'][key] = saved_cursor
                    worker.parsing_status = {}
                    worker.home_links = {}
                    worker.response_urls = {}
                    worker.metadata_pending = set()
                    try:
                        articles = await asyncio.wait_for(worker.fetch(request_rule, seen), timeout=90)
                        self.home_links = getattr(self, 'home_links', {})
                        self.home_links[key] = worker.home_links.get(key, set())
                        self.parsing_status = getattr(self, 'parsing_status', {})
                        detected = worker.parsing_status.get(request_rule.get('id', request_rule['name']), {})
                        for rule in group:
                            self.parsing_status[rule.get('id', rule['name'])] = copy.deepcopy(detected)
                        baseline = self.state.get('baseline_sources', {}).get(key)
                        candidates = [a for a in articles if canonical_url(a['url']) not in seen]
                        if previous is None or baseline is not None and not baseline.get('home_recorded'):
                            candidates = []
                        elif baseline is not None:
                            home = {canonical_url(url) for url in getattr(self, 'home_links', {}).get(key, set())}
                            candidates = [a for a in candidates if canonical_url(a['url']) in home]
                        prepared = []
                        for rule in group:
                            try:
                                parsed = await asyncio.wait_for(self.complete_metadata(copy.deepcopy(candidates), rule), timeout=35)
                            except asyncio.TimeoutError:
                                parsed = copy.deepcopy(candidates)
                                self.metadata_pending = getattr(self, 'metadata_pending', set())
                                import re
                                for article in parsed:
                                    if re.search(r'(?:\.{3}|…)\s*$', article['title']):
                                        self.metadata_pending.add((rule.get('id', rule['name']), article['url']))
                            prepared.append((rule, parsed))
                        return key, group, previous, seen, articles, prepared, None, time.monotonic() - started, worker.state['cursors'].get(key)
                    except Exception as exc:
                        return key, group, previous, seen, [], [], exc, time.monotonic() - started, None

            retry_task = asyncio.create_task(self.retry_deferred())
            tasks = [asyncio.create_task(discover(key, group)) for key, group in groups.items()]
            try:
                for future in asyncio.as_completed(tasks):
                    key, group, previous, seen, articles, prepared, error, duration, continuation = await future
                    metric = self.metrics.setdefault(key, {})
                    metric.update(checked_at=time.time(), duration=round(duration, 3))
                    if error is not None:
                        metric.update(failures=metric.get('failures', 0) + 1, category=error_category(error), error=str(error)[:500])
                        self.status[key] = f"失败[{metric['category']}]：{type(error).__name__}: {error}"
                        self.save()
                        logger.warning(f"[学校通知] {group[0]['name']} {self.status[key]}")
                        continue
                    if continuation is None:
                        self.state['cursors'].pop(key, None)
                    else:
                        self.state['cursors'][key] = continuation
                    added = {canonical_url(a['url']) for a in articles} - seen
                    if previous is None and key in self.state.get('cursors', {}):
                        self.state.setdefault('baseline_sources', {}).setdefault(key, {'home_recorded': True, 'started_at': time.time()})
                    baseline = self.state.get('baseline_sources', {}).get(key)
                    deliverable = added
                    if baseline is not None:
                        home = {canonical_url(url) for url in getattr(self, 'home_links', {}).get(key, set())}
                        deliverable = (added & home) if baseline.get('home_recorded') else set()
                        baseline['home_recorded'] = True
                        if key not in self.state.get('cursors', {}):
                            self.state['baseline_sources'].pop(key, None)
                    if previous is not None:
                        for rule, enriched in prepared:
                            for article in reversed(enriched):
                                if canonical_url(article['url']) in deliverable:
                                    self.remember_article(rule, article)
                    self.state['sources'][key] = sorted(seen | {canonical_url(a['url']) for a in articles})
                    notes = [getattr(self, 'parsing_status', {}).get(r.get('id', r['name']), {}) for r in group]
                    warning = next((n.get('pagination') for n in notes if n.get('pagination')), '')
                    metric.update(last_success=time.time(), failures=0, category='pagination' if warning else 'ok', count=len(articles), new=len(added), error='', pagination=warning)
                    self.status[key] = f"{'分页待核查' if warning else '成功'}：{len(articles)}条，" + ('首次建档' if previous is None else f'{len(added)}条新文章')
                    if baseline is not None:
                        self.status[key] = f"历史建档：{len(articles)}条，补入历史{len(added - deliverable)}条，新增文章{len(deliverable)}条；旧通知不补发"
                    if warning:
                        self.status[key] += '；' + warning
                    self.save()
                    await self.flush_pending()
                await retry_task
            finally:
                tasks.append(retry_task)
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            await self.flush_pending()
            required = {(item['rule_id'], item['article']['url'])
                        for item in self.state.get('deferred', {}).values()
                        if item['article'].get('_metadata_pending')}
            if hasattr(self, 'metadata_pending'):
                self.metadata_pending.intersection_update(required)

    async def watch(self):
        while True:
            try:
                if self.config.get('enabled', True):
                    await self.check()
                async with self.lock:
                    await self.refresh_groups()
                    self.clean_pending()
                    self.save()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception('[学校通知] 检查任务异常，下轮继续')
            await asyncio.sleep(configured_interval(self.config))
