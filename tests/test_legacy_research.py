import asyncio,importlib.util,json,re,unittest
from pathlib import Path
P=Path(__file__).parent/'fixtures/school-research-work'
from tests.support import load_plugin
m = load_plugin()
schools=json.loads((P.parent/'school-211-audit/schools.json').read_text('utf-8'))
rows=json.loads((P/'deep-results.json').read_text('utf-8'))
def sample(name):
    school=next(x for x in schools if x['name']==name)
    return (P/'evidence'/f"{school['id']}-list.html").read_bytes(),rows[name]['url']

class ResearchTests(unittest.IsolatedAsyncioTestCase):
    def test_single_notice_beats_other_column_recommendations(self):
        raw,url=sample('武汉理工大学');a=m.parse_articles(raw,'https://news.whut.edu.cn/tzgg/')
        self.assertEqual(len(a),1);self.assertIn('/tzgg/',a[0]['url'])
        raw,url=sample('青海大学');a=m.parse_articles(raw,url)
        self.assertEqual(len(a),10)
    def test_card_fields_do_not_join_into_title(self):
        for name in ['北京航空航天大学','北京中医药大学','中央民族大学','上海外国语大学','哈尔滨工程大学']:
            raw,url=sample(name);articles=m.parse_articles(raw,url)
            self.assertTrue(articles)
            self.assertFalse(re.search(r'\s20\d{2}-\d{2}-\d{2}$',articles[0]['title']),name)
        raw,url=sample('延边大学');a=m.parse_articles(raw,url)
        self.assertEqual(a[0]['title'],'2026年延边大学公开招聘第二批拟聘用人员公示')
    def test_split_and_metadata_dates(self):
        for name in ['天津大学','东北农业大学','江南大学','中国海洋大学','国防科技大学','海南大学','辽宁大学']:
            raw,url=sample(name);articles=m.parse_articles(raw,url)
            self.assertTrue(all(a['date'] for a in articles),name)
        raw='<li><a href="/info/1/1.htm">关于报名安排的通知</a><span>2026-02-30</span></li>'
        self.assertEqual(m.parse_articles(raw,'https://school.test/')[0]['date'],'')
    def test_carousel_not_next_page(self):
        raw,url=sample('云南大学');n=m.next_page(raw,url)
        self.assertNotIn('#',n);self.assertIn('/tzgg/',n)
        self.assertIsNone(m.next_page('<a class="next" href="#carousel">下一张</a>','https://school.test/list.htm'))
    def test_public_form_detail_and_paging(self):
        raw,url=sample('西安交通大学');a=m.parse_articles(raw,url)
        b=m.parse_articles((P/'xjtu-page2.html').read_bytes(),url+'?strPageNo=2')
        self.assertEqual(len(a),25);self.assertEqual(len(b),25)
        self.assertTrue(set(x['url'] for x in b)-set(x['url'] for x in a))
        self.assertTrue(all('/zxgg_infonew.jsp?processInsId=' in x['url'] for x in a))
        self.assertIn('strPageNo=2',m.next_page(raw,url))
        self.assertNotIn('gotodetail',str(a))
    def test_permission_redirect_is_not_a_parser_failure(self):
        raw,url=sample('中国农业大学')
        with self.assertRaisesRegex(ValueError,'权限验证'):m.parse_articles(raw,url)
        with self.assertRaisesRegex(ValueError,'限制校内'):m.parse_articles('<title>提示信息</title><p>您当前ip并非校内地址，该信息仅允许校内地址访问</p>','https://school.test/')
    def test_metadata_uses_article_title_and_explicit_publish_date(self):
        a={'title':'关于本学期考试...','url':'https://school.test/info/1/1.htm','date':''}
        raw='<meta name="PubDate" content="2026-12-08"><h1>关于本学期考试安排的通知</h1><div>活动时间2027-01-15</div>'
        self.assertEqual(m.article_metadata(raw,a),{'title':'关于本学期考试安排的通知','date':'2026-12-08'})
        self.assertEqual(m.article_metadata('<h1>不相关的标题</h1><p>活动2027-01-15</p>',a),{})
        with self.assertRaisesRegex(ValueError,'登录'):m.article_metadata('<title>统一身份认证平台</title>',a)

    def test_metadata_uses_jsonld_datepublished_not_datemodified(self):
        a={'title':'考试通知','url':'https://school.test/info/1/1.htm','date':'2026-12-08'}
        raw='<script type="application/ld+json">{"@type":"NewsArticle","datePublished":"2026-12-08T09:30:00Z","dateModified":"2026-12-10T12:00:00Z"}</script>'
        self.assertEqual(m.article_metadata(raw,a),{'date':'2026-12-08T17:30:00+08:00'})
    async def test_metadata_cache_and_restricted_details(self):
        bot=object.__new__(m.SchoolNotices);bot.parsing_status={};calls=[]
        async def get(url):
            calls.append(url)
            if 'blocked' in url:raise ValueError('需要登录')
            return '<h1>关于本学期考试安排的通知</h1>'
        bot.fetch_page=get
        articles=[{'title':'关于本学期考试...','url':'https://school.test/info/1/1.htm','date':'2026-12-08'},{'title':'关于考试...','url':'https://school.test/blocked','date':'2026-12-08'}]
        first=await bot.complete_metadata(articles,{'name':'test'})
        second=await bot.complete_metadata(articles,{'name':'test'})
        self.assertEqual(len(calls),2);self.assertEqual(first,second)
        self.assertEqual(first[0]['title'],'关于本学期考试安排的通知')
        self.assertEqual(first[1],articles[1]);self.assertEqual(articles[0]['title'],'关于本学期考试...')
    async def test_date_fetch_only_when_template_uses_date(self):
        bot=object.__new__(m.SchoolNotices);bot.parsing_status={};calls=[]
        async def get(url):calls.append(url);return '<meta name="PubDate" content="2026-12-08">'
        bot.fetch_page=get;a=[{'title':'完整的考试通知','url':'https://school.test/info/1/1.htm','date':''}]
        await bot.complete_metadata(a,{'name':'test'});self.assertFalse(calls)
        filled=await bot.complete_metadata(a,{'name':'test','message_template':'{date} {title}\n{url}'})
        self.assertEqual(filled[0]['date'],'2026-12-08');self.assertEqual(len(calls),1)
    async def test_redirect_destination_used_for_relative_links(self):
        bot=object.__new__(m.SchoolNotices);bot.config={};bot.parsing_status={}
        async def get(url):
            bot.response_urls={url:'https://school.test/new/list.htm'}
            return '<ul><li><a href="info/1/1.htm">关于考试安排的通知</a></li><li><a href="info/1/2.htm">关于选课安排的通知</a></li></ul>'
        bot.fetch_page=get;a=await bot.fetch({'name':'test','url':'https://school.test/old/index.htm'})
        self.assertTrue(all('/new/info/' in x['url'] for x in a))

if __name__=='__main__':unittest.main(verbosity=2)
