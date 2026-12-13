import asyncio
import copy
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from tests.support import load_plugin

m=load_plugin()
from school_under_test.storage import StateStore
from school_under_test.urls import canonical_url


def page(ids, following=None):
    return '<ul class="notices">'+''.join(
        f'<li><a href="/info/1/{i}.htm">关于考试报名安排{i}的通知</a><time>2026-12-08</time></li>' for i in ids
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
        self.article={'title':'关于报名的通知','url':'https://school.test/info/1/9.htm','date':'2026-12-08'}

    async def test_old_article_on_first_page_does_not_hide_new_page(self):
        b=self.bot;pages={'list.htm':page([1,2],'p2.htm'),'p2.htm':page([3,4])}
        b.fetch_page=AsyncMock(side_effect=lambda url:pages[url.rsplit('/',1)[-1]])
        result=await b.fetch(self.rule,{'https://school.test/info/1/2.htm'})
        self.assertEqual({a['url'].rsplit('/',1)[-1] for a in result},{'1.htm','2.htm','3.htm','4.htm'})
        self.assertEqual(b.fetch_page.await_count,2)

    async def test_upgrade_baseline_skips_archives_but_delivers_later_home_updates(self):
        b=self.bot;key=b.source_key(self.rule);b.state['sources'][key]=['https://school.test/info/1/1.htm']
        b.state['baseline_sources']={key:{'home_recorded':False,'started_at':time.time()}}
        pages={'list.htm':page([1,2],'p2.htm'),'p2.htm':page([3,4],'p3.htm'),'p3.htm':page([5,6])}
        b.fetch_page=AsyncMock(side_effect=lambda url:pages[url.rsplit('/',1)[-1]])
        await b.check();self.assertFalse(b.context.send_message.called)
        self.assertIn(key,b.state['baseline_sources']);b.state=StateStore(b.path).load()
        pages['list.htm']=page([7,1],'p2.htm')
        await b.check()
        self.assertEqual(b.context.send_message.await_count,1)
        self.assertFalse(b.state['baseline_sources'])
        self.assertIn('https://school.test/info/1/6.htm',b.state['sources'][key])

    async def test_new_subscription_records_deep_archives_without_sending(self):
        b=self.bot;pages={'list.htm':page([1,2],'p2.htm'),'p2.htm':page([3,4])}
        b.fetch_page=AsyncMock(side_effect=lambda url:pages[url.rsplit('/',1)[-1]])
        await b.check();await b.check()
        self.assertFalse(b.context.send_message.called)
        self.assertEqual(len(b.state['sources'][b.source_key(self.rule)]),4)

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

    async def test_date_only_completion_stays_pending_for_title(self):
        b=self.bot;self.rule['keywords']=['完整'];self.rule['message_template']='{title} {date}'
        b.state['sources'][b.source_key(self.rule)]=[]
        b.fetch=AsyncMock(return_value=[{**self.article,'title':'关于...','date':''}])
        b.fetch_page=AsyncMock(return_value='<meta name="pubdate" content="2026-12-08">')
        await b.check()
        self.assertFalse(b.context.send_message.called);self.assertEqual(len(b.state['deferred']),1)
        self.assertTrue(next(iter(b.state['deferred'].values()))['article']['_metadata_pending'])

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
        for rule in b.rules():b.state['sources'][b.source_key(rule)]=[]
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
        for rule in b.rules():b.state['sources'][b.source_key(rule)]=[]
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
    def test_lossless_legacy_import_and_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/'state.json'
            state={'sources':{'a':['https://public.example/a'],'empty':[]},'sent':{'old':time.time()},'pending':{},'groups':{'label':'bot:GroupMessage:123'}}
            raw=json.dumps(state);p.write_text(raw,'utf-8')
            store=StateStore(p);self.assertEqual(store.load(),state);self.assertEqual(p.read_text('utf-8'),raw)
            state['sources']['a'].append('https://public.example/b');store.save(state)
            self.assertEqual(StateStore(p).load(),state)
            store.export(Path(folder)/'export.json');self.assertEqual(json.loads((Path(folder)/'export.json').read_text('utf-8')),state)

    def test_old_sent_fingerprints_are_retained(self):
        with tempfile.TemporaryDirectory() as folder:
            store=StateStore(Path(folder)/'state.json')
            old=time.time()-(400*24*60*60)
            current=time.time()
            state={'sources':{},'pending':{},'sent':{'old':old,'current':current}}
            store.save(state)
            loaded=StateStore(store.legacy).load()
            self.assertEqual(set(loaded['sent']),{'old','current'})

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
            state['sources']={'a':['https://public.example/a']};store.save(state)
            broken=copy.deepcopy(state);broken['sent']={'bad':None};broken['pending']={}
            with self.assertRaises(ValueError):store.save(broken)
            self.assertEqual(StateStore(store.legacy).load(),state)

    def test_removed_source_history_is_deleted_from_database(self):
        with tempfile.TemporaryDirectory() as folder:
            store=StateStore(Path(folder)/'state.json');state=store.load()
            state['sources']={'a':['https://public.example/a'],'b':['https://public.example/b']}
            store.save(state)
            state['sources']={'a':['https://public.example/a']}
            store.save(state)
            self.assertEqual(StateStore(store.legacy).load()['sources'],
                             {'a':['https://public.example/a']})

    def test_existing_source_history_is_not_deleted_by_article_rotation(self):
        with tempfile.TemporaryDirectory() as folder:
            store=StateStore(Path(folder)/'state.json');state=store.load()
            state['sources']={'a':['https://public.example/a','https://public.example/b']}
            store.save(state)
            state['sources']={'a':['https://public.example/b','https://public.example/c']}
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
