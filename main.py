"""学校栏目订阅：精确标题筛选、首次建档、逐目标确认及失败重试。"""
import asyncio
import hashlib
import json
import re
import time
import uuid
from urllib.parse import urljoin, urlsplit, parse_qs

import aiohttp
from bs4 import BeautifulSoup
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools, register


def parse_articles(raw: bytes, url: str, selector: str) -> list[dict]:
    """只读取栏目中的文章链接，不把导航、翻页当作新闻。"""
    soup = BeautifulSoup(raw, "html.parser")
    articles = {}
    for anchor in soup.select(selector):
        link = urljoin(url, anchor.get("href", ""))
        if urlsplit(link).netloc != urlsplit(url).netloc:
            continue
        parts = urlsplit(link)
        query = parse_qs(parts.query)
        if parts.path.endswith('/nr.jsp') and query.get('wbnewsid') and query.get('wbtreeid'):
            category, article = query['wbtreeid'][0], query['wbnewsid'][0]
            if not category.isdigit() or not article.isdigit():
                continue
            link = f"{parts.scheme}://{parts.netloc}/info/{category}/{article}.htm"
        elif re.fullmatch(r"/info/\d+/\d+\.htm", parts.path):
            link = f"{parts.scheme}://{parts.netloc}{parts.path}"
        else:
            continue
        title = (anchor.get("title") or anchor.get_text(" ", strip=True)).strip()
        if not title:
            continue
        surrounding = anchor.parent.get_text(" ", strip=True)
        date = re.search(r"20\d{2}[-./年]\d{1,2}[-./月]\d{1,2}", surrounding)
        articles[link] = {"title": title, "url": link, "date": date.group() if date else ""}
    if not articles:
        raise ValueError("栏目未解析出文章，可能是网站改版或返回了验证页；不会更新历史记录")
    return list(articles.values())


def next_page(raw: bytes, url: str) -> str | None:
    soup = BeautifulSoup(raw, 'html.parser')
    for a in soup.select('a[href]'):
        if a.get_text(strip=True) in ('下页', '下一页', '下一页>') or 'next' in a.get('rel', []):
            link = urljoin(url, a['href'])
            if urlsplit(link).netloc == urlsplit(url).netloc and link != url:
                return link
    return None


def matches(title: str, rule: dict) -> bool:
    words = [str(w).strip() for w in rule.get("keywords", []) if str(w).strip()]
    excluded = [str(w).strip() for w in rule.get("exclude", []) if str(w).strip()]
    return (not words or any(w in title for w in words)) and not any(w in title for w in excluded)


def render_notice(rule: dict, article: dict) -> str:
    """仅替换约定占位符，其他括号或文字原样保留。"""
    text = rule.get("message_template") or "【{source}】{title}\n{url}"
    values = dict(source=rule.get("source") or rule["name"], title=article["title"],
                  url=article["url"], date=article.get("date", ""), subscription=rule["name"])
    return re.sub(r"\{(source|title|url|date|subscription)\}", lambda m: values[m[1]], text)


def official_origins(rule: dict) -> set[str]:
    """每个官方群OpenID只属于指定机器人平台，不与QQ群号混用。"""
    entries = rule.get('official_group_openids', [])
    if not isinstance(entries, list):
        raise ValueError('官方群OpenID请逐条添加')
    openids = {str(value).strip() for value in entries if str(value).strip()}
    if not openids:
        return set()
    platform_id = str(rule.get('official_platform_id', '')).strip()
    if not platform_id or ':' in platform_id or any(c.isspace() for c in platform_id):
        raise ValueError('填写官方群OpenID时，请选择对应的官方机器人平台ID')
    if any(not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value) for value in openids):
        raise ValueError('官方群OpenID格式不正确，请填写群OpenID本身')
    return {f'{platform_id}:GroupMessage:{value}' for value in openids}


@register("astrbot_plugin_school_notices", "Sconance", "网站栏目订阅、标题筛选与自定义多群推送", "1.3.1")
class SchoolNotices(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.path = StarTools.get_data_dir("astrbot_plugin_school_notices") / "state.json"
        # 损坏的状态不静默重置，以免重复推送或丢失待发送通知。
        self.state = json.loads(self.path.read_text("utf-8")) if self.path.exists() else {"sources": {}, "pending": {}}
        self.lock = asyncio.Lock()
        self.task = None
        self.status = {}
        self.group_choices = self.state.get("groups", {})
        self.active_groups = self.state.get('active_groups', dict(self.group_choices))
        self.state.setdefault('sent', {})
        used = set()
        for rule in self.config.get('subscriptions', []):
            if not rule.get('id') or rule['id'] in used:
                rule['id'] = uuid.uuid4().hex
            used.add(rule['id'])
            # 兼容上一版分开的官方平台配置，统一存入接收群聊。
            if rule.get('official_group_openids'):
                try:
                    rule['targets'] = sorted(set(rule.get('targets', [])) | official_origins(rule))
                    rule.pop('official_group_openids', None)
                    rule.pop('official_platform_id', None)
                except ValueError:
                    pass
        self.config.save_config()
        for item in self.state['pending'].values():
            item.setdefault('created_at', time.time())
            item.setdefault('rule_ids', [r['id'] for r in self.config.get('subscriptions', []) if r['name'] == item.get('source')])
        self.save()

    async def initialize(self):
        await self.refresh_groups()
        self.task = asyncio.create_task(self.watch())
        logger.info("[学校通知] 已启动；首次检查只建档，未配置接收会话时不推送。")

    def save(self):
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), "utf-8")
        temporary.replace(self.path)

    def rules(self):
        # 接收群逐个校验；一个无效群不应停用整个栏目。
        return [r for r in self.config.get('subscriptions', []) if r.get('enabled', True)]

    def resolve_target(self, value):
        """所有添加入口共用：群号/OpenID、旧标签和旧会话统一解析。"""
        value = str(value).strip()
        origin = self.group_choices.get(value, value)
        if len(origin.split(':', 2)) == 3:
            return origin
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', origin):
            raise ValueError(f'接收群格式不正确：{value}')
        known = {v for v in self.group_choices.values()
                 if v.split(':', 2)[-1] == origin}
        if len(known) == 1:
            return next(iter(known))
        if len(known) > 1:
            raise ValueError(f'有多个机器人连接群 {origin}，请在目标群发送 学校通知 订阅')
        manager = getattr(self.context, 'platform_manager', None)
        platforms = getattr(manager, 'platform_insts', [])
        kind = 'aiocqhttp' if origin.isdigit() else 'qq_official'
        candidates = [p for p in platforms if p.meta().name == kind]
        if len(candidates) != 1:
            raise ValueError(f'无法确定群 {origin} 对应的机器人，请在目标群发送 学校通知 订阅')
        return f'{candidates[0].meta().id}:GroupMessage:{origin}'

    def normalized_targets(self, values):
        labels = {origin: label for label, origin in self.active_groups.items()}
        result = set()
        for value in values:
            if not str(value).strip():
                continue
            try:
                origin = self.resolve_target(value)
                result.add(labels.get(origin, origin))
            except ValueError:
                result.add(str(value).strip())  # 保留输入，供用户修正。
        return sorted(result)

    def target_details(self, rule):
        targets, errors = set(), []
        for value in rule.get('targets', []):
            if not value:
                continue
            try:
                targets.add(self.resolve_target(value))
            except ValueError as exc:
                errors.append(str(exc))
        try:
            targets.update(official_origins(rule))
        except ValueError as exc:
            errors.append(str(exc))
        return targets, errors

    def targets(self, rule):
        return self.target_details(rule)[0]

    def target_is(self, value, origin):
        try:
            return self.resolve_target(value) == origin
        except ValueError:
            return False

    async def refresh_groups(self):
        """从已连接的 OneBot 读取群名和群号，给原生设置页提供多选项。"""
        choices = dict(self.group_choices)
        connected = {p.meta().id for p in self.context.platform_manager.platform_insts if p.meta().name in ('aiocqhttp', 'qq_official')}
        active = {label: origin for label, origin in self.active_groups.items() if origin.split(':', 1)[0] in connected}
        for platform in self.context.platform_manager.platform_insts:
            if platform.meta().name != "aiocqhttp":
                continue
            try:
                groups = await asyncio.wait_for(platform.get_client().api.call_action("get_group_list"), 12)
                if isinstance(groups, dict):
                    groups = groups.get("data", [])
                # 请求成功才替换该平台列表；失败时保留上次成功结果。
                if not isinstance(groups, list):
                    raise ValueError('群列表响应格式不正确')
                fresh = {}
                for group in groups:
                    gid = str(group["group_id"])
                    origin = f"{platform.meta().id}:GroupMessage:{gid}"
                    label = f"{group.get('group_name', gid)}（{gid}） · {platform.meta().id}"
                    # 保留已保存的旧标签映射，群改名后也能继续推送。
                    choices[label] = origin
                    fresh[label] = origin
                active = {label: origin for label, origin in active.items() if origin.split(':', 1)[0] != platform.meta().id}
                active.update(fresh)
            except Exception as exc:
                logger.warning(f"[学校通知] 获取群列表失败，保留缓存：{exc}")
        self.group_choices = choices
        self.active_groups = active
        # 把旧群名标签换成当前标签，退群目标保留原始ID便于识别和取消。
        by_origin = {origin: label for label, origin in active.items()}
        changed = False
        for rule in self.config.get('subscriptions', []):
            try:
                targets = self.normalized_targets(rule.get('targets', []))
            except ValueError:
                # 无法唯一确定时保留输入，在状态中说明，不猜测发送对象。
                continue
            if targets != rule.get('targets', []):
                rule['targets'] = targets
                changed = True
        if changed:
            self.config.save_config()
        self.state["groups"] = choices
        self.state['active_groups'] = active
        self.save()
        schema = getattr(self.config, "schema", None)
        if schema:
            schema["subscriptions"]["templates"]["column"]["items"]["targets"]["options"] = sorted(active)

    @staticmethod
    def source_key(rule):
        # 改关键词不重新补发旧文章；不同栏目各自建档。
        return hashlib.sha256((rule["url"] + "|" + rule.get("selector", "a[href]")).encode()).hexdigest()

    async def fetch_page(self, url):
        """仅重试暂时性网络错误；解析与普通HTTP错误直接交给上层报告。"""
        for attempt in range(1, 4):
            try:
                raw = await self._fetch_page_once(url)
                if attempt > 1:
                    logger.info(f"[学校通知] 网站请求已恢复：{url}，第{attempt}次尝试成功")
                return raw
            except (asyncio.TimeoutError, aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, aiohttp.ClientResponseError) as exc:
                if isinstance(exc, aiohttp.ClientResponseError) and exc.status not in (408, 429, 500, 502, 503, 504):
                    raise
                reason = '请求超过25秒未完成' if isinstance(exc, asyncio.TimeoutError) else f'{type(exc).__name__}: {exc}'
                if attempt == 3:
                    raise RuntimeError(f'网站暂时无法访问：{url}；{reason}；已尝试3次，下轮自动重试，原有记录保留') from exc
                logger.debug(f"[学校通知] 网站请求暂时失败：{url}；{reason}；准备第{attempt + 1}次尝试")
                await asyncio.sleep(attempt)

    async def _fetch_page_once(self, url):
        if urlsplit(url).scheme not in ("http", "https"):
            raise ValueError("栏目地址必须是 HTTP 或 HTTPS")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25), trust_env=False) as session:
            async with session.get(url, headers={"User-Agent": "Mozilla/5.0 AstrBot-SchoolNotices/1.0"}) as response:
                response.raise_for_status()
                if response.content_length and response.content_length > 4_000_000:
                    raise ValueError("栏目页面过大")
                chunks = []
                size = 0
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > 4_000_000:
                        raise ValueError("栏目页面过大")
                    chunks.append(chunk)
                raw = b"".join(chunks)
        return raw

    async def send_notice(self, target: str, message: str):
        """官方群主动消息直接检查API回执，避免适配器静默跳过后误报成功。"""
        platform_id, kind, session_id = target.split(':', 2)
        platforms = getattr(getattr(self.context, 'platform_manager', None), 'platform_insts', [])
        platform = next((p for p in platforms if p.meta().id == platform_id), None)
        if platform is not None and platform.meta().name == 'qq_official' and kind == 'GroupMessage':
            result = await asyncio.wait_for(platform.get_client().api.post_group_message(
                group_openid=session_id, msg_type=0, content=message,
            ), timeout=30)
            # SDK正常响应含消息ID；无ID、错误码、空响应均保留任务等待重试。
            message_id = result.get('id') if isinstance(result, dict) else getattr(result, 'id', None)
            if not message_id or (isinstance(result, dict) and result.get('code') not in (None, 0)):
                code = result.get('code', '无消息ID') if isinstance(result, dict) else '无消息ID'
                raise RuntimeError(f'QQ官方平台未确认发送成功：{code}')
            return
        result = await self.context.send_message(target, MessageChain().message(message))
        if result is False:
            raise RuntimeError('平台未找到或返回发送失败')

    async def fetch(self, rule, seen=None):
        url = rule['url'].strip()
        articles = {}
        visited = set()
        limit = max(1, min(50, int(self.config.get('max_pages', 10))))
        # 首次建档只读首页；之后沿下一页补查，直到列表末尾遇到已知文章。
        for _ in range(limit if seen else 1):
            if url in visited:
                break
            visited.add(url)
            raw = await self.fetch_page(url)
            page = parse_articles(raw, url, rule.get('selector', 'a[href]'))
            articles.update({a['url']: a for a in page})
            if not seen or page[-1]['url'] in seen:
                break
            following = next_page(raw, url)
            if not following:
                break
            url = following
        else:
            logger.warning(f"[学校通知] {rule['name']} 达到补查页数上限{limit}，建议提高上限或缩短检查间隔")
        return list(articles.values())

    def clean_pending(self):
        """设置变化后立即重新校验待发任务，不恢复已取消的旧消息。"""
        rules = {r['id']: r for r in self.rules()}
        ttl = max(1, int(self.config.get('pending_expiry_hours', 168))) * 3600
        for key, item in list(self.state['pending'].items()):
            owners = [rid for rid in item.get('rule_ids', []) if rid in rules
                      and (item['target'] in self.targets(rules[rid]) or self.target_details(rules[rid])[1])
                      and matches(item['article']['title'], rules[rid])]
            if not owners or time.time() - item['created_at'] > ttl:
                del self.state['pending'][key]
            else:
                item['rule_ids'] = owners

    async def check(self):
        async with self.lock:
            rules = self.rules()
            self.clean_pending()
            self.save()
            # 同源多个规则共用一次请求，避免先后更新历史导致后面的规则漏发。
            sources = {}
            for rule in rules:
                sources.setdefault(self.source_key(rule), []).append(rule)
            for key, group in sources.items():
                rule = group[0]
                try:
                    previous = self.state["sources"].get(key)
                    seen = set(previous or [])
                    articles = await self.fetch(rule, seen)
                    added = [a for a in articles if a["url"] not in seen]
                    if previous is not None:
                        for current in group:
                            targets = self.targets(current)
                            for article in reversed(added):
                                if not matches(article["title"], current):
                                    continue
                                for target in targets:
                                    delivery = hashlib.sha256((article["url"] + "|" + target).encode()).hexdigest()
                                    if delivery in self.state['sent']:
                                        continue
                                    item = self.state["pending"].setdefault(delivery, {"target": target, "article": article, "rule_ids": [], "created_at": time.time(), "attempts": 0})
                                    if current['id'] not in item['rule_ids']:
                                        item['rule_ids'].append(current['id'])
                    self.state["sources"][key] = sorted(seen | {a["url"] for a in articles})
                    self.status[key] = f"成功：{len(articles)}条，{'首次建档' if previous is None else str(len(added))+'条新文章'}"
                    self.save()
                    logger.info(f"[学校通知] {rule['name']} {self.status[key]}")
                except Exception as exc:
                    self.status[key] = f"失败：{type(exc).__name__}: {exc}"
                    logger.warning(f"[学校通知] {rule.get('name')} {self.status[key]}")
            allowed = {t for r in rules for t in self.targets(r)}
            for delivery, item in list(self.state["pending"].items()):
                if item["target"] not in allowed or item.get("next_retry", 0) > time.time():
                    continue
                article = item["article"]
                rule = next((r for r in rules if r['id'] in item['rule_ids'] and item["target"] in self.targets(r)), None)
                if rule is None:
                    continue
                message = render_notice(rule, article)
                try:
                    await self.send_notice(item['target'], message)
                    del self.state["pending"][delivery]
                    self.state['sent'][delivery] = time.time()
                    logger.info(f"[学校通知] 推送成功：{article['title']}")
                except Exception as exc:
                    item['last_error'] = f'{type(exc).__name__}: {exc}'
                    item["attempts"] += 1
                    item["next_retry"] = time.time() + min(3600, 60 * 2 ** min(item["attempts"], 6))
                    logger.warning(f"[学校通知] 推送失败，保留重试：{exc}")
                self.save()

    async def watch(self):
        while True:
            try:
                # 总开关关闭时仍清理已取消的待发任务和刷新群选项。
                async with self.lock:
                    await self.refresh_groups()
                    self.clean_pending()
                    self.save()
                if self.config.get("enabled", True):
                    await self.check()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[学校通知] 检查任务异常，下轮继续")
            try:
                interval = max(60, int(self.config.get("interval_seconds", 180)))
            except (ValueError, TypeError):
                interval = 180
            await asyncio.sleep(interval)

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
                async with self.lock:
                    label = f'官方群（{parts[2]}） · {parts[0]}'
                    self.group_choices[label] = origin
                    self.active_groups[label] = origin
                    await self.refresh_groups()
        text = event.get_message_str().strip()
        if not re.match(r"^/?学校通知(?:\s|$)", text):
            return
        if not event.is_admin():
            return
        event.stop_event()
        parts = re.sub(r"^/?学校通知", "", text, count=1).strip().split(maxsplit=1)
        action = parts[0] if parts else "状态"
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
                self.clean_pending()
                self.save()
            yield event.plain_result(f"已为当前会话{action}：" + "、".join(r["name"] for r in selected))
        elif action == "检查":
            if not self.config.get("enabled", True):
                yield event.plain_result("总开关已关闭，请先在配置页启用。")
                return
            await self.check()
            yield event.plain_result(self.describe())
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
            for rule in self.rules():
                if name and name != rule["name"]:
                    continue
                try:
                    articles = await self.fetch(rule)
                    hits = [a for a in articles if matches(a["title"], rule)]
                    lines = [f"{a['title']}\n{a['url']}" for a in hits[:5]]
                    yield event.plain_result(f"【{rule['name']}】读取{len(articles)}条，命中{len(hits)}条（最多展示5条）\n" + ("\n\n".join(lines) or "当前页没有匹配标题。") + "\n预览不修改记录，也不发送到订阅群。")
                except Exception as exc:
                    yield event.plain_result(f"{rule['name']} 读取失败：{exc}")
        else:
            yield event.plain_result(self.describe())

    def describe(self):
        lines = [f"学校通知：{'开启' if self.config.get('enabled', True) else '关闭'}，间隔{max(60, int(self.config.get('interval_seconds', 180)))}秒"]
        for rule in self.rules():
            try:
                total = len(self.targets(rule))
                lines.append(f"{rule['name']}：{total}个接收会话；{self.status.get(self.source_key(rule), '等待检查')}")
            except ValueError as exc:
                lines.append(f"{rule['name']}：配置错误：{exc}")
        lines.append(f"待发送/重试：{len(self.state['pending'])}条\n管理员在目标群发送 学校通知 订阅 即可接收已启用订阅；学校通知 预览 可测试筛选。")
        errors = [item['last_error'] for item in self.state['pending'].values() if item.get('last_error')]
        if errors:
            lines.append('最近发送异常：' + errors[-1][:250])
        for rule in self.rules():
            for error in self.target_details(rule)[1]:
                lines.append(f"{rule['name']}：接收目标待修正：{error}")
        return "\n".join(lines)

    async def terminate(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
