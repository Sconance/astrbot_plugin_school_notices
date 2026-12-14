import asyncio
import copy
import json
import sqlite3
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from tests.support import load_plugin

m=load_plugin()
from school_under_test.storage import SCHEMA_VERSION, StateStore
from school_under_test.urls import canonical_url
from school_under_test.publication import (
    PUBLICATION_TIMEZONE, is_after_start, is_recent_publication, normalize_publication_date,
)


def page(ids, following=None, published_at=None):
    published_at = published_at or datetime.now(PUBLICATION_TIMEZONE).isoformat(timespec="seconds")
    return '<ul class="notices">'+''.join(
        f'<li><a href="/info/1/{i}.htm">关于考试报名安排{i}的通知</a><time>{published_at}</time></li>' for i in ids
        )+'</ul>'+ (f'<a rel="next" href="{following}">下一页</a>' if following else '')


class ReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.bot=object.__new__(m.SchoolNotices);b=self.bot
        b.path=Path(self.tmp.name)/'state.json';b.state={'sources':{},'pending':{},'sent':{}}
        b.lock=asyncio.Lock();b.status={};b.parsing_status={}
        b.group_choices={'group':'bot:GroupMessage:123'};b.active_groups=dict(b.group_choices)
        b.context=SimpleNamespace(send_message=AsyncMock(return_value=True))
        self.rule={'id':'a','name':'通知','url':'https://school.test/list.htm','targets':['group'],'keywords':['报名']}
        b.config={'subscriptions':[self.rule],'max_pages':2}
        now=datetime.now(PUBLICATION_TIMEZONE)
        b.state['publication_starts']={b.source_key(self.rule):now.replace(
            hour=0,minute=0,second=0,microsecond=0).timestamp()}
        self.article={'title':'关于报名的通知','url':'https://school.test/info/1/9.htm','date':now.isoformat(timespec='seconds')}
        b.fetch_page=AsyncMock(return_value=f'<meta name="pubdate" content="{self.article["date"]}">')

    async def test_old_article_on_first_page_does_not_hide_new_page(self):
        b=self.bot;pages={'list.htm':page([1,2],'p2.htm'),'p2.htm':page([3,4])}
        b.fetch_page=AsyncMock(side_effect=lambda url:pages[url.rsplit('/',1)[-1]])
        result=await b.fetch(self.rule,{'https://school.test/info/1/2.htm'})
        self.assertEqual({a['url'].rsplit('/',1)[-1] for a in result},{'1.htm','2.htm','3.htm','4.htm'})
        self.assertEqual(b.fetch_page.await_count,2)

    async def test_upgrade_baseline_skips_archives_but_delivers_later_home_updates(self):
        b=self.bot;key=b.source_key(self.rule);b.state['sources'][key]=['https://school.test/info/1/1.htm']
        published_at=datetime.now(PUBLICATION_TIMEZONE).replace(microsecond=0)
        b.state['publication_starts'][key]=(published_at-timedelta(minutes=1)).timestamp()
        b.state['baseline_sources']={key:{'home_recorded':False,'started_at':time.time()}}
        published=published_at.isoformat(timespec='seconds')
        pages={'list.htm':page([1,2],'p2.htm',published),'p2.htm':page([3,4],'p3.htm',published),
               'p3.htm':page([5,6],published_at=published)}
        b.fetch_page=AsyncMock(side_effect=lambda url:pages[url.rsplit('/',1)[-1]])
        await b.check();self.assertFalse(b.context.send_message.called)
        self.assertIn(key,b.state['baseline_sources']);b.state=StateStore(b.path).load()
        pages['list.htm']=page([7,1],'p2.htm',published)
        await b.check()
        self.assertEqual(b.context.send_message.await_count,1)
        self.assertFalse(b.state['baseline_sources'])
        persisted=StateStore(b.path).load()
        self.assertIn('https://school.test/info/1/6.htm',persisted['sources'][key])

    async def test_new_subscription_records_deep_archives_without_sending(self):
        b=self.bot;pages={'list.htm':page([1,2],'p2.htm'),'p2.htm':page([3,4])}
        b.fetch_page=AsyncMock(side_effect=lambda url:pages[url.rsplit('/',1)[-1]])
        await b.check();await b.check()
        self.assertFalse(b.context.send_message.called)
        persisted=StateStore(b.path).load()
        self.assertEqual(len(persisted['sources'][b.source_key(self.rule)]),4)

    async def test_preview_does_not_change_cursors_or_history(self):
        b=self.bot;key=b.source_key(self.rule)
        b.state['cursors']={key:{'kind':'html','url':'https://school.test/old.htm'}}
        before=copy.deepcopy(b.state)
        b.fetch_page=AsyncMock(return_value=page([1,2],'p2.htm'))
        articles,detected=await b.preview_articles(self.rule)
        self.assertEqual(len(articles),2);self.assertTrue(detected['mode'])
        self.assertEqual(b.state,before);await b._http.close()

    async def test_successful_empty_check_clears_stale_latest_article(self):
        b=self.bot;key=b.source_key(self.rule)
        b.state['sources'][key]=[]
        b.state['latest']={key:{'title':'旧通知','url':'https://school.test/info/1/old.htm','date':'2026-12-01','at':time.time()}}
        b.fetch=AsyncMock(return_value=[])
        await b.check()
        self.assertNotIn(key,b.state['latest'])

    async def test_first_scan_baselines_recent_articles_without_sending(self):
        b=self.bot
        b.store=StateStore(b.path)
        b.fetch=AsyncMock(return_value=[self.article])
        await b.check()
        self.assertFalse(b.context.send_message.called)
        self.assertEqual(len(b.store.existing_article_versions(
            b.source_key(self.rule),[(self.article['url'],self.article['date'])])),1)
        await b.check()
        self.assertFalse(b.context.send_message.called)

    async def test_publication_before_subscription_start_is_not_recorded_or_sent(self):
        b=self.bot;key=b.source_key(self.rule)
        b.store=StateStore(b.path)
        started=(date.today()-timedelta(days=2)).isoformat()
        old_date=(date.today()-timedelta(days=3)).isoformat()
        b.state['sources'][key]=[]
        b.state['publication_starts']={key:time.mktime(time.strptime(started,'%Y-%m-%d'))}
        b.fetch_page=AsyncMock(return_value=f'<meta name="pubdate" content="{old_date}">')
        b.fetch=AsyncMock(return_value=[{**self.article,'date':old_date}])
        await b.check()
        self.assertFalse(b.context.send_message.called)
        self.assertFalse(b.store.existing_article_versions(key,[(self.article['url'],old_date)]))

    async def test_sqlite_republishing_same_url_with_new_date_is_new_version(self):
        b=self.bot;key=b.source_key(self.rule)
        old_date=(date.today()-timedelta(days=5)).isoformat()
        republished_date=(date.today()-timedelta(days=1)).isoformat()
        old={**self.article,'url':'https://school.test/info/1/old.htm','date':old_date}
        republished={**old,'date':republished_date}
        b.state['sources'][key]=[]
        b.state['publication_starts']={key:time.mktime((date.today()-timedelta(days=6)).timetuple())}
        b.state['article_versions']={key:[{'url':old['url'],'published_at':old['date']}]}
        b.store=StateStore(b.path)
        b.store.save(b.state)
        b.state=b.store.load(include_sent=False)
        b.fetch_page=AsyncMock(return_value='<h1>无发布日期</h1>')
        b.fetch=AsyncMock(return_value=[republished])
        await b.check()
        self.assertEqual(b.context.send_message.await_count,1)
        self.assertEqual(b.state['sources'][key],[])
        self.assertIn((old['url'],old['date']),
                      b.store.existing_article_versions(key,[(old['url'],old['date'])]))
        self.assertIn((republished['url'],republished['date']),
                      b.store.existing_article_versions(key,[(republished['url'],republished['date'])]))

    async def test_onebot_requires_message_id_and_uses_text_component(self):
        b=self.bot;api=SimpleNamespace(call_action=AsyncMock(return_value={'message_id':123}))
        platform=SimpleNamespace(meta=lambda:SimpleNamespace(id='bot',name='aiocqhttp'),get_client=lambda:SimpleNamespace(api=api))
        b.context.platform_manager=SimpleNamespace(platform_insts=[platform])
        await b.send_notice('bot:GroupMessage:123','plain [CQ:at,qq=all]')
        args=api.call_action.call_args
        self.assertEqual(args.args[0],'send_group_msg')
        self.assertEqual(args.kwargs['message'],[{'type':'text','data':{'text':'plain [CQ:at,qq=all]'}}])
        b.context.send_message.assert_not_called()
        for invalid in [None,False,{}, {'data':{}},{'retcode':100,'data':{'message_id':123}}]:
            api.call_action.return_value=invalid
            with self.subTest(response=invalid),self.assertRaises(RuntimeError):await b.send_notice('bot:GroupMessage:123','test')

    async def test_page_cap_continues_after_restart_and_refreshes_home(self):
        b=self.bot;pages={'list.htm':page([1,2],'p2.htm'),'p2.htm':page([3,4],'p3.htm'),'p3.htm':page([5,6])}
        b.fetch_page=AsyncMock(side_effect=lambda url:pages[url.rsplit('/',1)[-1]])
        seen={'https://school.test/info/1/1.htm'}
        await b.fetch(self.rule,seen);key=b.source_key(self.rule)
        self.assertTrue(b.state['cursors'][key]['url'].endswith('p3.htm'));b.save()
        b.state=StateStore(b.path).load();b.fetch_page.reset_mock()
        result=await b.fetch(self.rule,seen)
        self.assertTrue(any(a['url'].endswith('/6.htm') for a in result))
        self.assertEqual(b.fetch_page.call_args_list[0].args[0],self.rule['url'])
        self.assertNotIn(key,b.state['cursors'])

    async def test_repeat_and_cycle_report_pagination_warning(self):
        b=self.bot;b.fetch_page=AsyncMock(return_value=page([1,2],'list.htm'))
        await b.fetch(self.rule,{'old'})
        self.assertIn('分页异常',b.parsing_status['a']['pagination'])
        b.fetch_page=AsyncMock(return_value=page([1,2],'other.htm'))
        await b.fetch(self.rule,{'old'})
        self.assertIn('重复页面',b.parsing_status['a']['pagination'])
        self.assertIn(b.source_key(self.rule),b.state['cursors'])

    async def test_failure_keeps_checkpoint_and_history(self):
        b=self.bot;key=b.source_key(self.rule)
        b.state['cursors']={key:{'kind':'html','url':'https://school.test/p3.htm'}}
        checkpoint=copy.deepcopy(b.state['cursors'])
        b.fetch_page=AsyncMock(side_effect=[page([1,2],'p2.htm'),OSError('network')])
        with self.assertRaises(OSError):await b.fetch(self.rule,{'old'})
        self.assertEqual(b.state['cursors'],checkpoint)

    async def test_unresolved_target_discovery_is_not_lost(self):
        b=self.bot;self.rule['targets']=['GROUP_PENDING']
        key=b.source_key(self.rule);b.state['sources'][key]=[]
        b.fetch=AsyncMock(return_value=[self.article]);await b.check()
        self.assertEqual(len(b.state['deferred']),1);self.assertFalse(b.context.send_message.called)
        b.state=StateStore(b.path).load()
        b.group_choices['GROUP_PENDING']='official:GroupMessage:GROUP_PENDING'
        await b.check()
        self.assertEqual(b.context.send_message.await_count,1)
        self.assertFalse(b.state['deferred']);self.assertFalse(b.state['pending'])

    async def test_per_rule_metadata_options_are_independent(self):
        b=self.bot;self.rule['advanced']={'complete_metadata':False};self.rule['keywords']=['完整']
        second={**copy.deepcopy(self.rule),'id':'b','targets':['bot:GroupMessage:456'],'advanced':{'complete_metadata':True}}
        b.config['subscriptions'].append(second);b.state['sources'][b.source_key(self.rule)]=[]
        b.fetch=AsyncMock(return_value=[{**self.article,'title':'关于...'}])
        b.fetch_page=AsyncMock(return_value='<meta property="og:title" content="关于完整报名工作的通知"><title>关于完整报名工作的通知</title>')
        await b.check()
        self.assertEqual(b.context.send_message.await_count,1)
        self.assertEqual(b.context.send_message.call_args.args[0],'bot:GroupMessage:456')

    async def test_metadata_failure_retries_even_after_history_advanced(self):
        b=self.bot;self.rule['keywords']=['完整'];key=b.source_key(self.rule);b.state['sources'][key]=[]
        article={**self.article,'title':'关于...'}
        b.fetch=AsyncMock(return_value=[article]);b.fetch_page=AsyncMock(side_effect=OSError('offline'))
        # A real network exception is aiohttp/timeout; use the same class here.
        import aiohttp
        b.fetch_page.side_effect=aiohttp.ClientConnectionError('offline')
        await b.check();self.assertEqual(len(b.state['deferred']),1)
        b.metadata_cache.clear()
        b.fetch_page.side_effect=None;b.fetch_page.return_value='<meta property="og:title" content="关于完整报名工作的通知">'
        await b.check()
        self.assertEqual(b.context.send_message.await_count,1);self.assertFalse(b.state['deferred'])

    async def test_missing_publication_date_is_skipped(self):
        b=self.bot;self.rule['keywords']=['完整'];self.rule['message_template']='{title} {date}'
        b.state['sources'][b.source_key(self.rule)]=[]
        b.fetch=AsyncMock(return_value=[{**self.article,'title':'关于...','date':''}])
        b.fetch_page=AsyncMock(return_value='<h1>关于完整报名通知</h1><p>活动时间：2026-12-08</p>')
        await b.check()
        self.assertFalse(b.context.send_message.called)
        self.assertFalse(b.state['deferred'])

    async def test_day_only_list_uses_explicit_detail_timestamp(self):
        b=self.bot;key=b.source_key(self.rule);b.state['sources'][key]=[]
        now=datetime.now(PUBLICATION_TIMEZONE)
        started=now.replace(hour=0,minute=0,second=0,microsecond=0)
        b.state['publication_starts'][key]=started.timestamp()
        published=(now-timedelta(minutes=1)).isoformat(timespec='seconds')
        b.fetch=AsyncMock(return_value=[{**self.article,'date':now.date().isoformat()}])
        b.fetch_page=AsyncMock(return_value=f'<meta name="pubdate" content="{published}">')
        await b.check()
        self.assertEqual(b.context.send_message.await_count,1)
        self.assertIn((self.article['url'],normalize_publication_date(published)),
                      b.store.existing_article_versions(key,[(self.article['url'],published)]))

    async def test_stale_or_future_list_dates_use_detail_timestamp(self):
        b=self.bot;key=b.source_key(self.rule);b.state['sources'][key]=[]
        now=datetime.now(PUBLICATION_TIMEZONE)
        published=(now-timedelta(minutes=1)).replace(microsecond=0)
        b.state['publication_starts'][key]=(published-timedelta(seconds=1)).timestamp()
        articles=[
            {**self.article,'url':'https://school.test/info/1/stale.htm',
             'date':(now-timedelta(days=31)).isoformat(timespec='seconds')},
            {**self.article,'url':'https://school.test/info/1/future.htm',
             'date':(now+timedelta(days=1)).isoformat(timespec='seconds')},
        ]
        b.fetch=AsyncMock(return_value=articles)
        detail_date=published.isoformat(timespec='seconds')
        b.fetch_page=AsyncMock(return_value=f'<meta name="pubdate" content="{detail_date}">')
        await b.check()
        self.assertEqual(b.fetch_page.await_count,2)
        self.assertEqual(b.context.send_message.await_count,2)
        versions={(url,detail_date) for url in (article['url'] for article in articles)}
        self.assertEqual(b.store.existing_article_versions(key,list(versions)),versions)

    async def test_stale_home_page_dates_are_completed_without_deep_archive_fetch(self):
        b=self.bot;key=b.source_key(self.rule)
        old_date=(datetime.now(PUBLICATION_TIMEZONE)-timedelta(days=31)).isoformat(timespec='seconds')
        detail_date=(datetime.now(PUBLICATION_TIMEZONE)-timedelta(minutes=1)).isoformat(timespec='seconds')
        home_url='https://school.test/info/1/home.htm'
        archive_url='https://school.test/info/1/archive.htm'
        b.home_links={key:{home_url}}
        b.page_soup=lambda _:None
        b.fetch_page=AsyncMock(return_value=f'<meta name="pubdate" content="{detail_date}">')
        articles=[
            {**self.article,'url':home_url,'date':old_date},
            {**self.article,'url':archive_url,'date':old_date},
        ]
        completed=await b.complete_publication_dates(articles,self.rule)
        self.assertEqual(b.fetch_page.await_args_list,[call(home_url)])
        self.assertEqual(completed[0]['date'],detail_date)
        self.assertEqual(completed[1]['date'],old_date)

    async def test_conflicting_detail_publication_dates_are_not_sent(self):
        b=self.bot;key=b.source_key(self.rule);b.state['sources'][key]=[]
        now=datetime.now(PUBLICATION_TIMEZONE)
        b.fetch=AsyncMock(return_value=[{**self.article,'date':now.date().isoformat()}])
        b.fetch_page=AsyncMock(return_value=(
            '<meta name="pubdate" content="2026-01-02T10:00:00+08:00">'
            '<meta property="article:published_time" content="2026-01-03T10:00:00+08:00">'))
        await b.check()
        self.assertFalse(b.context.send_message.called)
        self.assertFalse(b.state.get('article_versions', {}).get(key))
        self.assertEqual(b.state['metrics'][key]['category'],'publication-date')

    async def test_disabling_completion_clears_stale_retry_marker(self):
        b=self.bot;self.rule['advanced']={'complete_metadata':False}
        b.metadata_pending={(self.rule['id'],self.article['url'])}
        result=await b.complete_metadata([self.article],self.rule)
        self.assertEqual(result,[self.article]);self.assertFalse(b.metadata_pending)

    async def test_removing_unresolved_target_cancels_its_saved_task(self):
        b=self.bot;self.rule['targets']=['GROUP_PENDING']
        b.state['sources'][b.source_key(self.rule)]=[];b.fetch=AsyncMock(return_value=[self.article])
        await b.check();self.assertEqual(len(b.state['deferred']),1)
        self.rule['targets']=[]
        for item in b.state['deferred'].values():item['next_retry']=0
        await b.check()
        self.assertFalse(b.state['deferred']);self.assertFalse(b.context.send_message.called)

    async def test_failure_retry_restart_and_confirmed_dedup(self):
        b=self.bot;b.state['sources'][b.source_key(self.rule)]=[];b.fetch=AsyncMock(return_value=[self.article])
        b.context.send_message.side_effect=RuntimeError('offline');await b.check()
        self.assertEqual(len(b.state['pending']),1)
        b.state=StateStore(b.path).load();item=next(iter(b.state['pending'].values()))
        self.assertEqual(item['attempts'],1);self.assertGreater(item['next_retry'],time.time())
        item['next_retry']=0;b.context.send_message.side_effect=None;await b.check();await b.check()
        self.assertEqual(b.context.send_message.await_count,2)
        self.assertEqual(len(StateStore(b.path).load()['sent']),1)

    async def test_due_delivery_precedes_slow_source(self):
        b=self.bot;b.enqueue_article(self.rule,self.article,'bot:GroupMessage:123')
        events=[]
        async def send(*_):events.append('send');return True
        async def fetch(*_):events.append('fetch');return [self.article]
        b.context.send_message.side_effect=send;b.fetch=fetch
        await b.check();self.assertEqual(events[0],'send')

    async def test_parallel_sources_allow_fast_site_to_send(self):
        b=self.bot;second={**copy.deepcopy(self.rule),'id':'b','url':'https://other.test/list.htm'}
        b.config['subscriptions'].append(second)
        start=datetime.now(PUBLICATION_TIMEZONE).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
        for rule in b.rules():
            key=b.source_key(rule);b.state['sources'][key]=[];b.state['publication_starts'][key]=start
        slow=asyncio.Event();fast_sent=asyncio.Event()
        async def fetch(rule, seen):
            if rule['id']=='a':await slow.wait()
            return [{**self.article,'url':rule['url']+'/article123.htm'}]
        async def send(*_):fast_sent.set();return True
        b.fetch=fetch;b.context.send_message.side_effect=send
        task=asyncio.create_task(b.check())
        try:await asyncio.wait_for(fast_sent.wait(),2)
        finally:slow.set();await task
        self.assertEqual(b.context.send_message.await_count,2)

    async def test_other_source_save_cannot_commit_unprocessed_cursor(self):
        b=self.bot;second={**copy.deepcopy(self.rule),'id':'b','url':'https://other.test/list.htm'}
        b.config['subscriptions'].append(second)
        key=b.source_key(self.rule)
        start=datetime.now(PUBLICATION_TIMEZONE).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
        for rule in b.rules():
            source=b.source_key(rule);b.state['sources'][source]=[];b.state['publication_starts'][source]=start
        metadata_started=asyncio.Event();allow_metadata=asyncio.Event();other_sent=asyncio.Event()
        async def fetch_page(url):return page([1,2],'p2.htm') if 'school.test' in url else page([3,4])
        async def metadata(articles,rule):
            if rule['id']=='a' and rule.get('advanced',{}).get('complete_metadata',True):
                metadata_started.set();await allow_metadata.wait()
            return articles
        async def send(*_):other_sent.set();return True
        b.fetch_page=fetch_page;b.complete_metadata=metadata;b.context.send_message.side_effect=send
        task=asyncio.create_task(b.check())
        try:
            await asyncio.wait_for(metadata_started.wait(),2)
            await asyncio.wait_for(other_sent.wait(),2)
            persisted=StateStore(b.path).load()
            self.assertNotIn(key,persisted.get('cursors',{}))
            self.assertEqual(persisted['sources'][key],[])
        finally:
            allow_metadata.set();await task
        persisted=StateStore(b.path).load()
        self.assertIn(key,persisted['cursors'])
        self.assertEqual(len(persisted['sources'][key]),2)

    async def test_cancel_check_cleans_source_tasks_and_preserves_queue(self):
        b=self.bot;started=asyncio.Event();cancelled=asyncio.Event()
        async def fetch(*_):
            started.set()
            try:await asyncio.Event().wait()
            finally:cancelled.set()
        b.fetch=fetch;task=asyncio.create_task(b.check());await started.wait();task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertTrue(cancelled.is_set());self.assertFalse(b.lock.locked())

    async def test_terminate_cancels_task_closes_session_and_saves(self):
        b=self.bot
        b.task=asyncio.create_task(asyncio.Event().wait())
        session=await b.http()._session()
        await b.terminate()
        self.assertTrue(b.task.cancelled());self.assertTrue(session.closed)
        self.assertTrue(b.path.with_suffix('.sqlite3').exists())

    async def test_metadata_worker_failure_cancels_other_requests(self):
        b=self.bot;waiting=asyncio.Event();cancelled=asyncio.Event()
        articles=[{**self.article,'title':'关于...','url':'https://school.test/info/1/'+str(i)+'.htm'} for i in range(2)]
        async def fetch(url):
            if url.endswith('/0.htm'):
                await waiting.wait();raise OSError('unexpected transport error')
            waiting.set()
            try:await asyncio.Event().wait()
            finally:cancelled.set()
        b.fetch_page=fetch
        with self.assertRaises(OSError):await b.complete_metadata(articles,self.rule)
        self.assertTrue(cancelled.is_set())

    async def test_sent_confirmation_save_failure_not_misreported_as_send_failure(self):
        b=self.bot;b.enqueue_article(self.rule,self.article,'bot:GroupMessage:123')
        original=b.save;count=0
        def save():
            nonlocal count
            count+=1
            if count==2:raise OSError('disk full')
            original()
        b.save=save
        with self.assertRaises(OSError):await b.flush_pending()
        self.assertEqual(b.context.send_message.await_count,1)
        # A restart can retry the unconfirmed message: this risk is explicit.
        self.assertEqual(len(StateStore(b.path).load()['pending']),1)


class StorageTests(unittest.TestCase):
    def test_publication_date_normalization_and_window(self):
        today=date.today()
        self.assertEqual(normalize_publication_date(today.strftime('%Y/%m/%d')),today.isoformat())
        chinese_date=f'{today.year}年{today.month:02d}月{today.day:02d}日'
        self.assertEqual(normalize_publication_date(chinese_date),today.isoformat())
        self.assertEqual(normalize_publication_date('2026年1月2日 11时04分'),'2026-01-02T11:04+08:00')
        self.assertEqual(normalize_publication_date('2026-01-02T03:04:05Z'),'2026-01-02T11:04:05+08:00')
        self.assertFalse(normalize_publication_date('not a date'))
        self.assertTrue(is_recent_publication(today.isoformat(),today))
        self.assertFalse(is_recent_publication((today-timedelta(days=31)).isoformat(),today))
        start=time.mktime((today-timedelta(days=2)).timetuple())
        self.assertFalse(is_after_start((today-timedelta(days=3)).isoformat(),start))
        self.assertTrue(is_after_start(today.isoformat(),start))
        same_day_start=datetime.combine(today,datetime.min.time(),PUBLICATION_TIMEZONE).timestamp()
        self.assertFalse(is_after_start(today.isoformat(),same_day_start))
        self.assertTrue(is_after_start(
            normalize_publication_date(datetime.combine(today,datetime.min.time(),PUBLICATION_TIMEZONE)
                                       .replace(hour=1).isoformat()),same_day_start))

    def test_unknown_newer_schema_is_rejected(self):
        with self.assertRaisesRegex(ValueError,'高于当前支持版本'):
            StateStore.validate({'schema_version':SCHEMA_VERSION+1})

    def test_lossless_legacy_import_and_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/'state.json'
            state={'sources':{'a':['https://public.example/a'],'empty':[]},'sent':{'old':time.time()},'pending':{},'groups':{'label':'bot:GroupMessage:123'}}
            raw=json.dumps(state);p.write_text(raw,'utf-8')
            store=StateStore(p);loaded=store.load()
            self.assertEqual(loaded['sources'],state['sources'])
            self.assertEqual(loaded['sent'],state['sent'])
            self.assertEqual(p.read_text('utf-8'),raw)
            state['sources']['a'].append('https://public.example/b');store.save(state)
            self.assertEqual(StateStore(p).load()['sources'],{'a':[],'empty':[]})
            store.export(Path(folder)/'export.json')
            self.assertEqual(json.loads((Path(folder)/'export.json').read_text('utf-8'))['sources'],
                             {'a':[],'empty':[]})

    def test_sent_fingerprints_and_article_versions_expire_after_30_days(self):
        with tempfile.TemporaryDirectory() as folder:
            store=StateStore(Path(folder)/'state.json')
            old=time.time()-(31*24*60*60)
            current=time.time()
            state={'sources':{'source':[]},'pending':{},'sent':{'old':old,'current':current},
                   'article_versions':{'source':[
                       {'url':'https://public.example/old','published_at':(date.today()-timedelta(days=31)).isoformat()},
                       {'url':'https://public.example/recent','published_at':time.strftime('%Y-%m-%d')}]}}
            store.save(state)
            loaded=StateStore(store.legacy).load()
            self.assertEqual(set(loaded['sent']),{'current'})
            self.assertEqual(StateStore(store.legacy).load(include_sent=False)['sent'],{})
            self.assertFalse(store.has_sent('old'))
            self.assertEqual(loaded['sources']['source'],['https://public.example/recent'])

    def test_application_save_drops_loaded_history_from_memory(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'state.json'
            store=StateStore(path)
            state={'sources':{'source':['https://public.example/a']},'pending':{},'sent':{}}
            state['article_versions']={'source':[{'url':'https://public.example/a',
                                                   'published_at':time.strftime('%Y-%m-%d')}]}
            store.save(state)
            bot=object.__new__(m.SchoolNotices)
            bot.path=path
            bot.store=StateStore(path)
            bot.state=bot.store.load(include_sent=False)
            self.assertTrue(bot.state['sources']['source'])
            bot.save()
            self.assertEqual(bot.state['sources']['source'],[])
            self.assertEqual(StateStore(path).load()['sources']['source'],
                             ['https://public.example/a'])

    def test_load_can_skip_full_article_history(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'state.json'
            store=StateStore(path)
            state={'sources':{'source':['https://public.example/a','https://public.example/b']},
                   'pending':{},'sent':{},'article_versions':{'source':[
                       {'url':'https://public.example/a','published_at':time.strftime('%Y-%m-%d')},
                       {'url':'https://public.example/b','published_at':time.strftime('%Y-%m-%d')}]}}
            store.save(state)
            loaded=StateStore(path).load(include_sent=False,include_sources=False)
            self.assertEqual(loaded['sources'],{'source':[]})
            self.assertEqual(store.existing_articles('source',state['sources']['source']),
                             set(state['sources']['source']))

    def test_invalid_sent_fingerprint_time_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            store=StateStore(Path(folder)/'state.json')
            for timestamp in (float('nan'),float('inf'),-1):
                state={'sources':{},'pending':{},'sent':{'bad':timestamp}}
                with self.subTest(timestamp=timestamp),self.assertRaises(ValueError):
                    store.save(state)

    def test_failed_transaction_keeps_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            store=StateStore(Path(folder)/'state.json');state=store.load()
            store.save(state)
            db=store.connect()
            try:
                db.execute("""CREATE TRIGGER reject_sent BEFORE INSERT ON sent
                              BEGIN SELECT RAISE(ABORT, 'sent insert rejected'); END""")
            finally:
                db.close()
            broken=copy.deepcopy(state)
            broken['sources']={'a':['https://public.example/a']}
            broken['sent']={'new-delivery':time.time()}
            with self.assertRaises(sqlite3.IntegrityError):store.save(broken)
            loaded=StateStore(store.legacy).load()
            self.assertEqual(loaded['sources'],state['sources'])
            self.assertEqual(loaded['sent'],state['sent'])

    def test_invalid_persisted_task_fields_are_rejected(self):
        valid_article={'title':'通知','url':'https://public.example/a'}
        invalid_states=[
            {'pending':{'p':{'target':'group','article':valid_article,'rule_ids':'rule'}}},
            {'pending':{'p':{'target':'group','article':{'title':'通知'},'rule_ids':['rule']}}},
            {'deferred':{'d':{'rule_id':'rule','article':valid_article,'targets':'group'}}},
            {'deferred':{'d':{'rule_id':'rule','article':valid_article,'targets':['group'],'created_at':float('inf')}}},
            {'cursors':{'source':{'kind':'ajax','number':0}}},
            {'latest':{'source':{'title':12,'url':'https://public.example/a'}}},
        ]
        for extra in invalid_states:
            with self.subTest(extra=extra),self.assertRaises(ValueError):
                StateStore.validate({'sources':{},'pending':{},'sent':{},**extra})

    def test_removed_source_versions_are_deleted_from_database(self):
        with tempfile.TemporaryDirectory() as folder:
            store=StateStore(Path(folder)/'state.json');state=store.load()
            today=date.today().isoformat()
            state['sources']={'a':[],'b':[]}
            state['article_versions']={'a':[{'url':'https://public.example/a','published_at':today}],
                                       'b':[{'url':'https://public.example/b','published_at':today}]}
            store.save(state)
            state['sources']={'a':[]}
            state['article_versions']={}
            store.save(state)
            self.assertEqual(StateStore(store.legacy).load()['sources'],
                             {'a':['https://public.example/a']})

    def test_article_versions_survive_rotation_until_retention_expires(self):
        with tempfile.TemporaryDirectory() as folder:
            store=StateStore(Path(folder)/'state.json');state=store.load()
            today=date.today().isoformat()
            state['sources']={'a':[]}
            state['article_versions']={'a':[{'url':'https://public.example/a','published_at':today},
                                             {'url':'https://public.example/b','published_at':today}]}
            store.save(state)
            state['article_versions']={'a':[{'url':'https://public.example/c','published_at':today}]}
            store.save(state)
            loaded=StateStore(store.legacy).load()['sources']['a']
            self.assertIn('https://public.example/a', loaded)


    def test_corrupt_database_and_legacy_fail_closed(self):
        for suffix,raw in [('json','{bad'),('sqlite3','not a database')]:
            with tempfile.TemporaryDirectory() as folder:
                p=Path(folder)/'state.json';p.with_suffix('.'+suffix).write_text(raw,'utf-8')
                with self.assertRaises((ValueError,sqlite3.DatabaseError)):StateStore(p).load()

    def test_url_normalization_preserves_selectors(self):
        self.assertEqual(canonical_url('https://EXAMPLE.edu.cn:443/info/%31/2.htm?utm_source=x#top'),'https://example.edu.cn/info/1/2.htm')
        self.assertEqual(canonical_url('https://example.edu.cn/view?b=2&id=3'),canonical_url('https://example.edu.cn/view?id=3&b=2'))
        self.assertNotEqual(canonical_url('https://example.edu.cn/view?id=3'),canonical_url('https://example.edu.cn/view?id=4'))
