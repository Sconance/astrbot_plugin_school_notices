"""Conservative identity normalization; preserve article-selecting query values."""
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
import re


def canonical_url(url):
    """归一化文章地址；无法解析的输入原样返回，交给抓取层拒绝而不是抛错。"""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or '').lower().rstrip('.')
        port = parts.port
    except ValueError:
        # 非法端口（如 :99999）或畸形 IPv6 方括号不该让归一化抛错。
        return url
    if ':' in host:
        host = '[' + host + ']'
    if port and not (parts.scheme.lower() == 'http' and port == 80 or parts.scheme.lower() == 'https' and port == 443):
        host += ':' + str(port)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith('utm_') and k.lower() not in ('spm', 'fbclid', 'gclid')]
    if len({k for k, _ in query}) == len(query):
        query.sort()
    path = re.sub(r'%([0-9a-fA-F]{2})', lambda m: chr(int(m[1], 16))
                  if chr(int(m[1], 16)) in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~'
                  else '%' + m[1].upper(), parts.path or '/')
    return urlunsplit((parts.scheme.lower(), host, path, urlencode(query), ''))
