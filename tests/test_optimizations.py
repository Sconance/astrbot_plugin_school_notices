"""1.6.0 的锁、解析复用与健壮性回归测试。"""
import asyncio
import copy
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tests.support import load_plugin

m = load_plugin()
from school_under_test import parser as parser_module
from school_under_test.fetcher import decode_json, FetchError
from school_under_test.urls import canonical_url
from school_under_test.rules import matches


def page(ids, following=None):
    return '<ul class="notices">' + ''.join(
        f'<li><a href="/info/1/{i}.htm">关于考试报名安排{i}的通知</a><time>2026-12-08</time></li>' for i in ids
    ) + '</ul>' + (f'<a rel="next" href="{following}">下一页</a>' if following else '')


class Config(dict):
    def save_config(self):
        self.saved = True


class BotCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bot = object.__new__(m.SchoolNotices)
        b = self.bot
        b.path = Path(self.tmp.name) / 'state.json'
        b.state = {'sources': {}, 'pending': {}, 'sent': {}}
        b.lock = asyncio.Lock()
        b.status = {}
        b.parsing_status = {}
        b.group_choices = {'group': 'bot:GroupMessage:123'}
        b.active_groups = dict(b.group_choices)
        b.context = SimpleNamespace(send_message=AsyncMock(return_value=True))
        self.rule = {'id': 'a', 'name': '通知', 'url': 'https://school.test/list.htm',
                     'targets': ['group'], 'keywords': ['报名']}
        b.config = Config(subscriptions=[self.rule], max_pages=2)
        self.article = {'title': '关于报名的通知', 'url': 'https://school.test/info/1/9.htm', 'date': '2026-12-08'}


class LockTests(BotCase):
    async def test_check_does_not_hold_state_lock_during_discovery(self):
        b = self.bot
        started, release = asyncio.Event(), asyncio.Event()

        async def fetch(rule, seen=None):
            started.set()
            await release.wait()
            return []

        b.fetch = fetch
        task = asyncio.create_task(b.check())
        try:
            await asyncio.wait_for(started.wait(), 2)
            # 检查进行中，消息路径仍应立刻拿到状态锁，而不是等整轮结束。
            await asyncio.wait_for(b.lock.acquire(), 1)
            b.lock.release()
        finally:
            release.set()
            await task

    async def test_overlapping_check_is_skipped_not_queued(self):
        b = self.bot
        started, release = asyncio.Event(), asyncio.Event()

        async def fetch(rule, seen=None):
            started.set()
            await release.wait()
            return []

        b.fetch = fetch
        task = asyncio.create_task(b.check())
        try:
            await asyncio.wait_for(started.wait(), 2)
            self.assertIs(await b.check(), False)
        finally:
            release.set()
            await task
        self.assertIs(await b.check(), True)


class ParserReuseTests(unittest.IsolatedAsyncioTestCase):
    def test_manual_selector_syntax_error_is_readable(self):
        raw = '<ul><li><a href="/info/1/2.htm">2026年选课通知</a></li></ul>'
        with self.assertRaises(ValueError) as ctx:
            parser_module.parse_page(raw, 'https://school.test/list.htm', 'ul li:nth-child(')
        self.assertIn('选择器语法有误', str(ctx.exception))

    def test_provided_soup_is_reused(self):
        raw = ('<ul><li><a href="/info/1/2.htm">2026年选课通知</a><time>2026-12-08</time></li></ul>'
               '<input name="processInsId"><a onclick="gotodetail(\'X1\')">2026年选课通知二号</a>'
               '<script>zxgg_readcount.jsp gotodetail</script>')
        soup = parser_module._soup(raw)
        articles, _ = parser_module.parse_page(raw, 'https://school.test/list.htm', soup=soup)
        # 传入的 soup 会被就地整理（公开表单链接解析），说明没有重新解析一份。
        self.assertTrue(any(a.get('href') for a in soup.select('a[onclick]')))
        self.assertTrue(articles)

    def test_next_page_accepts_cached_soup(self):
        raw = '<ul><li><a href="/info/1/2.htm">2026年选课通知</a></li></ul><a rel="next" href="p2.htm">下一页</a>'
        soup = parser_module._soup(raw)
        self.assertEqual(parser_module.next_page(raw, 'https://school.test/list.htm', soup),
                         'https://school.test/p2.htm')

    def test_attachment_columns_are_opt_in(self):
        raw = ('<ul><li><a href="/files/2026.pdf">2026年度校历安排表</a><time>2026-12-08</time></li>'
               '<li><a href="/files/2026.zip">2026年度资料包</a><time>2026-12-08</time></li></ul>')
        with self.assertRaises(ValueError):
            parser_module.parse_page(raw, 'https://school.test/list.htm')
        articles, _ = parser_module.parse_page(raw, 'https://school.test/list.htm', allow_attachments=True)
        self.assertEqual([a['url'] for a in articles], ['https://school.test/files/2026.pdf'])

    def test_link_counts_match_select(self):
        raw = b'<div><a href="/a.htm">A</a><ul><li><a href="/b.htm">B</a></li></ul></div>'
        soup = parser_module._soup(raw)
        counts = parser_module._link_counts(soup)
        for node in soup.find_all(True):
            self.assertEqual(counts[id(node)], len(node.select('a[href]')), node.name)


class RobustnessTests(unittest.IsolatedAsyncioTestCase):
    def test_gb18030_json_is_decoded(self):
        raw = '{"data":[{"title":"关于选课的通知"}]}'.encode('gb18030')
        self.assertEqual(decode_json(raw)['data'][0]['title'], '关于选课的通知')
        with self.assertRaises(FetchError):
            decode_json(b'{bad')

    def test_invalid_port_does_not_raise(self):
        self.assertEqual(canonical_url('https://school.test:99999/a.htm'), 'https://school.test:99999/a.htm')

    def test_keyword_matching_is_case_insensitive_and_type_safe(self):
        self.assertTrue(matches('Notice about Exam', {'keywords': ['notice']}))
        self.assertTrue(matches('关于考试的通知', {'keywords': '考试'}))
        self.assertFalse(matches('关于考试的通知', {'keywords': ['考试'], 'exclude': '考试'}))


class PendingCleanupTests(BotCase):
    async def test_removed_target_is_dropped_despite_other_invalid_target(self):
        b = self.bot
        self.rule['targets'] = ['GROUP_PENDING']
        b.state['pending']['k'] = {'target': 'bot:GroupMessage:999', 'rule_ids': ['a'],
                                   'article': dict(self.article), 'created_at': time.time(), 'attempts': 0}
        b.clean_pending()
        self.assertFalse(b.state['pending'])

    async def test_unresolvable_target_is_kept_for_retry(self):
        b = self.bot
        self.rule['targets'] = ['mystery']
        b.state['pending']['k'] = {'target': 'mystery', 'rule_ids': ['a'],
                                   'article': dict(self.article), 'created_at': time.time(), 'attempts': 0}
        b.clean_pending()
        self.assertIn('k', b.state['pending'])

    async def test_stale_metrics_are_pruned(self):
        b = self.bot
        b.state['sources'][b.source_key(self.rule)] = []
        b.state['metrics'] = {'gone': {'checked_at': time.time()}}
        b.status = {'gone': '成功：1条'}
        b.fetch = AsyncMock(return_value=[])
        await b.check()
        self.assertNotIn('gone', b.state['metrics'])
        self.assertNotIn('gone', b.status)


class GroupRefreshTests(BotCase):
    async def test_missing_schema_shape_does_not_raise(self):
        b = self.bot
        class API:
            async def call_action(self, _):
                return [{'group_id': 123, 'group_name': '测试群'}]
        platform = SimpleNamespace(
            meta=lambda: SimpleNamespace(id='bot', name='aiocqhttp'),
            get_client=lambda: SimpleNamespace(api=API()))
        b.context.platform_manager = SimpleNamespace(platform_insts=[platform])
        for schema in ({'subscriptions': {}}, {'subscriptions': {'templates': {}}}):
            b.config.schema = copy.deepcopy(schema)
            await b.refresh_groups()
        self.assertTrue(b.active_groups)

    async def test_refresh_is_throttled_unless_forced(self):
        b = self.bot
        calls = []

        class API:
            async def call_action(self, _):
                calls.append(1)
                return []
        platform = SimpleNamespace(
            meta=lambda: SimpleNamespace(id='bot', name='aiocqhttp'),
            get_client=lambda: SimpleNamespace(api=API()))
        b.context.platform_manager = SimpleNamespace(platform_insts=[platform])
        await b.refresh_groups(force=False)
        await b.refresh_groups(force=False)
        self.assertEqual(len(calls), 1)
        await b.refresh_groups(force=True)
        self.assertEqual(len(calls), 2)


class LatestDigestTests(BotCase):
    async def test_check_reports_only_newest_article(self):
        b = self.bot
        b.status = {b.source_key(self.rule): '成功：150条，135条新文章'}
        b.state['latest'] = {b.source_key(self.rule): {
            'title': '关于报名的通知', 'url': 'https://school.test/info/1/9.htm',
            'date': '2026-12-08', 'at': time.time()}}
        text = b.latest_digest()
        self.assertIn('关于报名的通知', text)
        self.assertIn('2026-12-08', text)
        # 每栏目一行：名称 + 最新标题，不附带接收会话/耗时/失败次数等运行统计。
        self.assertIn('通知：关于报名的通知（2026-12-08）', text)
        for noise in ('连续失败', '接收会话', '耗时', '最近成功', '待发送', '重试'):
            self.assertNotIn(noise, text)

    async def test_status_and_check_drop_queue_counters(self):
        b = self.bot
        b.state['pending'] = {'a': {'rule_id': 'a', 'target': 'group', 'article': self.article}}
        b.state['latest'] = {}
        b.status = {}
        for text in (b.latest_digest(), b.describe()):
            self.assertNotIn('待发送', text)
            self.assertNotIn('重试：', text)

    async def test_failed_source_reports_reason_instead_of_stale_article(self):
        b = self.bot
        b.status = {b.source_key(self.rule): '失败[network]：ClientConnectorError: timeout'}
        b.state['latest'] = {}
        text = b.latest_digest()
        self.assertIn('检查失败', text)
        self.assertIn('network', text)

    async def test_unchecked_source_says_so(self):
        b = self.bot
        b.status = {}
        b.state['latest'] = {}
        self.assertIn('尚未检查', b.latest_digest())


class CommandEntryTests(BotCase):
    """命令入口只认带子命令的写法。"""

    def event(self, text, admin=True):
        return SimpleNamespace(
            unified_msg_origin='bot:FriendMessage:123',
            get_group_id=lambda: '',
            get_message_str=lambda: text,
            is_admin=lambda: admin,
            stop_event=lambda: None,
            plain_result=lambda message: message,
        )

    async def run_command(self, text, admin=True):
        return [item async for item in self.bot.direct_command(self.event(text, admin))]

    async def test_bare_command_is_ignored(self):
        for text in ('学校通知', '/学校通知', '学校通知   '):
            self.assertEqual(await self.run_command(text), [], text)

    async def test_status_subcommand_still_works(self):
        result = await self.run_command('学校通知 状态')
        self.assertEqual(len(result), 1)
        self.assertIn('学校通知：开启', result[0])

    async def test_non_admin_gets_nothing(self):
        self.assertEqual(await self.run_command('学校通知 状态', admin=False), [])


class NewestArticleTests(unittest.TestCase):
    def test_picks_latest_date_not_first_row(self):
        from school_under_test.scheduler import newest_article
        articles = [
            {'title': 'A', 'url': 'https://s.test/1', 'date': ''},
            {'title': 'B', 'url': 'https://s.test/2', 'date': '2026-12-01'},
            {'title': 'C', 'url': 'https://s.test/3', 'date': '2026-12-08'},
        ]
        self.assertEqual(newest_article(articles)['title'], 'C')

    def test_skips_entries_without_title_or_url(self):
        from school_under_test.scheduler import newest_article
        articles = [{'title': '', 'url': 'https://s.test/1', 'date': '2026-12-09'},
                    {'title': 'B', 'url': '', 'date': '2026-12-09'},
                    {'title': 'C', 'url': 'https://s.test/3', 'date': '2026-12-01'}]
        self.assertEqual(newest_article(articles)['title'], 'C')


if __name__ == '__main__':
    unittest.main(verbosity=2)
