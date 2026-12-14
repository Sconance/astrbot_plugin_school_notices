import asyncio
import importlib.util
import json
import unittest
from pathlib import Path

from tests.support import load_plugin
m = load_plugin()
BASE = 'https://school.test/notices/list.htm'

class TemplateTests(unittest.IsolatedAsyncioTestCase):
    def test_webplus_hash_and_trs(self):
        raw = '<ul><li><a href="/aa/bb/c123a456/page.psp">考试通知</a></li><li><a href="/news/t20261208_12345.shtml">选课通知</a></li><li><a href="/notice/abcdef0123456789abcdef0123456789.htm">报名通知</a></li></ul>'
        articles, info = m.parse_page(raw, BASE)
        self.assertEqual(len(articles), 3)

    def test_json_list(self):
        raw = '<script type="application/ld+json">' + json.dumps({'@type':'ItemList','itemListElement':[{'@type':'NewsArticle','headline':'关于选课报名的通知','url':'/news/12345.html','datePublished':'2026-12-08T08:00:00+08:00'}]}) + '</script>'
        articles, info = m.parse_page(raw, BASE)
        self.assertEqual(info['mode'], '内嵌数据')
        self.assertEqual(articles[0]['date'], '2026-12-08T08:00:00+08:00')

    def test_metadata_over_summary_dates(self):
        raw = '<ul><li><a href="/2026/1208/c1a2/page.htm">关于考试活动安排的通知</a><a href="/2026/1208/c1a2/page.htm">考试时间2026-12-31</a><span class="news_meta">2026-12-08</span></li><li><a href="/2026/1208/c1a3/page.htm">关于选课活动安排的通知</a></li></ul>'
        articles = m.parse_articles(raw, BASE)
        self.assertEqual(articles[0]['date'], '2026-12-08')
        self.assertEqual(articles[1]['date'], '')

    def test_pagination_classes_and_disabled(self):
        self.assertEqual(m.next_page('<a class="next-page" href="list2.htm">&gt;</a>',BASE),'https://school.test/notices/list2.htm')
        self.assertIsNone(m.next_page('<a class="next disabled" href="list2.htm">下一页</a>',BASE))
        self.assertIsNone(m.next_page('<a class="next" href="javascript:go()">下一页</a>',BASE))

    def test_ajax_constant_parser(self):
        raw = Path(__file__).parent.joinpath('fixtures/school-universal-work/jxufe.html').read_bytes()
        parsed = m.ajax_list_spec(raw)
        self.assertEqual(parsed['prefix'], 'api-ajax_list-')
        self.assertEqual(parsed['size'], 8)
        self.assertIn(('is_ds','1'), parsed['form'])
        self.assertIsNone(m.ajax_list_spec('<script>fetch(userProvidedEndpoint)</script>'))

    async def test_dynamic_pagination_and_seen_stop(self):
        raw = Path(__file__).parent.joinpath('fixtures/school-universal-work/jxufe.html').read_bytes()
        bot = object.__new__(m.SchoolNotices)
        bot.parsing_status = {}
        calls = []
        async def payload(endpoint, form, referer):
            calls.append(endpoint)
            n = len(calls)
            return {'total':16,'data':[{'title':'关于学校报名安排的通知','url':f'/news-show-{n}.html','inputtime_year':'2026','inputtime_month':'12','inputtime_day':'08'}]}
        bot.dynamic_payload = payload
        articles = await bot.fetch_dynamic(raw, BASE, {'name':'test'}, {'https://school.test/news-show-2.html'}, 10)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(articles), 2)
        self.assertEqual(articles[0]['date'], '2026-12-08')
        calls.clear()
        await bot.fetch_dynamic(raw, BASE, {'name':'test'}, set(), 10)
        self.assertEqual(len(calls), 1)

    def test_body_references_excluded(self):
        raw = '<div class="wp_articlecontent"><a href="/aa/bb/c123a456/page.htm">旧通知正文中的参考文章</a><a href="/aa/bb/c123a457/page.htm">另一篇参考文章的链接</a></div>'
        with self.assertRaises(ValueError):m.parse_articles(raw,BASE)

if __name__ == '__main__':unittest.main(verbosity=2)
