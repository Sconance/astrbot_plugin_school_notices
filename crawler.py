"""List crawling and per-subscription public metadata enrichment."""
import asyncio
import copy
import functools
import re
import time
from datetime import date as date_type
from urllib.parse import urljoin
import aiohttp
from .parser import (parse_page, next_page, structured_articles, ajax_list_spec,
                     json_list_url, article_metadata, _soup)
from .fetcher import ListingUnchanged, NotModified
from .publication import is_recent_publication, normalize_publication_date
from .rules import rule_selector

# 每轮最多补查的页数；翻页靠游标跨轮推进，不必一轮扫完整个栏目。
DEFAULT_MAX_PAGES = 2
# 列表页校验值最多保留的网址数。
VALIDATOR_LIMIT = 300
# 详情页补查：每轮只把有限条“只有日期”的文章升级成精确时间，缺日期的另计。
DETAIL_OPTIONAL_LIMIT = 8
DETAIL_TOTAL_LIMIT = 24
# 详情页缓存：当天文章半小时后复核，两天前的发布时间不会再变，失败两分钟后重试。
DETAIL_TTL_FRESH = 1800
DETAIL_TTL_STABLE = 6 * 3600
DETAIL_TTL_RETRY = 120


def detail_cache_ttl(listed_date, fields):
    """文章越旧，详情页里的发布时间越不可能变，缓存就可以放久一点。"""
    if not fields:
        return DETAIL_TTL_RETRY
    try:
        published = date_type.fromisoformat(str(listed_date)[:10])
    except (TypeError, ValueError):
        return DETAIL_TTL_FRESH
    return DETAIL_TTL_STABLE if (date_type.today() - published).days > 2 else DETAIL_TTL_FRESH


class CrawlerMixin:
    async def offload(self, func, *args):
        """HTML/JSON 解析是纯 CPU 活，放到线程里跑，别长时间占住事件循环。"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, functools.partial(func, *args))

    def listing_cache(self):
        """列表页的 ETag/Last-Modified 存在状态文件里，重启后仍然有效。"""
        cache = self.state.setdefault('validators', {})
        if len(cache) > VALIDATOR_LIMIT:
            oldest = sorted(cache.items(), key=lambda item: (item[1] or {}).get('fetched_at') or 0)
            for url, _ in oldest[:len(cache) - VALIDATOR_LIMIT]:
                cache.pop(url, None)
        return cache

    def conditional_headers(self, url):
        """离上次完整下载太久就不再带校验值，保证至少每 N 分钟真正读一次页面。"""
        entry = self.listing_cache().get(url) or {}
        try:
            window = max(1, int(self.config.get('full_recheck_minutes', 30) or 30)) * 60
        except (TypeError, ValueError):
            window = 1800
        if not entry or time.time() - float(entry.get('fetched_at') or 0) >= window:
            return {}
        headers = {}
        if entry.get('etag'):
            headers['If-None-Match'] = entry['etag']
        if entry.get('last_modified'):
            headers['If-Modified-Since'] = entry['last_modified']
        return headers

    async def fetch_listing(self, url, conditional=True):
        """抓列表页；页面没变时抛 ListingUnchanged，本轮直接跳过。"""
        cache = self.listing_cache()
        headers = self.conditional_headers(url) if conditional else {}
        try:
            # 没有校验值时保持旧签名调用，外部/测试替换 fetch_page 仍然可用。
            raw = await (self.fetch_page(url, headers=headers) if headers
                         else self.fetch_page(url))
        except NotModified:
            entry = cache.setdefault(url, {})
            entry['skips'] = int(entry.get('skips') or 0) + 1
            raise ListingUnchanged(url)
        response = getattr(self, 'response_headers', {}).get(url) or {}
        etag = response.get('ETag') or ''
        modified = response.get('Last-Modified') or ''
        if etag or modified:
            cache[url] = {'etag': etag, 'last_modified': modified,
                          'fetched_at': time.time(), 'skips': 0}
        else:
            # 服务端不给校验值就不留旧记录，免得一直发条件请求拿不到 304。
            cache.pop(url, None)
        return raw

    async def soup_for(self, raw, url):
        """优先复用抓取时已解析好的 soup，避免同一页面重复解析。"""
        soup = self.page_soup(url)
        if soup is not None:
            return soup
        return await self.offload(_soup, raw)

    @staticmethod
    def allow_attachments(rule):
        """部分栏目直接挂 PDF/Word 附件，需要显式开启才当作文章。"""
        return bool(rule.get('advanced', {}).get('attachments'))

    def crawl_state(self):
        if not hasattr(self, 'state'):
            self.state = {'sources': {}, 'pending': {}, 'sent': {}}
        return self.state.setdefault('cursors', {})

    def parsing_note(self, rule, **fields):
        if not hasattr(self, 'parsing_status'):
            self.parsing_status = {}
        self.parsing_status.setdefault(rule.get('id', rule['name']), {}).update(fields)

    async def fetch_dynamic(self, raw, url, rule, seen, limit):
        soup = await self.soup_for(raw, url)
        data_url = json_list_url(raw, url, soup)
        if data_url:
            from .fetcher import decode_json
            # JSON 名单不是网页，fetch_page 会跳过 HTML 解析，这里只做解码。
            data = decode_json(await self.fetch_page(data_url))
            if not isinstance(data, list):
                raise ValueError('公开列表数据格式已变化')
            articles = await self.offload(structured_articles, data, url)
            if not articles:
                raise ValueError('公开列表数据中没有可识别文章')
            self.home_links = getattr(self, 'home_links', {})
            self.home_links[self.source_key({**rule, 'url': rule.get('url', url)})] = {a['url'] for a in articles}
            self.parsing_note(rule, mode='公开数据列表', region='JSON分页列表')
            return articles
        spec = await self.offload(ajax_list_spec, raw, soup)
        if not spec:
            raise ValueError('未识别出文章列表或公开动态接口')
        key = self.source_key({**rule, 'url': rule.get('url', url)})
        cursors = self.crawl_state()
        resume = cursors.get(key, {})
        start = resume.get('number', 2) if resume.get('kind') == 'ajax' else 2
        numbers = [1] + list(range(start, start + max(1, limit - 1))) if seen else [1]
        articles, signatures = {}, set()
        repeated_page = None
        completed = False
        for number in numbers:
            endpoint = urljoin(url, f"{spec['prefix']}{number}{spec['suffix']}")
            data = await self.dynamic_payload(endpoint, spec['form'], url)
            if not isinstance(data, dict) or not isinstance(data.get('data'), list):
                raise ValueError('动态列表接口格式已变化')
            current = await self.offload(structured_articles, data['data'], url)
            if not current:
                if number == 1:
                    raise ValueError('动态栏目暂无可识别文章，保留原记录')
                completed = True
                break
            if number == 1:
                self.home_links = getattr(self, 'home_links', {})
                self.home_links[key] = {a['url'] for a in current}
            signature = frozenset(a['url'] for a in current)
            if signature in signatures:
                repeated_page = number
                break
            signatures.add(signature)
            articles.update({a['url']: a for a in current})
            try:
                total = int(data['total']) if 'total' in data else None
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError('动态列表总数格式错误') from exc
            if total is not None and (total < 0 or total > 10_000_000):
                raise ValueError('动态列表总数超出合理范围')
            if total is not None and number * spec['size'] >= total:
                completed = True
                break
        self.parsing_note(rule, mode='动态接口', region='维网列表')
        if completed:
            cursors.pop(key, None)
        else:
            checkpoint = repeated_page if repeated_page is not None else number + 1
            cursors[key] = {'kind': 'ajax', 'number': checkpoint, 'updated_at': time.time()}
            note = '分页异常：动态接口重复返回同一页，下轮复核' if repeated_page is not None else '达到补查上限，可能有遗漏；下轮从第'+str(number+1)+'页继续'
            self.parsing_note(rule, pagination=note)
        return list(articles.values())

    async def fetch(self, rule, seen=None):
        from .urls import canonical_url
        home = rule['url'].strip()
        key = self.source_key(rule)
        cursors = self.crawl_state()
        saved = copy.deepcopy(cursors.get(key))
        resume = saved.get('url') if saved and saved.get('kind') == 'html' else None
        if resume and canonical_url(resume) == canonical_url(home):
            resume = None
        articles, visited, signatures = {}, set(), set()
        try:
            configured = int(self.config.get('max_pages', DEFAULT_MAX_PAGES))
        except (TypeError, ValueError):
            configured = DEFAULT_MAX_PAGES
        limit = max(1, min(50, configured))
        # Always refresh page one, then continue the persisted deep sweep. Old or
        # pinned articles are never evidence that later pages contain no updates.
        budget = max(2, limit) if seen else 1
        # 条件请求只在没有待补查游标时使用：正在跨轮补查的栏目必须看到真实页面。
        conditional = bool(seen) and saved is None
        url = home
        following = None
        pagination_problem = None
        selector = rule_selector(rule)
        attachments = self.allow_attachments(rule)
        try:
            for index in range(budget):
                identity = canonical_url(url)
                if identity in visited:
                    pagination_problem = ('分页异常：分页链接形成循环，下轮复核', url)
                    break
                visited.add(identity)
                try:
                    raw = await self.fetch_listing(url, conditional=conditional)
                except ListingUnchanged:
                    if index == 0:
                        # 首页没变才算整栏没变；深层页没变只说明后面没有新内容。
                        raise
                    break
                actual = getattr(self, 'response_urls', {}).get(url, url)
                soup = await self.soup_for(raw, url)
                if selector in ('', 'a[href]') and json_list_url(raw, actual, soup):
                    return await self.complete_metadata(await self.fetch_dynamic(raw, actual, rule, seen, limit), rule)
                try:
                    page, detected = await self.offload(parse_page, raw, actual, selector, soup, attachments)
                except ValueError as exc:
                    if selector not in ('', 'a[href]') or not ajax_list_spec(raw, soup):
                        raise exc
                    return await self.complete_metadata(await self.fetch_dynamic(raw, actual, rule, seen, limit), rule)
                self.parsing_status = getattr(self, 'parsing_status', {})
                self.parsing_status[rule.get('id', rule['name'])] = detected
                page = [{**a, 'url': canonical_url(a['url'])} for a in page]
                if index == 0:
                    self.home_links = getattr(self, 'home_links', {})
                    self.home_links[key] = {a['url'] for a in page}
                signature = frozenset(a['url'] for a in page)
                if signature in signatures:
                    pagination_problem = ('分页异常：重复页面；下轮重新核查', url)
                    following = None
                    break
                signatures.add(signature)
                articles.update({a['url']: a for a in page})
                following = await self.offload(next_page, raw, actual, soup)
                if following and canonical_url(following) in visited:
                    pagination_problem = ('分页异常：分页链接形成循环，下轮复核', following)
                    following = None
                if not following:
                    for anchor in soup.select('a[rel~=next][href]'):
                        if canonical_url(urljoin(actual, anchor['href'])) == canonical_url(actual) and anchor.get('aria-disabled') != 'true' and 'disabled' not in anchor.get('class', []):
                            pagination_problem = ('分页异常：下一页指向当前页面', actual)
                if not seen:
                    if following:
                        cursors[key] = {'kind': 'html', 'url': following, 'updated_at': time.time()}
                    break
                if index == 0 and resume:
                    url = resume
                elif following:
                    url = following
                else:
                    break
            else:
                if following:
                    cursors[key] = {'kind': 'html', 'url': following, 'updated_at': time.time()}
                    self.parsing_note(rule, pagination='达到补查上限，可能有遗漏；下轮继续补查')
                    return await self.complete_metadata(list(articles.values()), rule)
            if pagination_problem:
                note, checkpoint = pagination_problem
                cursors[key] = {'kind': 'html', 'url': checkpoint, 'updated_at': time.time()}
                self.parsing_note(rule, pagination=note)
            elif seen:
                cursors.pop(key, None)
            return await self.complete_metadata(list(articles.values()), rule)
        except BaseException:
            # Failed pages do not move the continuation checkpoint forward.
            if saved is not None:
                cursors[key] = saved
            else:
                cursors.pop(key, None)
            raise

    async def complete_metadata(self, articles, rule):
        if not rule.get('advanced', {}).get('complete_metadata', True):
            pending = getattr(self, 'metadata_pending', set())
            for article in articles:
                pending.discard((rule.get('id', rule['name']), article['url']))
            return articles
        if not hasattr(self, 'metadata_cache'):
            self.metadata_cache = {}
        if len(self.metadata_cache) > 1000:
            self.metadata_cache.clear()
        if not hasattr(self, '_metadata_gate'):
            self._metadata_gate = asyncio.Semaphore(3)
        gate = self._metadata_gate
        completed, unchanged = 0, 0
        if not hasattr(self, 'metadata_pending'):
            self.metadata_pending = set()

        async def read(article):
            nonlocal completed, unchanged
            needs_title = bool(re.search(r'(?:\.{3}|…)\s*$', article['title']))
            needs_date = not article.get('date') and '{date}' in str(rule.get('message_template') or '')
            if not needs_title and not needs_date:
                return article
            cache_key = (article['url'], article['title'], needs_title, needs_date)
            cached = self.metadata_cache.get(cache_key)
            cache_complete = bool(cached and cached[1] and (not needs_title or cached[1].get('title')))
            if not cached or time.time() - cached[0] > (3600 if cache_complete else 60):
                async with gate:
                    try:
                        raw = await asyncio.wait_for(self.fetch_page(article['url']), timeout=8)
                        # 抓取时已经解析过，这里直接复用，不再重复解析原文。
                        fields = await asyncio.wait_for(
                            self.offload(article_metadata, raw, article, self.page_soup(article['url'])), timeout=8)
                    except (asyncio.TimeoutError, aiohttp.ClientError, ValueError, RuntimeError):
                        fields = {}
                self.metadata_cache[cache_key] = (time.time(), fields)
            else:
                fields = cached[1]
            pending_key = (rule.get('id', rule['name']), article['url'])
            if fields:
                if needs_title and not fields.get('title'):
                    self.metadata_pending.add(pending_key)
                else:
                    self.metadata_pending.discard(pending_key)
                completed += 1
                return {**article, **fields}
            unchanged += 1
            if needs_title:
                self.metadata_pending.add(pending_key)
            return article

        result = [None] * len(articles)
        entries = iter(enumerate(articles))

        async def worker():
            for index, article in entries:
                result[index] = await read(article)

        tasks = [asyncio.create_task(worker()) for _ in range(3)]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if completed or unchanged:
            self.parsing_status.setdefault(rule.get('id', rule['name']), {})['metadata'] = f'原文补全{completed}条，保留列表信息{unchanged}条'
        return result

    async def complete_publication_dates(self, articles, rule):
        """Resolve missing or day-only dates before the scheduler decides eligibility."""
        if not callable(getattr(self, 'fetch_page', None)):
            return articles
        if not hasattr(self, 'publication_metadata_cache'):
            self.publication_metadata_cache = {}
        cache = self.publication_metadata_cache
        if len(cache) > 1000:
            cache.clear()
        if not hasattr(self, '_publication_metadata_gate'):
            self._publication_metadata_gate = asyncio.Semaphore(3)

        home_links = set(getattr(self, 'home_links', {}).get(self.source_key(rule), set()))
        normalized_articles = []
        detail_indices = set()
        optional = 0
        for index, article in enumerate(articles):
            listed_date = normalize_publication_date(article.get('date'))
            normalized_articles.append({**article, 'date': listed_date})
            is_home_article = not home_links or article['url'] in home_links
            needs_detail = (
                not listed_date
                or not is_recent_publication(listed_date) and is_home_article
                or 'T' not in listed_date and is_home_article
            )
            if not needs_detail or len(detail_indices) >= DETAIL_TOTAL_LIMIT:
                continue
            # 完全没有日期的文章决定“能不能推送”，不受名额限制；只有日期的按名额升级。
            if not listed_date or optional < DETAIL_OPTIONAL_LIMIT:
                detail_indices.add(index)
                if listed_date:
                    optional += 1

        async def read(article):
            listed_date = normalize_publication_date(article.get('date'))
            cache_key = (article['url'], listed_date)
            cached = cache.get(cache_key)
            if not cached or time.time() - cached[0] >= detail_cache_ttl(listed_date, cached[1]):
                fields = {}
                async with self._publication_metadata_gate:
                    try:
                        raw = await asyncio.wait_for(self.fetch_page(article['url']), timeout=8)
                        fields = await asyncio.wait_for(
                            self.offload(article_metadata, raw, article, self.page_soup(article['url'])),
                            timeout=8)
                    except (asyncio.TimeoutError, aiohttp.ClientError, OSError, ValueError, RuntimeError):
                        fields = {}
                cached = (time.time(), fields)
                cache[cache_key] = cached
            fields = cached[1]
            if fields.get('publication_date_conflict'):
                return {**article, 'publication_date_conflict': True}
            return {**article, **fields} if fields.get('date') else {**article, 'date': listed_date}

        result = list(normalized_articles)
        entries = iter((index, normalized_articles[index]) for index in sorted(detail_indices))

        async def worker():
            for index, article in entries:
                result[index] = await read(article)

        tasks = [asyncio.create_task(worker()) for _ in range(3)]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        unresolved = sum(
            not normalize_publication_date(article.get('date')) or bool(article.get('publication_date_conflict'))
            for article in result)
        rule_id = rule.get('id', rule['name'])
        if unresolved:
            self.parsing_status.setdefault(rule_id, {})['publication_date'] = (
                f'{unresolved}条文章未能确认明确的发布日期，已跳过')
        return result
