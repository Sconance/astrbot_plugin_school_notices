"""Public HTTP only: validate DNS inside the connector, pin each connection, check redirects."""
import asyncio
import ipaddress
import json
import random
import re
import socket
import time
import zlib
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver


class FetchError(ValueError):
    category = 'request'


class UnsafeAddress(FetchError):
    category = 'security'


class AccessRestricted(FetchError):
    category = 'permission'


class ResponseTooLarge(FetchError):
    category = 'response'


class NotModified(Exception):
    """服务端确认页面与缓存版本一致（HTTP 304），不需要重新下载。"""


class ListingUnchanged(Exception):
    """列表页未变化，本轮可以跳过解析与原文补全。"""


def public_ip(value):
    try:
        if '%' in str(value):
            raise ValueError('scoped address')
        address = ipaddress.ip_address(value)
    except ValueError as exc:
        raise UnsafeAddress('服务器返回了无效连接地址') from exc
    # Block translation/tunnel ranges, mapped IPv4 and scoped addresses as well.
    if (not address.is_global or address.is_multicast or address.is_reserved
            or str(address) == '168.63.129.16'
            or getattr(address, 'ipv4_mapped', None) is not None
            or getattr(address, 'sixtofour', None) is not None
            or getattr(address, 'teredo', None) is not None
            or address in ipaddress.ip_network('64:ff9b::/96')
            or address in ipaddress.ip_network('64:ff9b:1::/48')):
        raise UnsafeAddress('仅允许访问公网地址')
    return str(address)


def validate_url(url):
    if not isinstance(url, str) or len(url) > 8192 or re.search(r'[\x00-\x20\x7f\\]', url):
        raise UnsafeAddress('网址格式不正确')
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise UnsafeAddress('网址格式不正确') from exc
    if parts.scheme not in ('https', 'http') or not host or parts.username is not None or parts.password is not None:
        raise UnsafeAddress('仅允许无账号信息的 HTTP/HTTPS 公网网址')
    if port == 0:
        raise UnsafeAddress('网站端口不正确')
    host = host.rstrip('.').lower()
    if '%' in host or host == 'localhost' or host.endswith(('.localhost', '.local', '.internal', '.lan', '.home', '.invalid')):
        raise UnsafeAddress('禁止访问本机或内部主机')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        # Legacy numeric IPv4 forms must not be treated as ordinary hostnames.
        if re.fullmatch(r'(?:0x[0-9a-f]+|[0-9.]+)', host, re.I) or '.' not in host:
            raise UnsafeAddress('禁止使用非标准地址')
    else:
        public_ip(host)
    return parts


class PublicResolver(AbstractResolver):
    """Resolve once for a connection and return only checked numeric destinations."""
    def __init__(self, resolver=None):
        self.resolver = resolver or aiohttp.resolver.ThreadedResolver()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        records = await self.resolver.resolve(host, port, family)
        if not records:
            raise UnsafeAddress('DNS没有返回公网地址')
        # Reject the entire DNS answer if it mixes public and internal addresses.
        for record in records:
            public_ip(record['host'])
        return records

    async def close(self):
        await self.resolver.close()


class PublicConnector(aiohttp.TCPConnector):
    async def _wrap_create_connection(self, *args, **kwargs):
        expected = {public_ip(record[4][0]) for record in kwargs.get('addr_infos', [])}
        transport, protocol = await super()._wrap_create_connection(*args, **kwargs)
        try:
            peer = transport.get_extra_info('peername')
            if not peer:
                raise UnsafeAddress('无法确认实际连接地址')
            address = public_ip(peer[0])
            if expected and address not in expected:
                raise UnsafeAddress('实际连接地址与已校验DNS结果不一致')
        except BaseException:
            transport.close()
            raise
        return transport, protocol


async def bounded_body(response):
    """Bound decompression itself, not just the already-inflated aiohttp buffer."""
    limit = 4_000_000
    if response.content_length and response.content_length > limit:
        raise ResponseTooLarge('响应超过4MB')
    encoding = response.headers.get('Content-Encoding', 'identity').lower().strip()
    if encoding not in ('identity', '', 'gzip', 'deflate'):
        raise FetchError('网站使用了不支持的响应压缩格式')
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS if encoding == 'gzip' else zlib.MAX_WBITS) if encoding in ('gzip', 'deflate') else None
    chunks, size, wire_size = [], 0, 0
    first = True
    async for chunk in response.content.iter_chunked(65536):
        wire_size += len(chunk)
        if wire_size > limit:
            raise ResponseTooLarge('压缩响应超过4MB')
        try:
            decoded = decoder.decompress(chunk, limit - size + 1) if decoder else chunk
        except zlib.error as exc:
            if encoding != 'deflate' or not first:
                raise FetchError('压缩响应损坏') from exc
            decoder = zlib.decompressobj(-zlib.MAX_WBITS)
            try:
                decoded = decoder.decompress(chunk, limit - size + 1)
            except zlib.error as exc:
                raise FetchError('压缩响应损坏') from exc
        first = False
        size += len(decoded)
        if size > limit or decoder and decoder.unconsumed_tail:
            raise ResponseTooLarge('响应解压后超过4MB')
        chunks.append(decoded)
    if decoder:
        if not decoder.eof or decoder.unused_data:
            raise FetchError('压缩响应截断或包含多余数据')
        tail = decoder.flush(limit - size + 1)
        if size + len(tail) > limit:
            raise ResponseTooLarge('响应解压后超过4MB')
        chunks.append(tail)
    if not size:
        raise FetchError('网站返回空响应')
    return b''.join(chunks)


class PublicFetcher:
    def __init__(self):
        self.session = None
        self.resolver = None
        self.gate = asyncio.Semaphore(6)
        self.host_gates = {}
        self.last_request = {}
        self.closed = False

    @staticmethod
    def pace():
        """同域两次请求的间隔：0.5 秒起步，再随机加 0–0.4 秒，下限不变、节奏不固定。"""
        return 0.5 + random.uniform(0, 0.4)

    async def _session(self):
        if self.closed:
            raise RuntimeError('请求服务已关闭')
        if self.session is None or self.session.closed:
            if self.resolver is not None:
                await self.resolver.close()
            self.resolver = PublicResolver()
            connector = PublicConnector(resolver=self.resolver, use_dns_cache=False,
                                        limit=6, limit_per_host=2, family=socket.AF_UNSPEC)
            self.session = aiohttp.ClientSession(connector=connector,
                timeout=aiohttp.ClientTimeout(total=25, connect=8, sock_read=15),
                trust_env=False, auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar(),
                headers={'User-Agent': 'AstrBot-SchoolNotices/1.6 (+public notices)',
                         'Accept-Encoding': 'gzip, deflate'})
        return self.session

    async def request_once(self, url, *, method='GET', data=None, referer=None,
                           extra_headers=None, meta=None):
        validate_url(url)
        session = await self._session()
        current = url
        for redirect in range(6):
            parts = validate_url(current)
            if re.search(r'/(?:authserver|cas/login|system/resource/code/auth|module/permissionread)(?:/|\.|$)', parts.path, re.I):
                raise AccessRestricted('页面转入认证或权限检查入口')
            host = parts.hostname.lower().rstrip('.')
            if host not in self.host_gates:
                if len(self.host_gates) >= 512:
                    raise FetchError('本轮访问的不同主机过多')
                self.host_gates[host] = asyncio.Lock()
            async with self.host_gates[host]:
                gap = self.pace()
                await asyncio.sleep(max(0, gap - (time.monotonic() - self.last_request.get(host, 0))))
                self.last_request[host] = time.monotonic()
                async with self.gate:
                    headers = dict(extra_headers or {})
                    if referer:
                        headers['Referer'] = referer
                    async with session.request(method, current, data=data, headers=headers,
                                               allow_redirects=False, proxy=None) as response:
                        if response.status in (301, 302, 303, 307, 308):
                            location = response.headers.get('Location')
                            if not location:
                                raise FetchError('跳转响应缺少目标网址')
                            following = urljoin(str(response.url), location)
                            validate_url(following)
                            # Never replay public-list POST forms to a new endpoint.
                            if method != 'GET':
                                raise AccessRestricted('动态接口发生跳转')
                            current = following
                            continue
                        if response.status in (401, 403, 412):
                            raise AccessRestricted(f'网站限制公开访问（HTTP {response.status}）')
                        if response.status == 304:
                            # 校验值命中：页面没变，调用方按“未变化”处理。
                            if meta is not None:
                                meta['status'] = 304
                            raise NotModified(current)
                        response.raise_for_status()
                        if response.status != 200:
                            raise FetchError(f'网站未返回文章内容（HTTP {response.status}）')
                        if meta is not None:
                            meta['status'] = 200
                            meta['headers'] = response.headers
                        return await bounded_body(response), str(response.url)
        raise FetchError('网站跳转超过5次')

    async def request(self, url, **kwargs):
        validate_url(url)
        meta = kwargs.pop('meta', None)
        for attempt in range(3):
            try:
                if meta is not None:
                    meta.clear()
                return await self.request_once(url, meta=meta, **kwargs)
            except (asyncio.TimeoutError, aiohttp.ClientConnectionError,
                    aiohttp.ClientPayloadError, aiohttp.ClientResponseError) as exc:
                if isinstance(exc, aiohttp.ClientResponseError) and exc.status not in (408, 429, 500, 502, 503, 504):
                    raise
                if attempt == 2:
                    raise
                # 1s、2s 的固定退避太规整，加一点随机，避免重试节奏同步。
                await asyncio.sleep(attempt + 1 + random.uniform(0, 0.9))

    async def close(self):
        self.closed = True
        if self.session is not None:
            await self.session.close()
        if self.resolver is not None:
            await self.resolver.close()
            self.resolver = None


def decode_json(raw):
    """公开接口不保证 UTF-8；老站点常用 GBK/GB18030 返回 JSON。"""
    if isinstance(raw, (bytes, bytearray)):
        data = bytes(raw)
        text = None
        # JSON 规范要求 UTF-8/16/32，先按 BOM 判定，再退化到 GB18030。
        for bom, encoding in ((b'\xff\xfe\x00\x00', 'utf-32'), (b'\x00\x00\xfe\xff', 'utf-32'),
                              (b'\xff\xfe', 'utf-16'), (b'\xfe\xff', 'utf-16')):
            if data.startswith(bom):
                try:
                    text = data.decode(encoding)
                except (UnicodeDecodeError, LookupError):
                    text = None
                break
        if text is None:
            for encoding in ('utf-8-sig', 'gb18030'):
                try:
                    text = data.decode(encoding)
                    break
                except (UnicodeDecodeError, LookupError):
                    continue
        if text is None:
            text = data.decode('utf-8', errors='replace')
    elif isinstance(raw, str):
        text = raw
    else:
        raise FetchError('公开数据接口返回了无法识别的数据')
    try:
        return json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise FetchError('公开数据接口返回了畸形JSON') from exc
