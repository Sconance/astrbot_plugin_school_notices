"""Confirmed per-target delivery, durable queue and retry processing."""
import asyncio
import hashlib
import time
from astrbot.api import logger
from astrbot.api.event import MessageChain
from .rules import matches, render_notice
from .publication import is_recent_publication, normalize_publication_date

class DeliveryMixin:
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
        if platform is not None and platform.meta().name == 'aiocqhttp' and kind in ('GroupMessage', 'FriendMessage'):
            action = 'send_group_msg' if kind == 'GroupMessage' else 'send_private_msg'
            parameter = 'group_id' if kind == 'GroupMessage' else 'user_id'
            result = await asyncio.wait_for(platform.get_client().api.call_action(
                action, **{parameter: int(session_id), 'message': [{'type': 'text', 'data': {'text': message}}]}), timeout=30)
            payload = result.get('data', result) if isinstance(result, dict) else None
            if (not isinstance(payload, dict) or not payload.get('message_id')
                    or result.get('retcode', 0) != 0 or result.get('status', 'ok') == 'failed'):
                raise RuntimeError('OneBot未确认发送成功')
            return
        result = await asyncio.wait_for(self.context.send_message(target, MessageChain().message(message)), timeout=30)
        if result is False:
            raise RuntimeError('平台未找到或返回发送失败')

    def target_state(self, rule, target):
        """判断待发任务的目标当前属于哪种状态。

        True 仍在订阅内、False 已确定不再订阅、None 暂时无法解析（例如群列表
        尚未就绪），后者不能直接删掉，否则会丢通知。
        """
        try:
            if target in self.targets(rule):
                return True
        except (ValueError, KeyError):
            return None
        try:
            self.resolve_target(target)
        except ValueError:
            return None
        return False

    def clean_pending(self):
        """设置变化后立即重新校验待发任务，不恢复已取消的旧消息。

        返回是否有改动，调用方据此决定要不要落盘。
        """
        rules = {r['id']: r for r in self.rules()}
        ttl = max(1, int(self.config.get('pending_expiry_hours', 168))) * 3600
        changed = False
        for key, item in list(self.state['pending'].items()):
            owners = []
            if not is_recent_publication(item['article'].get('date')):
                del self.state['pending'][key]
                changed = True
                continue
            for rid in item.get('rule_ids', []):
                rule = rules.get(rid)
                if rule is None or not matches(item['article']['title'], rule):
                    continue
                # 只有“该目标本身已不在订阅内”才删除；目标暂时无法解析时保留到 TTL。
                if self.target_state(rule, item['target']) is not False:
                    owners.append(rid)
            if not owners or time.time() - item['created_at'] > ttl:
                del self.state['pending'][key]
                changed = True
            elif item['rule_ids'] != owners:
                item['rule_ids'] = owners
                changed = True
        return changed


    def enqueue_article(self, rule, article, target):
        from .urls import canonical_url
        published_at = normalize_publication_date(article.get('date'))
        if not is_recent_publication(published_at):
            return
        article = {**article, 'url': canonical_url(article['url']), 'date': published_at}
        delivery = hashlib.sha256((article['url'] + '|' + published_at + '|' + target).encode()).hexdigest()
        store = getattr(self, 'store', None)
        if delivery in self.state['sent'] or store is not None and store.has_sent(delivery):
            return
        item = self.state['pending'].setdefault(delivery, {
            'target': target, 'article': article, 'rule_ids': [],
            'created_at': time.time(), 'attempts': 0})
        if rule['id'] not in item['rule_ids']:
            item['rule_ids'].append(rule['id'])

    def remember_article(self, rule, article):
        article = dict(article)
        published_at = normalize_publication_date(article.get('date'))
        if not is_recent_publication(published_at):
            return
        article['date'] = published_at
        if (rule.get('id', rule['name']), article['url']) in getattr(self, 'metadata_pending', set()):
            article['_metadata_pending'] = True
        if not matches(article['title'], rule) and not article.get('_metadata_pending'):
            return
        values = [str(value).strip() for value in rule.get('targets', []) if str(value).strip()]
        # Legacy official target fields remain accepted through the common resolver.
        from .rules import official_origins
        try:
            values.extend(official_origins(rule))
        except ValueError:
            pass
        if not values:
            return
        key = hashlib.sha256((rule['id'] + '|' + article['url'] + '|' + published_at).encode()).hexdigest()
        item = self.state.setdefault('deferred', {}).setdefault(key, {
            'rule_id': rule['id'], 'article': article, 'targets': values,
            'created_at': time.time(), 'next_retry': 0})
        if article.get('_metadata_pending'):
            return
        self.resolve_deferred(item, rule)
        if not item['targets']:
            self.state['deferred'].pop(key, None)

    def resolve_deferred(self, item, rule):
        remaining = []
        for value in item['targets']:
            configured = rule.get('targets', [])
            from .rules import official_origins
            try:
                configured = list(configured) + list(official_origins(rule))
            except ValueError:
                pass
            if value not in configured:
                try:
                    old_origin = self.resolve_target(value)
                except ValueError:
                    continue
                if not any(self.target_is(current, old_origin) for current in configured):
                    continue
            try:
                target = self.resolve_target(value)
            except ValueError:
                remaining.append(value)
                continue
            if matches(item['article']['title'], rule):
                self.enqueue_article(rule, item['article'], target)
        item['targets'] = remaining

    async def retry_deferred(self):
        rules = {r['id']: r for r in self.rules()}
        expiry = max(1, int(self.config.get('pending_expiry_hours', 168))) * 3600
        queue = self.state.setdefault('deferred', {})
        eligible = []
        for key, item in list(queue.items()):
            rule = rules.get(item['rule_id'])
            if (not rule or time.time() - item['created_at'] > expiry
                    or not is_recent_publication(item['article'].get('date'))):
                queue.pop(key, None)
                if rule:
                    events = self.state.setdefault('queue_events', {})
                    events['expired'] = events.get('expired', 0) + 1
                continue
            if item.get('next_retry', 0) <= time.time():
                eligible.append((key, item, rule))
        # Oldest retry first; keep one bad detail page from blocking discovery.
        eligible.sort(key=lambda value: value[1].get('next_retry', 0))
        gate = asyncio.Semaphore(3)

        async def retry(key, item, rule):
            async with gate:
                if item['article'].get('_metadata_pending'):
                    article = dict(item['article'])
                    article.pop('_metadata_pending', None)
                    try:
                        completed = (await asyncio.wait_for(self.complete_metadata([article], rule), timeout=9))[0]
                    except (asyncio.TimeoutError, ValueError):
                        completed = {**article, '_metadata_pending': True}
                    if (rule.get('id', rule['name']), article['url']) in getattr(self, 'metadata_pending', set()):
                        completed['_metadata_pending'] = True
                    item['article'] = completed
                    if completed.get('_metadata_pending'):
                        item['next_retry'] = time.time() + 60
                        self.save()
                        return
                self.resolve_deferred(item, rule)
                item['next_retry'] = time.time() + 60
                if not item['targets']:
                    queue.pop(key, None)
                self.save()
                await self.flush_pending()

        tasks = [asyncio.create_task(retry(*entry)) for entry in eligible[:24]]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def flush_pending(self):
        if not hasattr(self, '_delivery_lock'):
            self._delivery_lock = asyncio.Lock()
        async with self._delivery_lock:
            await self._flush_pending()

    async def _flush_pending(self):
        rules = self.rules()
        allowed = {target for rule in rules for target in self.targets(rule)}
        gate = asyncio.Semaphore(3)

        async def deliver(delivery, item):
            if not is_recent_publication(item['article'].get('date')):
                self.state['pending'].pop(delivery, None)
                self.save()
                return
            if delivery in self.state['sent']:
                self.state['pending'].pop(delivery, None)
                self.save()
                return
            if item['target'] not in allowed or item.get('next_retry', 0) > time.time():
                return
            rule = next((r for r in rules if r['id'] in item['rule_ids'] and item['target'] in self.targets(r)), None)
            if rule is None:
                return
            async with gate:
                # Persist intent before calling an external platform.
                item['last_attempt'] = time.time()
                self.save()
                try:
                    await self.send_notice(item['target'], render_notice(rule, item['article']))
                except Exception as exc:
                    item['last_error'] = f'{type(exc).__name__}: {exc}'
                    item['attempts'] = item.get('attempts', 0) + 1
                    item['next_retry'] = time.time() + min(3600, 60 * 2 ** min(item['attempts'], 6))
                    logger.warning(f"[学校通知] 推送失败，保留重试：{exc}")
                    self.save()
                    return
                self.state['sent'][delivery] = time.time()
                self.state['pending'].pop(delivery, None)
                try:
                    self.save()
                except Exception:
                    logger.exception('[学校通知] 消息已发送但确认保存失败；重启后可能重复，立即检查存储')
                    raise
                logger.info(f"[学校通知] 推送成功：{item['article']['title']}")

        entries = iter(list(self.state['pending'].items()))
        backlog = len(self.state['pending'])
        # 只给 5 秒时，慢平台（单条最长30秒）一轮只能发3条；按积压量给预算，上限30秒。
        deadline = asyncio.get_running_loop().time() + min(30.0, 5.0 + 0.5 * backlog)

        async def worker():
            while asyncio.get_running_loop().time() < deadline:
                try:
                    key, item = next(entries)
                except StopIteration:
                    return
                await deliver(key, item)

        # At most three send tasks, regardless of the persisted backlog size.
        # Slow sends finish within their platform timeout; the rest stay queued.
        tasks = [asyncio.create_task(worker()) for _ in range(3)]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
