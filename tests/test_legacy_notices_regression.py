"""对通知订阅真实实现的独立回归测试，不连接QQ、不发送真实消息。"""
import asyncio
import importlib.util
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.support import load_plugin
module = load_plugin()


class Config(dict):
    def save_config(self):
        pass


class Client:
    def __init__(self):
        self.calls = []
        self.fail = False

    async def send_message(self, target, chain):
        if self.fail:
            raise RuntimeError('模拟发送失败')
        self.calls.append(target)
        return True


class Regression(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.bot = object.__new__(module.SchoolNotices)
        self.bot.path = Path(self.temp.name) / 'state.json'
        self.bot.state = {'sources': {}, 'pending': {}, 'sent': {}}
        self.bot.status = {}
        self.bot.lock = asyncio.Lock()
        self.bot.context = Client()
        self.origin = 'aiocqhttp:GroupMessage:123'
        self.label = '测试群（123） · aiocqhttp'
        self.bot.group_choices = {self.label: self.origin}
        self.bot.active_groups = dict(self.bot.group_choices)
        self.rule = dict(id='stable-id', name='原名称', url='https://site.test/list.htm',
                         targets=[self.label], keywords=['测试'], enabled=True)
        self.bot.config = Config(subscriptions=[self.rule])
        self.article = dict(title='测试通知', url='https://site.test/info/1/2.htm', date=time.strftime('%Y-%m-%d'))
        start = datetime.now(timezone(timedelta(hours=8))).replace(
            hour=0, minute=0, second=0, microsecond=0)
        self.bot.state['publication_starts'] = {self.bot.source_key(self.rule): start.timestamp()}

        async def fetch_page(_url):
            published = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds')
            return f'<meta name="pubdate" content="{published}">'

        self.bot.fetch_page = fetch_page

    async def asyncTearDown(self):
        self.temp.cleanup()

    def queue(self, **kw):
        value = dict(target=self.origin, rule_ids=['stable-id'], article=dict(self.article),
                     created_at=time.time(), attempts=0)
        value.update(kw)
        self.bot.state['pending']['delivery'] = value
        return value

    async def test_label_unsubscribe_removes_both_forms_and_pending(self):
        self.rule['targets'].append(self.origin)
        self.queue()
        class Event:
            unified_msg_origin = 'aiocqhttp:GroupMessage:123'
            def plain_result(self, text): return text
        async for _ in self.bot.command(Event(), '退订', '原名称'):
            pass
        self.assertFalse(self.bot.targets(self.rule))
        self.assertFalse(self.bot.state['pending'])

    async def test_disabled_rule_can_unsubscribe(self):
        self.rule['enabled'] = False
        class Event:
            unified_msg_origin = 'aiocqhttp:GroupMessage:123'
            def plain_result(self, text): return text
        async for _ in self.bot.command(Event(), '退订', '原名称'):
            pass
        self.assertFalse(self.rule['targets'])

    async def test_rename_preserves_pending_and_sends(self):
        self.queue()
        self.rule['name'] = '修改后的名称'
        async def fetch(rule, seen=None): return [self.article]
        self.bot.fetch = fetch
        await self.bot.check()
        self.assertEqual(self.bot.context.calls, [self.origin])
        self.assertFalse(self.bot.state['pending'])

    async def test_settings_clean_pending(self):
        for change in ('keywords', 'targets', 'enabled'):
            self.rule.update(keywords=['测试'], targets=[self.label], enabled=True)
            self.queue()
            self.rule[change] = {'keywords': ['其他'], 'targets': [], 'enabled': False}[change]
            self.bot.clean_pending()
            self.assertFalse(self.bot.state['pending'], change)

    async def test_expiry_and_shared_owners(self):
        item = self.queue(created_at=time.time() - 169*3600)
        self.bot.clean_pending()
        self.assertFalse(self.bot.state['pending'])
        second = dict(self.rule, id='other', name='第二条')
        self.bot.config['subscriptions'].append(second)
        item = self.queue(rule_ids=['stable-id', 'other'])
        self.rule['enabled'] = False
        self.bot.clean_pending()
        self.assertEqual(item['rule_ids'], ['other'])

    async def test_jsp_canonicalization_and_tracking_dedup(self):
        raw = b'<a href="info/1/2.htm?utm_source=x">A</a><a href="nr.jsp?wbtreeid=1&amp;wbnewsid=2">A</a><a href="nr.jsp?wbtreeid=1&amp;wbnewsid=3">B</a>'
        articles = module.parse_articles(raw, 'https://site.test/list.htm', 'a')
        self.assertEqual(len(articles), 2)
        self.assertEqual(articles[-1]['url'], 'https://site.test/info/1/3.htm')

    async def test_pagination_with_pinned_known_article(self):
        pages = {
            'https://site.test/list.htm': '<a href="info/1/1.htm">Pinned</a><a href="info/1/4.htm">New</a><a href="list/2.htm">下页</a>'.encode(),
            'https://site.test/list/2.htm': '<a href="../info/1/3.htm">New2</a><a href="../info/1/2.htm">Known</a>'.encode(),
        }
        # 中文字面量采用UTF-8编码生成。
        pages['https://site.test/list.htm'] = '<a href="info/1/1.htm">Pinned</a><a href="info/1/4.htm">New</a><a href="list/2.htm">下页</a>'.encode()
        calls = []
        async def fetch_page(url): calls.append(url); return pages[url]
        self.bot.fetch_page = fetch_page
        self.rule['selector'] = 'a'
        articles = await self.bot.fetch(self.rule, {'https://site.test/info/1/1.htm', 'https://site.test/info/1/2.htm'})
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(articles), 4)

    async def test_retry_first_run_and_sent_dedup(self):
        data = [dict(self.article, url='https://site.test/info/1/1.htm')]
        async def fetch(rule, seen=None): return list(data)
        self.bot.fetch = fetch
        await self.bot.check()
        self.assertFalse(self.bot.context.calls)
        published = datetime.now(timezone(timedelta(hours=8))) - timedelta(minutes=1)
        self.article['date'] = published.isoformat(timespec='seconds')
        data.insert(0, self.article)
        self.bot.context.fail = True
        await self.bot.check()
        self.assertEqual(len(self.bot.state['pending']), 1)
        self.bot.context.fail = False
        for item in self.bot.state['pending'].values(): item['next_retry'] = 0
        await self.bot.check()
        await self.bot.check()
        self.assertEqual(self.bot.context.calls, [self.origin])

    async def test_group_rename_and_departure(self):
        class API:
            groups = [{'group_id': 123, 'group_name': '新群名'}]
            async def call_action(self, _): return self.groups
        api = API()
        class Platform:
            def meta(self): return type('Meta', (), dict(name='aiocqhttp', id='aiocqhttp'))()
            def get_client(self): return type('Bot', (), dict(api=api))()
        self.bot.context.platform_manager = type('PM', (), dict(platform_insts=[Platform()]))()
        self.bot.config.schema = {'subscriptions': {'templates': {'column': {'items': {'targets': {}}}}}}
        await self.bot.refresh_groups()
        self.assertEqual(len(self.bot.active_groups), 1)
        self.assertIn('新群名', self.rule['targets'][0])
        self.assertEqual(self.bot.targets(self.rule), {self.origin})
        api.groups = []
        await self.bot.refresh_groups()
        self.assertFalse(self.bot.active_groups)
        self.assertEqual(self.rule['targets'], [self.origin])
        self.assertFalse(self.bot.config.schema['subscriptions']['templates']['column']['items']['targets']['options'])


if __name__ == '__main__':
    unittest.main(verbosity=2)

