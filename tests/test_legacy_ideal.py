import asyncio
import importlib.util
import json
import unittest
from pathlib import Path

from tests.support import load_plugin
m = load_plugin()
AUDIT = Path(__file__).parent/'fixtures/school-211-audit'
schools = json.loads((AUDIT/'schools.json').read_text('utf-8'))
results = json.loads((AUDIT/'results.json').read_text('utf-8'))
def fixture(name):
    school = next(x for x in schools if x['name'] == name)
    path = AUDIT/'pages'/f"{school['id']}.html"
    if results[name].get('verification') != '完整页面复测':
        path = AUDIT/f"{school['id']}-failed-column.html"
    return path.read_bytes(), results[name]['column']

class PublicReaderTests(unittest.IsolatedAsyncioTestCase):
    def test_real_card_title(self):
        raw,url=fixture('北京工业大学');a=m.parse_articles(raw,url)
        self.assertEqual(a[0]['title'],'北京工业大学实验室危险气体报警风机联动系统购置中标公告')
        self.assertEqual(a[0]['date'],'2026-12-08')
    def test_real_split_dates(self):
        for name in ['河北工业大学','西北大学']:
            raw,url=fixture(name);a=m.parse_articles(raw,url)
            self.assertTrue(all(x['date'] for x in a))
            self.assertNotRegex(a[0]['title'],r'^\d{2}\s|^20\d{2}-\d{2}')
    def test_real_school_department_links(self):
        for name in ['合肥工业大学','中南大学']:
            raw,url=fixture(name);a=m.parse_articles(raw,url)
            self.assertGreaterEqual(len(a),10)
            self.assertTrue(all(m._same_site(x['url'],url) for x in a))
        self.assertFalse(m._same_site('https://attacker.edu.cn/info/1/2.htm','https://school.edu.cn/'))
    def test_real_main_list_over_recent_widget(self):
        raw,url=fixture('空军军医大学');a=m.parse_articles(raw,url)
        self.assertEqual(a[0]['title'],'空军军医大学2027年推免生接收报名通知')
        self.assertNotIn('/4430.htm',a[0]['url'])
    def test_layout_sidebar_is_not_a_widget(self):
        raw,url=fixture('华南师范大学');self.assertGreaterEqual(len(m.parse_articles(raw,url)),20)
    def test_bom_over_wrong_charset(self):
        raw,url=fixture('陕西师范大学');a=m.parse_articles(raw,url)
        self.assertTrue(a[0]['title'].startswith('陕西师范大学'))
        self.assertEqual(a[0]['date'],'2026-12-07')
    def test_real_paging_query_preserved(self):
        raw,url=fixture('西北大学');n=m.next_page(raw,url)
        self.assertIn('&currentnum=2',n);self.assertNotIn('¤',n)
    def test_login_and_browser_challenge_are_skipped(self):
        for raw in ['<title>统一身份认证平台</title><form><input type="password"></form>', '<script>var challengeId="a";fetch("/dynamic_challenge")</script>']:
            with self.assertRaisesRegex(ValueError,'登录|验证'):m.parse_articles(raw,'https://school.edu.cn/')
        raw='<ul><li><a href="/info/1/1.htm">关于统一身份认证平台登录指南的通知</a></li><li><a href="/info/1/2.htm">关于考试安排工作的通知</a></li></ul>'
        self.assertEqual(len(m.parse_articles(raw,'https://school.edu.cn/')),2)
    async def test_repeat_page_stops_requests(self):
        bot=object.__new__(m.SchoolNotices);bot.config={'max_pages':10};bot.parsing_status={};calls=[]
        async def fetch(url):
            calls.append(url)
            return '<ul><li><a href="/info/1/1.htm">关于考试安排工作的通知</a></li><li><a href="/info/1/2.htm">关于选课安排工作的通知</a></li></ul><a rel="next" href="'+str(len(calls))+'.htm">下一页</a>'
        bot.fetch_page=fetch
        a=await bot.fetch({'name':'test','url':'https://school.edu.cn/list.htm'}, {'https://school.edu.cn/info/1/old.htm'})
        self.assertEqual(len(calls),2);self.assertEqual(len(a),2)
    async def test_public_json_beats_related_sidebar(self):
        bot=object.__new__(m.SchoolNotices);bot.config={};bot.parsing_status={};raw,url=fixture('兰州大学')
        async def fetch(u):
            return Path(__file__).parent.joinpath('fixtures/school-ideal-work/lzu-data.json').read_bytes() if u.endswith('.js') else raw
        bot.fetch_page=fetch
        a=await bot.fetch({'name':'test','url':url});self.assertGreater(len(a),20)
        self.assertEqual(bot.parsing_status['test']['mode'],'公开数据列表')
        self.assertTrue(a[0]['date']);self.assertNotIn('<div>',a[0]['title'])
    def test_private_records_omitted(self):
        data=[{'articleTitle':'公开考试通知','aurl':'/news/12345.html','isLogin':0},{'articleTitle':'内部考试通知','aurl':'/news/12346.html','isLogin':1}]
        a=m.structured_articles(data,'https://school.edu.cn/');self.assertEqual(len(a),1)

if __name__=='__main__':unittest.main(verbosity=2)
