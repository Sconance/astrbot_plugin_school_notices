import asyncio
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.support import load_plugin
m = load_plugin()
BASE = "https://school.test/list.htm"

class Config(dict):
    def save_config(self): pass

class AutoParserTests(unittest.TestCase):
    def test_region_excludes_navigation_and_sidebar(self):
        raw = '<nav><a href="/info/1/1.htm">导航的通知公告标题</a></nav><ul class="news"><li><a href="/news/2026/123456.html">关于考试报名时间的通知</a><span>2026-12-08</span></li><li><a href="/news/2026/123457.html">关于开展选课安排的通知</a><span>2026年12月7日</span></li></ul><aside><a href="/info/1/5.htm">推荐通知文章标题</a></aside>'
        articles, info = m.parse_page(raw, BASE)
        self.assertEqual(len(articles), 2)
        self.assertEqual(articles[0]['date'], '2026-12-08')
        self.assertEqual(info['mode'], '自动识别')
        self.assertTrue(all('/news/' in a['url'] for a in articles))

    def test_different_article_formats(self):
        raw = '<ul><li><a href="nr.jsp?wbtreeid=1&amp;wbnewsid=2">关于考试安排通知</a></li><li><a href="/info/1/2.htm?utm_source=x">关于考试安排通知</a></li><li><a href="/content/notice.html">关于教学活动安排通知</a><time datetime="2026-12-07"></time></li></ul>'
        articles = m.parse_articles(raw, BASE)
        self.assertEqual(len(articles), 2)
        self.assertEqual(articles[0]['url'], 'https://school.test/info/1/2.htm')
        self.assertEqual(articles[1]['date'], '2026-12-07')

    def test_missing_date_not_borrowed(self):
        raw = '<ul><li><a href="/info/1/2.htm">考试通知</a>2026-12-08</li><li><a href="/info/1/3.htm">选课通知</a></li></ul>'
        self.assertEqual(m.parse_articles(raw, BASE)[1]['date'], '')

    def test_gb18030(self):
        raw = '<ul><li><a href="/info/1/2.htm">关于考试安排的通知</a></li><li><a href="/info/1/3.htm">关于选课安排的通知</a></li></ul>'
        self.assertEqual(m.parse_articles(raw.encode('gb18030'), BASE)[0]['title'], '关于考试安排的通知')

    def test_pagination(self):
        self.assertEqual(m.next_page('<a href="list/2.htm" aria-label="下一页">&gt;</a>', BASE), 'https://school.test/list/2.htm')
        self.assertEqual(m.next_page('<script>createPageHTML(5,0,"list","htm");</script>', BASE), 'https://school.test/list_1.htm')
        self.assertIsNone(m.next_page('<a href="https://evil.test/page">下一页</a>', BASE))
        self.assertIsNone(m.next_page('<script>createPageHTML(5,4,"list","htm");</script>', BASE))

    def test_empty_and_navigation_fail(self):
        for raw in ['<html>请完成验证</html>', '<nav><a href="/info/1/2.htm">文章通知标题</a></nav>']:
            with self.assertRaises(ValueError): m.parse_articles(raw, BASE)

    def test_manual_override(self):
        raw = '<ul id="one"><li><a href="/info/1/2.htm">A</a></li></ul><ul id="two"><li><a href="/info/1/3.htm">B</a></li></ul>'
        articles, info = m.parse_page(raw, BASE, '#two a')
        self.assertEqual(articles[0]['title'], 'B')
        self.assertEqual(info['mode'], '手动覆盖')
        with self.assertRaises(ValueError): m.parse_page(raw, BASE, '#missing a')

    def test_generic_query_links(self):
        raw = '<div><a href="/notice?id=123">关于考试报名安排的通知</a><time>2026/12/08</time></div>'
        self.assertEqual(m.parse_articles(raw, BASE)[0]['url'], 'https://school.test/notice?id=123')

    def test_history_migration(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            old_key = hashlib.sha256((BASE + '|a.news-title').encode()).hexdigest()
            state = {
                'sources': {old_key: ['https://school.test/info/1/2.htm']},
                'pending': {'old-delivery': {
                    'target': 'bot:GroupMessage:123',
                    'article': {'title': '旧通知', 'url': 'https://school.test/info/1/2.htm',
                                'date': '2026-12-12'},
                    'rule_ids': ['stable'],
                }},
                'deferred': {}, 'sent': {},
            }
            (path / 'state.json').write_text(json.dumps(state), 'utf-8')
            rule = {'name': '通知', 'id': 'stable', 'url': BASE, 'selector': 'a.news-title', 'targets': ['bot:GroupMessage:123']}
            config = Config(subscriptions=[rule])
            with patch.object(m.Star, '__init__', lambda *args: None), patch.object(m.StarTools, 'get_data_dir', return_value=path):
                bot = m.SchoolNotices(SimpleNamespace(), config)
            self.assertEqual(m.rule_selector(rule), '')
            migrated=bot.store.load()['sources']
            self.assertEqual(migrated[bot.source_key(rule)], [])
            self.assertNotIn(old_key,migrated)
            self.assertFalse(bot.state['pending'])
            self.assertEqual(rule['targets'], ['bot:GroupMessage:123'])
            self.assertEqual(rule['id'], 'stable')

    def test_custom_selector_migration(self):
        with tempfile.TemporaryDirectory() as folder:
            rule = {'name': '通知', 'id': 'stable', 'url': BASE, 'selector': '#custom a', 'advanced': {'selector': ''}}
            with patch.object(m.Star, '__init__', lambda *args: None), patch.object(m.StarTools, 'get_data_dir', return_value=Path(folder)):
                m.SchoolNotices(SimpleNamespace(), Config(subscriptions=[rule]))
            self.assertEqual(m.rule_selector(rule), '#custom a')
            self.assertNotIn('selector', rule)

if __name__ == '__main__': unittest.main(verbosity=2)
