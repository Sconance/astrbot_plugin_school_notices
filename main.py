"""学校栏目订阅：精确标题筛选、首次建档、逐目标确认及失败重试。"""
import asyncio
import hashlib
import re
import time
import uuid

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register


from .parser import public_page_reason, _soup
from .fetcher import PublicFetcher, decode_json
from .storage import StateStore, SCHEMA_VERSION
from .publication import is_recent_publication

from .rules import rule_selector, matches, official_origins
from .targets import TargetsMixin
from .delivery import DeliveryMixin
from .scheduler import SchedulerMixin
from .crawler import CrawlerMixin, DEFAULT_MAX_PAGES

from .rules import configured_interval, INTERVAL_PRESETS

# 解析与渲染入口在这里统一再导出：插件内部经由 mixin 调用，
# 自动化测试和外部脚本可以直接 from main import parse_page 复用同一套实现。
from .parser import (parse_page, parse_articles, next_page, structured_articles,
                     ajax_list_spec, json_list_url, article_metadata, _same_site)
from .rules import render_notice

__all__ = [
    'SchoolNotices', 'migrate_settings_layout',
    'parse_page', 'parse_articles', 'next_page', 'structured_articles',
    'ajax_list_spec', 'json_list_url', 'article_metadata', 'public_page_reason',
    'render_notice', 'rule_selector', 'matches', 'configured_interval', '_same_site',
]

def migrate_settings_layout(config):
    """只迁移设置页的显示方式，保留计时、筛选与消息内容。"""
    try:
        version = int(config.get('_settings_version', 0))
    except (TypeError, ValueError):
        version = 0
    if version >= 1:
        return
    try:
        seconds = max(60, int(config.get('interval_seconds', 180)))
    except (TypeError, ValueError):
        seconds = 180
    config['interval_preset'] = next((name for name, value in INTERVAL_PRESETS.items() if value == seconds), '自定义')
    config['show_advanced'] = (config.get('max_pages', DEFAULT_MAX_PAGES) != DEFAULT_MAX_PAGES
                               or config.get('pending_expiry_hours', 168) != 168)
    for rule in config.get('subscriptions', []):
        advanced = rule.get('advanced', {})
        custom = (bool(rule.get('exclude'))
                  or rule.get('source', '') not in ('', rule.get('name', ''))
                  or rule.get('message_template', '') not in ('', '【{source}】{title}\n{url}')
                  or bool(advanced.get('selector'))
                  or not advanced.get('complete_metadata', True))
        rule['show_more'] = custom
    config['_settings_version'] = 1


@register("astrbot_plugin_school_notices", "Sconance", "网站栏目订阅、标题筛选与自定义多群推送", "1.6.8")
class SchoolNotices(CrawlerMixin, TargetsMixin, DeliveryMixin, SchedulerMixin, Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        migrate_settings_layout(self.config)
        self.path = StarTools.get_data_dir("astrbot_plugin_school_notices") / "state.json"
        # 损坏的状态不静默重置，以免重复推送或丢失待发送通知。
        self.store = StateStore(self.path)
        self.state = self.store.load(include_sent=False, include_sources=False)
        self.lock = asyncio.Lock()
        self.task = None
        self.status = {}
        self.metrics = self.state.setdefault("metrics", {})
        self._stopping = False
        self.group_choices = self.state.get("groups", {})
        self.active_groups = self.state.get('active_groups', dict(self.group_choices))
        self.page_soups = {}
        self._background_tasks = set()
        self.state.setdefault('sent', {})
        self.state.setdefault('schema_version', SCHEMA_VERSION)
        used = set()
        for rule in self.config.get('subscriptions', []):
            if not rule.get('id') or rule['id'] in used:
                rule['id'] = uuid.uuid4().hex
            used.add(rule['id'])
            if 'selector' in rule:
                old_selector = str(rule.pop('selector') or '')
                # 常用内置选择器切换为自动识别，其余自定义选择器保留为高级覆盖。
                selector = '' if old_selector in ('a.news-title', 'ul.listul a[href]', 'a[href]') else old_selector
                advanced = rule.setdefault('advanced', {})
                if not advanced.get('selector'):
                    advanced['selector'] = selector
                old_key = hashlib.sha256((rule['url'] + '|' + old_selector).encode()).hexdigest()
                new_key = self.source_key(rule)
                if old_key != new_key and old_key in self.state['sources']:
                    history = set(self.state['sources'].get(new_key, [])) | set(self.state['sources'][old_key])
                    self.state['sources'][new_key] = sorted(history)
                    self.state['sources'].pop(old_key, None)
                    self.store.rename_source(old_key, new_key)
            # 兼容上一版分开的官方平台配置，统一存入接收群聊。
            if rule.get('official_group_openids'):
                try:
                    rule['targets'] = sorted(set(rule.get('targets', [])) | official_origins(rule))
                    rule.pop('official_group_openids', None)
                    rule.pop('official_platform_id', None)
                except ValueError:
                    pass
        self.config.save_config()
        if self.state.get('storage_version', 0) < 1:
            baseline = self.state.setdefault('baseline_sources', {})
            for rule in self.rules():
                key = self.source_key(rule)
                if key in self.state['sources']:
                    baseline.setdefault(key, {'home_recorded': False, 'started_at': time.time()})
            self.state['storage_version'] = 1
        if self.state.get('storage_version', 0) < 2:
            baseline = self.state.setdefault('baseline_sources', {})
            starts = self.state.setdefault('publication_starts', {})
            started_at = time.time()
            self.state['pending'].clear()
            self.state['deferred'] = {}
            for rule in self.rules():
                key = self.source_key(rule)
                if key in self.state['sources']:
                    baseline[key] = {'home_recorded': False, 'started_at': time.time()}
                    starts[key] = started_at
            self.state['storage_version'] = 2
        starts = self.state.setdefault('publication_starts', {})
        for rule in self.rules():
            starts.setdefault(self.source_key(rule), time.time())
        self.state['schema_version'] = SCHEMA_VERSION
        for item in self.state['pending'].values():
            item.setdefault('created_at', time.time())
            item.setdefault('rule_ids', [r['id'] for r in self.config.get('subscriptions', []) if r['name'] == item.get('source')])
        for key, item in list(self.state['pending'].items()):
            if not is_recent_publication(item['article'].get('date')):
                self.state['pending'].pop(key, None)
        for key, item in list(self.state.get('deferred', {}).items()):
            if not is_recent_publication(item['article'].get('date')):
                self.state['deferred'].pop(key, None)
        self.save()

    async def initialize(self):
        await self.refresh_groups()
        self.task = asyncio.create_task(self.watch())
        logger.info("[学校通知] 已启动；首次检查只建档，未配置接收会话时不推送。")

    def save(self):
        if not hasattr(self, 'store'):
            self.store = StateStore(self.path)
        for source, article in list(self.state.get('latest', {}).items()):
            if not is_recent_publication(article.get('date')):
                self.state['latest'].pop(source, None)
        self.store.save(self.state)
        for source in self.state['sources']:
            self.state['sources'][source] = []
        self.state['article_versions'] = {}
        self.state['sent'].clear()

    def schedule_group_refresh(self):
        """后台补齐群列表；失败只记日志，不影响消息处理。"""
        tasks = getattr(self, '_background_tasks', None)
        if tasks is None:
            tasks = self._background_tasks = set()

        async def run():
            try:
                await self.refresh_groups(force=False)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception('[学校通知] 后台刷新群列表失败')

        task = asyncio.create_task(run())
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return task

    def rules(self):
        # 接收群逐个校验；一个无效群不应停用整个栏目。
        return [r for r in self.config.get('subscriptions', []) if r.get('enabled', True)]

    @staticmethod
    def source_key(rule):
        # 改关键词不重新补发旧文章；不同栏目各自建档。
        return hashlib.sha256((rule["url"] + "|" + rule_selector(rule)).encode()).hexdigest()

    def http(self):
        if not hasattr(self, '_http'):
            self._http = PublicFetcher()
        return self._http

    def remember_soup(self, url, soup):
        """缓存本次抓取的解析结果，供 parse_page / next_page 复用。"""
        soups = getattr(self, 'page_soups', None)
        if soups is None:
            soups = self.page_soups = {}
        if len(soups) >= 16:
            soups.clear()
        soups[url] = soup

    def page_soup(self, url):
        return getattr(self, 'page_soups', {}).get(url)

    async def fetch_page(self, url, headers=None):
        meta = {}
        raw, final_url = await self.http().request(url, extra_headers=headers, meta=meta)
        response_headers = meta.get('headers')
        if response_headers is not None:
            # 缓存校验值（ETag/Last-Modified），下一轮用它做条件请求。
            store = getattr(self, 'response_headers', None)
            if store is None:
                store = self.response_headers = {}
            if len(store) >= 1000:
                store.clear()
            store[url] = response_headers
        # 公开 JSON 名单不是网页，不做 HTML 解析；网页则解析一次供后续复用。
        head = bytes(raw[:512]) if isinstance(raw, (bytes, bytearray)) else str(raw)[:512]
        is_json = head.lstrip()[:1] in (b'{', b'[', '{', '[')
        soup = None
        if not is_json:
            soup = await self.offload(_soup, raw)
            reason = public_page_reason(soup)
            if reason:
                from .fetcher import AccessRestricted
                raise AccessRestricted(reason)
        if not hasattr(self, 'response_urls'):
            self.response_urls = {}
        if len(self.response_urls) >= 1000:
            self.response_urls.clear()
        self.response_urls[url] = final_url
        if soup is not None:
            self.remember_soup(url, soup)
        return raw

    async def preview_articles(self, rule):
        import copy
        preview = copy.copy(self)
        preview._http = self.http()
        preview.state = {'sources': {}, 'pending': {}, 'sent': {}}
        preview.parsing_status = {}
        preview.response_urls = {}
        preview.home_links = {}
        preview.metadata_pending = set()
        preview.page_soups = {}
        preview.response_headers = {}
        articles = await preview.fetch(rule)
        return articles, preview.parsing_status.get(rule.get('id', rule['name']), {})

    async def _fetch_page_once(self, url):
        return (await self.http().request_once(url))[0]

    async def dynamic_payload(self, endpoint, form, referer):
        raw, _ = await self.http().request(endpoint, method='POST', data=form, referer=referer)
        return decode_json(raw)

    async def _dynamic_payload_once(self, endpoint, form, referer):
        return decode_json((await self.http().request_once(endpoint, method='POST', data=form, referer=referer))[0])

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def direct_command(self, event: AstrMessageEvent):
        """管理订阅、预览通知和查看运行状态。"""
        # 官方平台不提供完整群列表，从收到的群消息中收集可选接收群。
        origin = event.unified_msg_origin
        parts = origin.split(':', 2)
        gid = str(event.get_group_id() or '')
        if gid and len(parts) == 3:
            origin = f'{parts[0]}:GroupMessage:{gid}'
            parts = origin.split(':', 2)
        if len(parts) == 3 and parts[1] == 'GroupMessage':
            platforms = self.context.platform_manager.platform_insts
            official = any(p.meta().id == parts[0] and p.meta().name == 'qq_official' for p in platforms)
            if official and origin not in self.active_groups.values():
                label = f'官方群（{parts[2]}） · {parts[0]}'
                async with self.lock:
                    self.group_choices[label] = origin
                    self.active_groups[label] = origin
                    self.save()
                self.sync_group_options()
                # 补齐群列表要几秒到十几秒，放到后台，消息处理不必等它。
                self.schedule_group_refresh()
        text = event.get_message_str().strip()
        # 只接受带子命令的写法；裸“学校通知”不再当成命令，避免误触发。
        matched = re.match(r"^/?学校通知\s+(\S.*)$", text)
        if not matched:
            return
        if not event.is_admin():
            return
        event.stop_event()
        parts = matched.group(1).split(maxsplit=1)
        action = parts[0]
        name = parts[1].strip() if len(parts) > 1 else ""
        async for result in self.command(event, action, name):
            yield result

    async def command(self, event: AstrMessageEvent, action: str = "状态", name: str = ""):
        """学校通知 状态/检查/预览/订阅/退订 [订阅名称]。"""
        if action in ("订阅", "退订"):
            candidates = [r for r in self.config.get('subscriptions', []) if action == '退订' or r.get('enabled', True)]
            selected = [r for r in candidates if not name or name == r["name"]]
            if not selected:
                yield event.plain_result("未找到订阅名称，请先发送 学校通知 状态。")
                return
            async with self.lock:
                for rule in selected:
                    targets = rule.setdefault("targets", [])
                    origin = event.unified_msg_origin
                    get_group = getattr(event, 'get_group_id', None)
                    gid = str(get_group() or '') if get_group else ''
                    if gid:
                        origin = f"{origin.split(':', 1)[0]}:GroupMessage:{gid}"
                    if gid:
                        # 群内绑定提供确切平台，可补全此前无法唯一识别的裸标识。
                        targets = [origin if str(value).strip() == gid else value for value in targets]
                        rule['targets'] = targets
                    if action == "订阅" and origin not in self.targets(rule):
                        label = next((k for k, v in self.active_groups.items() if v == origin), origin)
                        targets.append(label)
                    elif action == "退订":
                        rule['targets'] = [t for t in targets if not self.target_is(t, origin)]
                        pid = str(rule.get('official_platform_id', '')).strip()
                        rule['official_group_openids'] = [value for value in rule.get('official_group_openids', [])
                            if f'{pid}:GroupMessage:{str(value).strip()}' != origin]
                    rule['targets'] = self.normalized_targets(rule['targets'])
                self.config.save_config()
                if self.clean_pending():
                    self.save()
            yield event.plain_result(f"已为当前会话{action}：" + "、".join(r["name"] for r in selected))
        elif action == "检查":
            if not self.config.get("enabled", True):
                yield event.plain_result("总开关已关闭，请先在配置页启用。")
                return
            ran = await self.check()
            prefix = '' if ran is not False else '上一轮检查仍在进行，以下是上次结果。\n\n'
            yield event.plain_result(prefix + self.latest_digest())
        elif action == '测试':
            selected = [r for r in self.rules() if not name or r['name'] == name]
            targets = {target for rule in selected for target in self.targets(rule)}
            if not targets:
                yield event.plain_result('没有配置接收目标，请先选择接收群聊，或在目标群发送 学校通知 订阅。')
                return
            for target in sorted(targets):
                try:
                    await self.send_notice(target, '【网站通知订阅】推送测试成功。')
                    yield event.plain_result(f'测试成功：{target}')
                except Exception as exc:
                    yield event.plain_result(f'测试失败：{target}\n{type(exc).__name__}: {exc}')
        elif action == "预览":
            if name and not any(rule['name'] == name for rule in self.rules()):
                yield event.plain_result('未找到订阅名称，请先发送 学校通知 状态。')
                return
            for rule in self.rules():
                if name and name != rule["name"]:
                    continue
                try:
                    articles, detected = await self.preview_articles(rule)
                    hits = [a for a in articles if matches(a["title"], rule)]
                    summary = f"识别：{detected.get('mode', '')} · {detected.get('region', '')}"
                    notes = [detected.get('metadata'), detected.get('pagination')]
                    if any(notes):
                        summary += '\n' + '；'.join(note for note in notes if note)
                    lines = [f"{a['date'] + ' ' if a['date'] else ''}{a['title']}\n{a['url']}" for a in hits[:5]]
                    yield event.plain_result(f"【{rule['name']}】{summary}\n读取{len(articles)}条，命中{len(hits)}条（最多展示5条）\n" + ("\n\n".join(lines) or "当前页没有匹配标题。"))
                except Exception as exc:
                    yield event.plain_result(f"{rule['name']} 读取失败：{exc}")
        else:
            yield event.plain_result(self.describe())

    def latest_digest(self):
        """检查指令的回报：保持紧凑的单行列表，每个栏目给最新一条。"""
        lines = [f"学校通知：{'开启' if self.config.get('enabled', True) else '关闭'}，间隔约{configured_interval(self.config)}秒"]
        for rule in self.rules():
            key = self.source_key(rule)
            item = self.state.get('latest', {}).get(key)
            status = self.status.get(key, '')
            if item:
                date = f"（{item['date']}）" if item.get('date') else ''
                line = f"{rule['name']}：{item['title']}{date}"
                if status.startswith('失败'):
                    line += '（本次检查失败，以上为上次结果）'
                lines.append(line)
            elif status.startswith('失败'):
                detail = re.fullmatch(r'失败\[([^\]]+)\]：(.*)', status, re.S)
                category, message = (detail[1], detail[2]) if detail else ('', status)
                lines.append(f"{rule['name']}：检查失败（{category}）：{message[:40]}")
            else:
                lines.append(f"{rule['name']}：尚未检查")
        lines.append("管理员在目标群发送 学校通知 订阅 即可接收已启用订阅；学校通知 预览 可测试筛选。")
        return '\n'.join(lines)

    def describe(self):
        lines = [f"学校通知：{'开启' if self.config.get('enabled', True) else '关闭'}，间隔约{configured_interval(self.config)}秒"]
        for rule in self.rules():
            try:
                total = len(self.targets(rule))
                key = self.source_key(rule)
                lines.append(f"{rule['name']}：{total}个接收会话；{self.status.get(key, '等待检查')}")
                metric = self.state.get('metrics', {}).get(key, {})
                if metric:
                    from datetime import datetime
                    stamp = metric.get('last_success')
                    success = datetime.fromtimestamp(stamp).astimezone().strftime('%m-%d %H:%M:%S') if stamp else '尚无'
                    lines.append(f"最近成功：{success}；连续失败{metric.get('failures', 0)}次；耗时{metric.get('duration', 0)}秒")
            except ValueError as exc:
                lines.append(f"{rule['name']}：配置错误：{exc}")
        lines.append("管理员在目标群发送 学校通知 订阅 即可接收已启用订阅；学校通知 预览 可测试筛选。")
        baselines = len(self.state.get('baseline_sources', {}))
        if baselines:
            lines.append(f'升级历史建档：{baselines}个栏目，旧通知不补发')
        deferred = len(self.state.get('deferred', {}))
        if deferred:
            lines.append(f'等待目标解析或标题补全：{deferred}条')
        expired = self.state.get('queue_events', {}).get('expired', 0)
        if expired:
            lines.append(f'超过保留期限的暂存通知：{expired}条')
        errors = [item['last_error'] for item in self.state['pending'].values() if item.get('last_error')]
        if errors:
            lines.append('最近发送异常：' + errors[-1][:250])
        for rule in self.rules():
            for error in self.target_details(rule)[1]:
                lines.append(f"{rule['name']}：接收目标待修正：{error}")
        return "\n".join(lines)

    async def terminate(self):
        self._stopping = True
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass

        if hasattr(self, '_http'):
            await self._http.close()
        async with self.lock:
            self.save()
