"""Conservative identity normalization; preserve article-selecting query values."""
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
import re


def canonical_url(url):
    parts = urlsplit(url)
    host = (parts.hostname or '').lower().rstrip('.')
    if ':' in host:
        host = '[' + host + ']'
    port = parts.port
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
