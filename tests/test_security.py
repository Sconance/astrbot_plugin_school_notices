import asyncio
import socket
import time
import gzip
import zlib
import unittest
from unittest.mock import AsyncMock, patch
from tests.support import load_plugin

m = load_plugin()
from school_under_test.fetcher import (PublicFetcher, PublicResolver, PublicConnector,
    UnsafeAddress, AccessRestricted, ResponseTooLarge, validate_url, public_ip, decode_json, bounded_body)


class Content:
    def __init__(self, chunks): self.chunks = chunks
    async def iter_chunked(self, size):
        for chunk in self.chunks: yield chunk


class Response:
    def __init__(self, status=200, location=None, body=b'public', length=None):
        self.status=status; self.headers={'Location':location} if location else {}
        self.content=Content([body]); self.content_length=length
        self.url='https://public.example/list'
    def raise_for_status(self): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *_): pass


class Session:
    def __init__(self, responses): self.responses=list(responses);self.calls=[]
    def request(self, method, url, **kwargs):
        self.calls.append((method,url,kwargs));return self.responses.pop(0)


class SecurityTests(unittest.IsolatedAsyncioTestCase):
    def test_private_and_metadata_addresses(self):
        for value in ['127.0.0.1','0.0.0.0','10.0.0.1','172.16.0.1','192.168.0.1',
                      '169.254.169.254','100.100.100.200','168.63.129.16','::1','::',
                      'fe80::1','fc00::1','::ffff:8.8.8.8','64:ff9b::808:808',
                      '2002:0808:0808::1','ff02::1','8.8.8.8%eth0']:
            with self.subTest(value=value), self.assertRaises(UnsafeAddress): public_ip(value)
        self.assertEqual(public_ip('8.8.8.8'),'8.8.8.8')
        self.assertEqual(public_ip('2606:4700:4700::1111'),'2606:4700:4700::1111')

    def test_url_obfuscation_and_schemes(self):
        for url in ['file:///etc/passwd','ftp://school.edu.cn','http://localhost./',
                    'http://2130706433/','http://0177.0.0.1/','http://0x7f000001/',
                    'http://127.1/','https://a.local/','http://user:pass@school.edu.cn/',
                    'https://school.edu.cn:0/','https://school.edu.cn\\@127.0.0.1/',
                    'https://school.edu.cn/\r\nx','http://[fe80::1%25eth0]/']:
            with self.subTest(url=url), self.assertRaises(UnsafeAddress): validate_url(url)
        self.assertEqual(validate_url('https://school.edu.cn/list.htm').hostname,'school.edu.cn')
        self.assertEqual(validate_url('https://school.edu.cn:8443/list.htm').port,8443)

    async def test_dns_rebinding_mixed_and_second_answer(self):
        underlying=AsyncMock()
        underlying.resolve.side_effect=[
            [{'host':'8.8.8.8','port':443,'family':socket.AF_INET}],
            [{'host':'127.0.0.1','port':443,'family':socket.AF_INET}],
            [{'host':'8.8.8.8'},{'host':'10.1.1.1'}]]
        resolver=PublicResolver(underlying)
        self.assertEqual((await resolver.resolve('school.edu.cn',443))[0]['host'],'8.8.8.8')
        for _ in range(2):
            with self.assertRaises(UnsafeAddress): await resolver.resolve('school.edu.cn',443)
        await resolver.close();underlying.close.assert_awaited_once()

    async def test_actual_peer_check_closes_unexpected_connection(self):
        transport=unittest.mock.Mock()
        transport.get_extra_info.return_value=('10.0.0.5',443)
        with patch('aiohttp.TCPConnector._wrap_create_connection',new=AsyncMock(return_value=(transport,object()))):
            connector=PublicConnector()
            try:
                with self.assertRaises(UnsafeAddress): await connector._wrap_create_connection()
                transport.close.assert_called_once()
            finally: await connector.close()

    async def test_public_peer_must_match_checked_dns_destination(self):
        transport=unittest.mock.Mock();transport.get_extra_info.return_value=('1.1.1.1',443)
        with patch('aiohttp.TCPConnector._wrap_create_connection',new=AsyncMock(return_value=(transport,object()))):
            connector=PublicConnector()
            try:
                with self.assertRaises(UnsafeAddress):
                    await connector._wrap_create_connection(addr_infos=[(socket.AF_INET,socket.SOCK_STREAM,6,'',('8.8.8.8',443))])
                transport.close.assert_called_once()
            finally: await connector.close()

    async def test_same_host_requests_are_spaced(self):
        fetch=PublicFetcher();session=Session([Response(),Response()])
        fetch._session=AsyncMock(return_value=session)
        started=time.monotonic()
        await asyncio.gather(fetch.request('https://public.example/a'),fetch.request('https://public.example/b'))
        self.assertGreaterEqual(time.monotonic()-started,0.45)
        self.assertEqual(len(session.calls),2)

    async def test_dynamic_private_endpoint_rejected_before_session_created(self):
        fetch=PublicFetcher();fetch._session=AsyncMock()
        with self.assertRaises(UnsafeAddress):await fetch.request('http://10.1.1.1/api',method='POST',data={'page':1})
        fetch._session.assert_not_awaited()

    async def test_redirect_private_target_never_requested(self):
        fetch=PublicFetcher();session=Session([Response(302,'http://169.254.169.254/latest/meta-data/')])
        fetch._session=AsyncMock(return_value=session)
        with self.assertRaises(UnsafeAddress): await fetch.request('https://public.example/list')
        self.assertEqual(len(session.calls),1)
        self.assertFalse(session.calls[0][2]['allow_redirects'])
        self.assertIsNone(session.calls[0][2]['proxy'])

    async def test_every_redirect_and_post_use_same_policy(self):
        fetch=PublicFetcher();session=Session([Response(302,'https://other.example/page'),Response(302,'http://127.0.0.1/')])
        fetch._session=AsyncMock(return_value=session)
        with self.assertRaises(UnsafeAddress): await fetch.request('https://public.example/list')
        self.assertEqual(len(session.calls),2)
        fetch=PublicFetcher();session=Session([Response(307,'https://other.example/page')])
        fetch._session=AsyncMock(return_value=session)
        with self.assertRaises(AccessRestricted): await fetch.request('https://public.example/api',method='POST',data={'page':1})
        self.assertEqual(len(session.calls),1)

    async def test_size_limit_on_decompressed_body_and_header(self):
        for response in [Response(body=b'x'*4_000_001),Response(length=4_000_001)]:
            fetch=PublicFetcher();fetch._session=AsyncMock(return_value=Session([response]))
            with self.assertRaises(ResponseTooLarge): await fetch.request('https://public.example/')

    async def test_compressed_bomb_is_bounded_inside_decoder(self):
        response=Response(body=gzip.compress(b'x'*10_000_000))
        response.headers['Content-Encoding']='gzip'
        with self.assertRaises(ResponseTooLarge):await bounded_body(response)

    async def test_valid_compressed_public_responses(self):
        raw=b'<html>public notice</html>'
        for encoding,data in [('gzip',gzip.compress(raw)),('deflate',zlib.compress(raw)),('deflate',zlib.compress(raw)[2:-4])]:
            response=Response(body=data);response.headers['Content-Encoding']=encoding
            with self.subTest(encoding=encoding):self.assertEqual(await bounded_body(response),raw)

    async def test_truncated_compressed_data_is_not_parse_success(self):
        response=Response(body=gzip.compress(b'public')[:-5]);response.headers['Content-Encoding']='gzip'
        with self.assertRaises(ValueError):await bounded_body(response)

    async def test_session_reused_and_closed(self):
        fetch=PublicFetcher()
        a=await fetch._session();b=await fetch._session()
        self.assertIs(a,b);self.assertFalse(a.trust_env)
        self.assertFalse(a.connector._use_dns_cache)
        await fetch.close();self.assertTrue(a.closed)
        with self.assertRaises(RuntimeError):await fetch._session()

    async def test_cancellation_propagates_without_retry(self):
        fetch=PublicFetcher();fetch.request_once=AsyncMock(side_effect=asyncio.CancelledError)
        with self.assertRaises(asyncio.CancelledError): await fetch.request('https://public.example/')
        self.assertEqual(fetch.request_once.await_count,1)

    async def test_transient_retry_and_security_no_retry(self):
        fetch=PublicFetcher();fetch.request_once=AsyncMock(side_effect=[asyncio.TimeoutError,asyncio.TimeoutError,(b'ok','https://public.example/')])
        with patch('school_under_test.fetcher.asyncio.sleep',new=AsyncMock()):
            self.assertEqual((await fetch.request('https://public.example/'))[0],b'ok')
        self.assertEqual(fetch.request_once.await_count,3)
        fetch.request_once=AsyncMock(side_effect=UnsafeAddress('blocked'))
        with self.assertRaises(UnsafeAddress):await fetch.request('https://public.example/')
        self.assertEqual(fetch.request_once.await_count,1)

    def test_malformed_json_and_html_limits(self):
        with self.assertRaises(ValueError): decode_json(b'{bad')
        with self.assertRaises(ValueError): m.parse_page('<a>'*60001,'https://school.edu.cn/')
        with self.assertRaises(ValueError):m.parse_page('<div>'*150+'text'+'</div>'*150,'https://school.edu.cn/')

    def test_one_malicious_link_does_not_break_valid_list(self):
        raw='<ul><li><a href="http://[broken">恶意通知标题</a></li><li><a href="https://school.edu.cn:broken/info/1/7.htm">坏端口通知标题</a></li><li><a href="/info/1/1.htm">关于考试安排的通知</a></li><li><a href="/info/1/2.htm">关于选课安排的通知</a></li></ul>'
        self.assertEqual(len(m.parse_articles(raw,'https://school.edu.cn/')),2)
