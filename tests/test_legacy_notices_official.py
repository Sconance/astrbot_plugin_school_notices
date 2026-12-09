import asyncio
import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests.support import load_plugin
module = load_plugin()


class OfficialTests(unittest.IsolatedAsyncioTestCase):
    def make_bot(self, response=None, error=None):
        calls = []
        class API:
            async def post_group_message(self, **kwargs):
                calls.append(kwargs)
                if error:
                    raise error
                return response
        platform = SimpleNamespace(
            meta=lambda: SimpleNamespace(id='official_bot', name='qq_official'),
            get_client=lambda: SimpleNamespace(api=API()),
        )
        bot = object.__new__(module.SchoolNotices)
        bot.context = SimpleNamespace(platform_manager=SimpleNamespace(platform_insts=[platform]))
        bot.group_choices = {'测试群': 'onebot:GroupMessage:123'}
        return bot, calls

    async def test_multiple_openids_and_mixed_targets(self):
        bot, _ = self.make_bot()
        rule = dict(targets=['测试群'], official_platform_id='official_bot',
                    official_group_openids=['GROUP_A', 'GROUP_B', ' GROUP_A '])
        self.assertEqual(bot.targets(rule), {'onebot:GroupMessage:123',
                         'official_bot:GroupMessage:GROUP_A', 'official_bot:GroupMessage:GROUP_B'})

    async def test_sdk_ack_and_no_passive_message_id(self):
        bot, calls = self.make_bot({'id': 'message-1'})
        await bot.send_notice('official_bot:GroupMessage:GROUP_A', '通知')
        self.assertEqual(calls, [dict(group_openid='GROUP_A', msg_type=0, content='通知')])

    async def test_no_ack_must_fail(self):
        for response in [None, {}, {'code': 40034105, 'message': '无权限'}]:
            bot, _ = self.make_bot(response)
            with self.assertRaises(RuntimeError):
                await bot.send_notice('official_bot:GroupMessage:GROUP_A', '通知')

    async def test_permission_exception_must_propagate(self):
        bot, _ = self.make_bot(error=RuntimeError('40034105'))
        with self.assertRaisesRegex(RuntimeError, '40034105'):
            await bot.send_notice('official_bot:GroupMessage:GROUP_A', '通知')

    async def test_missing_platform_and_invalid_openid(self):
        for rule in [dict(official_group_openids=['A']),
                     dict(official_platform_id='bot', official_group_openids=['bot:GroupMessage:A'])]:
            with self.assertRaises(ValueError):
                module.official_origins(rule)

    async def test_official_unsubscribe_also_clears_manual_openid(self):
        import tempfile
        class Config(dict):
            def save_config(self): pass
        class Event:
            unified_msg_origin = 'official_bot:GroupMessage:GROUP_A'
            def plain_result(self, text): return text
        bot, _ = self.make_bot()
        rule = dict(id='id', name='订阅', targets=[], official_platform_id='official_bot',
                    official_group_openids=['GROUP_A', 'GROUP_B'])
        bot.config = Config(subscriptions=[rule]);bot.lock = asyncio.Lock()
        bot.state = {'pending': {}};bot.active_groups = {}
        with tempfile.TemporaryDirectory() as directory:
            bot.path = Path(directory) / 'state.json'
            async for _ in bot.command(Event(), '退订', '订阅'): pass
        self.assertEqual(rule['official_group_openids'], ['GROUP_B'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
