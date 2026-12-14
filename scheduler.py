"""Bounded source checks; commit discovery before any external delivery."""
import asyncio
import copy
import time
import aiohttp
from astrbot.api import logger
from .rules import configured_interval, jittered_interval
from .urls import canonical_url
from .fetcher import FetchError, ListingUnchanged
from .publication import is_after_start, is_recent_publication, normalize_publication_date


def newest_article(articles):
    """取列表中日期最新的一条；都没有日期时取第一条。"""
    best = None
    for article in articles:
        if not article.get('url') or not article.get('title'):
            continue
        if best is None or (article.get('date') or '') > (best.get('date') or ''):
            best = article
    return best


def error_category(exc):
    if isinstance(exc, FetchError):
        return exc.category
    if isinstance(exc, (aiohttp.ClientError, asyncio.TimeoutError, OSError)):
        return 'network'
    return 'parsing'


class SchedulerMixin:
    def check_gate(self):
        """检查轮次的重入门闩：整轮不再持有全局状态锁。"""
        if not hasattr(self, '_check_gate'):
            self._check_gate = asyncio.Lock()
        return self._check_gate

    async def check(self):
        gate = self.check_gate()
        if gate.locked():
            # 上一轮还没跑完（例如刚手动触发过），不排队堆积。
            logger.info('[学校通知] 上一轮检查仍在进行，本次跳过')
            return False
        async with gate:
            await self.check_round()
        return True

    async def check_round(self):
        store = getattr(self, 'store', None)
        if self.clean_pending():
            self.save()
        await self.flush_pending()
        groups = {}
        for rule in self.rules():
            groups.setdefault(self.source_key(rule), []).append(rule)
        valid_sources = set(groups)
        publication_starts = self.state.setdefault('publication_starts', {})
        for key in valid_sources:
            publication_starts.setdefault(key, time.time())
        cursors = self.state.setdefault('cursors', {})
        for stale in list(cursors):
            if stale not in valid_sources:
                cursors.pop(stale, None)
        sources = self.state.setdefault('sources', {})
        for stale in list(sources):
            if stale not in valid_sources:
                sources.pop(stale, None)
        latest = self.state.setdefault('latest', {})
        for stale in list(latest):
            if stale not in valid_sources:
                latest.pop(stale, None)
        baselines = self.state.setdefault('baseline_sources', {})
        for stale in list(baselines):
            if stale not in valid_sources:
                baselines.pop(stale, None)
        for stale in list(publication_starts):
                if stale not in valid_sources:
                    publication_starts.pop(stale, None)
        self.metrics = self.state.setdefault('metrics', {})
        # 删掉的订阅不再常驻内存与状态文件。
        for stale in [key for key in self.metrics if key not in valid_sources]:
            self.metrics.pop(stale, None)
        for stale in [key for key in getattr(self, 'status', {}) if key not in valid_sources]:
            self.status.pop(stale, None)
        gate = asyncio.Semaphore(3)

        async def discover(key, group):
            async with gate:
                started = time.monotonic()
                previous = self.state['sources'].get(key)
                seen = {canonical_url(url) for url in previous or []} if store is None else set()
                seen_for_crawl = seen if store is None or previous is None else {''}
                try:
                    request_rule = copy.deepcopy(group[0])
                    request_rule.setdefault('advanced', {})['complete_metadata'] = False
                    saved_cursor = copy.deepcopy(self.state.get('cursors', {}).get(key))
                    worker = copy.copy(self)
                    worker._http = self.http()
                    worker.state = {'sources': {}, 'pending': {}, 'sent': {}, 'cursors': {}}
                    # 条件请求的校验值要与主状态共用同一个 dict，否则 worker 写完就丢。
                    worker.state['validators'] = self.state.setdefault('validators', {})
                    if saved_cursor is not None:
                        worker.state['cursors'][key] = saved_cursor
                    worker.parsing_status = {}
                    worker.home_links = {}
                    worker.response_urls = {}
                    worker.page_soups = {}
                    worker.metadata_pending = set()
                    worker.publication_metadata_cache = getattr(self, 'publication_metadata_cache', {})
                    articles = await asyncio.wait_for(worker.fetch(request_rule, seen_for_crawl), timeout=90)
                    try:
                        articles = await asyncio.wait_for(
                            worker.complete_publication_dates(articles, request_rule), timeout=45)
                    except asyncio.TimeoutError:
                        worker.parsing_status.setdefault(request_rule.get('id', request_rule['name']), {})[
                            'publication_date'] = '补查详情页超时，无法确认的文章已跳过'
                    self.publication_metadata_cache = worker.publication_metadata_cache
                    article_urls = [canonical_url(article['url']) for article in articles]
                    versions = []
                    started_at = publication_starts.get(key, time.time())
                    for article, url in zip(articles, article_urls):
                        if article.get('publication_date_conflict'):
                            continue
                        published_at = normalize_publication_date(article.get('date'))
                        if (published_at and is_recent_publication(published_at)
                                and is_after_start(published_at, started_at)):
                            article['date'] = published_at
                            versions.append((url, published_at))
                    versions = list(set(versions))
                    known_versions = (store.existing_article_versions(key, versions)
                                      if store is not None else
                                      {version for version in versions if version[0] in seen})
                    self.home_links = getattr(self, 'home_links', {})
                    self.home_links[key] = worker.home_links.get(key, set())
                    self.parsing_status = getattr(self, 'parsing_status', {})
                    detected = worker.parsing_status.get(request_rule.get('id', request_rule['name']), {})
                    for rule in group:
                        self.parsing_status[rule.get('id', rule['name'])] = copy.deepcopy(detected)
                    baseline = self.state.get('baseline_sources', {}).get(key)
                    candidates = [article for article, url in zip(articles, article_urls)
                                  if (url, article.get('date')) in versions
                                  and (url, article.get('date')) not in known_versions]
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
                    return key, group, previous, seen, articles, prepared, versions, known_versions, None, time.monotonic() - started, worker.state['cursors'].get(key), False
                except ListingUnchanged:
                    # 服务端确认列表页没变：不解析、不补全、不推送，也不改动已有记录。
                    return key, group, previous, seen, [], [], [], set(), None, time.monotonic() - started, None, True
                except Exception as exc:
                    return key, group, previous, seen, [], [], [], set(), exc, time.monotonic() - started, None, False

        retry_task = asyncio.create_task(self.retry_deferred())
        tasks = [asyncio.create_task(discover(key, group)) for key, group in groups.items()]
        try:
            for future in asyncio.as_completed(tasks):
                key, group, previous, seen, articles, prepared, versions, known_versions, error, duration, continuation, unchanged = await future
                async with self.lock:
                    metric = self.metrics.setdefault(key, {})
                    metric.update(checked_at=time.time(), duration=round(duration, 3))
                    if error is not None:
                        metric.update(failures=metric.get('failures', 0) + 1, category=error_category(error), error=str(error)[:500])
                        self.status[key] = f"失败[{metric['category']}]：{type(error).__name__}: {error}"
                        self.save()
                    elif unchanged:
                        metric.update(failures=0, category='ok', error='',
                                      skips=metric.get('skips', 0) + 1)
                        self.status[key] = '未变化：列表页与上次相同，本轮未下载'
                        self.save()
                    else:
                        if continuation is None:
                            self.state['cursors'].pop(key, None)
                        else:
                            self.state['cursors'][key] = continuation
                        added = set(versions) - known_versions
                        self.state.setdefault('article_versions', {})[key] = [
                            {'url': url, 'published_at': published_at} for url, published_at in versions]
                        if previous is None and key in self.state.get('cursors', {}):
                            self.state.setdefault('baseline_sources', {}).setdefault(key, {'home_recorded': True, 'started_at': time.time()})
                        baseline = self.state.get('baseline_sources', {}).get(key)
                        deliverable = added
                        if baseline is not None:
                            home = {canonical_url(url) for url in getattr(self, 'home_links', {}).get(key, set())}
                            deliverable = ({version for version in added if version[0] in home}
                                           if baseline.get('home_recorded') else set())
                            baseline['home_recorded'] = True
                            if key not in self.state.get('cursors', {}):
                                self.state['baseline_sources'].pop(key, None)
                        if previous is not None:
                            for rule, enriched in prepared:
                                for article in reversed(enriched):
                                    version = (canonical_url(article['url']),
                                               normalize_publication_date(article.get('date')))
                                    if version in deliverable:
                                        self.remember_article(rule, article)
                        self.state['sources'][key] = (
                            [] if store is not None else
                            sorted(seen | {canonical_url(a['url']) for a in articles})
                        )
                        # 记住本栏目最新一条，供“检查”指令直接回报，不必再翻完整状态。
                        latest = newest_article(articles)
                        if latest:
                            self.state.setdefault('latest', {})[key] = {
                                'title': latest['title'], 'url': latest['url'],
                                'date': latest.get('date') or '', 'at': time.time()}
                        else:
                            self.state.setdefault('latest', {}).pop(key, None)
                        notes = [getattr(self, 'parsing_status', {}).get(r.get('id', r['name']), {}) for r in group]
                        warning = next((n.get('pagination') for n in notes if n.get('pagination')), '')
                        date_warning = next((n.get('publication_date') for n in notes if n.get('publication_date')), '')
                        metric.update(last_success=time.time(), failures=0, skips=0,
                                      category='pagination' if warning else 'publication-date' if date_warning else 'ok',
                                      count=len(articles), new=len(added), error='', pagination=warning,
                                      publication_date=date_warning)
                        self.status[key] = f"{'分页待核查' if warning else '成功'}：{len(articles)}条，" + ('首次建档' if previous is None else f'{len(added)}个新版本')
                        if baseline is not None:
                            self.status[key] = f"历史建档：{len(articles)}条，补入历史{len(added - deliverable)}个版本，新增文章{len(deliverable)}个版本；旧通知不补发"
                        if warning:
                            self.status[key] += '；' + warning
                        if date_warning:
                            self.status[key] += '；' + date_warning
                        self.save()
                if unchanged:
                    continue
                if error is not None:
                    logger.warning(f"[学校通知] {group[0]['name']} {self.status[key]}")
                    continue
                # 发送在锁外进行：慢平台不能挡住消息指令和其他源。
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
                # 群列表按 TTL 节流，不必每轮都向平台拉一次。
                await self.refresh_groups(force=False)
                if self.state.get('pending') or self.state.get('deferred'):
                    async with self.lock:
                        if self.clean_pending():
                            self.save()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception('[学校通知] 检查任务异常，下轮继续')
            await asyncio.sleep(jittered_interval(configured_interval(self.config)))
