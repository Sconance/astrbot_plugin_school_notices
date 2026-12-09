"""Frozen 1.4.4 extraction baseline: never rewrite this manifest to hide a regression."""
import hashlib
import json
import unittest
from pathlib import Path
from tests.support import load_plugin

m=load_plugin()
FIX=Path(__file__).parent/'fixtures'


class PublicCorpusTests(unittest.TestCase):
    def test_all_recorded_columns_against_frozen_baseline(self):
        cases=json.loads((FIX/'corpus_expected.json').read_text('utf-8'))
        self.assertEqual(len(cases),112)
        for case in cases:
            with self.subTest(school=case['school'],url=case['url']):
                raw=(FIX/case['fixture']).read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(),case['sha256'])
                if 'error' in case:
                    with self.assertRaises(ValueError):m.parse_articles(raw,case['url'])
                else:
                    self.assertEqual(m.parse_articles(raw,case['url']),case['articles'])

    def test_related_articles_cannot_replace_main_column(self):
        raw='<div class="recommend">'+''.join(f'<a href="/info/1/{i}.htm">推荐文章的标题{i}</a>' for i in range(10))+'</div>'
        raw+='<ul class="notice"><li><a href="/info/2/1.htm">关于考试安排的通知</a></li><li><a href="/info/2/2.htm">关于选课安排的通知</a></li></ul>'
        articles=m.parse_articles(raw,'https://school.edu.cn/list.htm')
        self.assertEqual(len(articles),2)
        self.assertTrue(all('/info/2/' in a['url'] for a in articles))

    def test_unrelated_detail_title_is_not_used_to_complete(self):
        article={'title':'关于报名...','url':'https://school.edu.cn/info/1/1.htm','date':''}
        fields=m.article_metadata('<meta property="og:title" content="关于考试的重要通知">',article)
        self.assertNotIn('title',fields)

    def test_metadata_date_alone_does_not_complete_title(self):
        article={'title':'关于报名...','url':'https://school.edu.cn/info/1/1.htm','date':''}
        fields=m.article_metadata('<meta name="pubdate" content="2026-12-08">',article)
        self.assertEqual(fields,{'date':'2026-12-08'})
