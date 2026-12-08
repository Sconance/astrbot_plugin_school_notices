"""学校栏目订阅：精确标题筛选、首次建档、逐目标确认及失败重试。"""
import asyncio
import hashlib
import json
import re
import time
import uuid
from urllib.parse import urljoin, urlsplit, parse_qs

import aiohttp
from bs4 import BeautifulSoup
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools, register


DATE_PATTERN = re.compile(r"(20\d{2})\s*[-./年]\s*(\d{1,2})\s*[-./月]\s*(\d{1,2})(?:日)?")
PAGE_TEXT = re.compile(r"^(?:首页|末页|尾页|上页|下页|上一页|下一页|返回|更多|首页|next|previous|last|first|[<>»«›‹]+|\d+)$", re.I)
LIST_PATH = re.compile(r"(?:^|/)(?:index|list|category|channel|tzgg|xwzx)(?:[_-]?\d+)?\.(?:html?|shtml)$", re.I)


def _soup(raw):
    # 高校页面常用 UTF-8 或 GB18030；先让HTML声明参与编码识别。
    if isinstance(raw, bytes):
        head = raw[:4096].decode('ascii', errors='ignore')
        declared = re.search(r'charset=[\s\"\']*([\w-]+)', head, re.I)
        encoding = 'utf-8-sig' if raw.startswith(b'\xef\xbb\xbf') else declared[1] if declared else 'utf-8'
        try:
            raw = raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            repaired = raw.decode('utf-8', errors='replace')
            if encoding.lower().replace('-', '') in ('utf8', 'utf8sig') and repaired.count('\ufffd') <= max(4, len(raw) // 1000):
                raw = repaired
            else:
                raw = raw.decode('gb18030', errors='replace')
    # 老模板的 href 常直接写 &currentnum，避免 HTML 把它当作 &curren 实体。
    raw = re.sub(r'\b(href|action)\s*=\s*(["\'])(.*?)\2',
                 lambda match: match[1] + '=' + match[2] + re.sub(r'&(?!#\d+;|#x[0-9a-fA-F]+;|[A-Za-z][A-Za-z0-9]+;)', '&amp;', match[3]) + match[2],
                 raw, flags=re.I | re.S)
    return BeautifulSoup(raw, 'html.parser')


def _date_near(anchor):
    def parse_date(text):
        match = DATE_PATTERN.search(text)
        if not match:
            # 部分模板把年月、日期拆成两个节点。
            match = re.search(r'(20\d{2})\s+(\d{1,2})\s*[-./]\s*(\d{1,2})', text)
        if not match:
            match = re.search(r'(20\d{2})[-./](\d{1,2})\s+(\d{1,2})(?!\d)', text)
        if not match:
            reverse = re.search(r'(?<!\d)(\d{1,2})(?:\s*[/.-]\s*|\s+)(20\d{2})[-./](\d{1,2})(?!\d)', text)
            if reverse:
                text = f'{reverse[2]}-{reverse[3]}-{reverse[1]}'
                match = DATE_PATTERN.search(text)
        if not match:
            reverse = re.search(r'(?<!\d)(\d{1,2})\s*[/.-]\s*(\d{1,2})\s*[,，]?\s+(20\d{2})(?!\d)', text)
            if reverse:
                match = DATE_PATTERN.search(f'{reverse[3]}-{reverse[1]}-{reverse[2]}')
        if not match:
            short = re.fullmatch(r'\s*(\d{1,2})\s+(\d{2})[./-](\d{1,2})\s*', text)
            if short:
                match = DATE_PATTERN.search(f'20{short[2]}-{short[3]}-{short[1]}')
        if match:
            from datetime import date
            try:
                return date(*map(int, match.groups())).isoformat()
            except ValueError:
                pass
        return ''

    nodes = []
    node = anchor
    for _ in range(5):
        if node is None:
            break
        if node is not anchor:
            links = {a.get('href') for a in node.find_all('a', href=True, limit=8)
                     if not LIST_PATH.search(urlsplit(a['href']).path)
                     and not str(a['href']).startswith(('#', 'javascript:'))}
            row_classes = ' '.join(node.get('class', []))
            is_row = node.name in ('li', 'tr', 'article') or bool(re.search(r'(?:^|\s)(?:news|news-item|list-item|news_con|news-con|article-list-item)(?:\s|$)', row_classes))
            if len(links) > 1 and not is_row:
                break
        nodes.append(node)
        node = node.parent
    # 先在整条文章的范围内找日期元数据，再考虑标题附近的普通日期。
    for node in nodes:
        fields = [node] + node.find_all(['time', 'span', 'div', 'em', 'p', 'small'])
        for field in fields:
            classes = ' '.join(field.get('class', []))
            text = field.get_text(' ', strip=True)
            date_label = len(text) <= 35 and bool(re.fullmatch(r'[\d\s./年月日:,，-]+', text))
            if field.name == 'time' or re.search(r'(?:date|time|news_meta|ldata)', classes, re.I) or date_label:
                value = parse_date(str(field.get('datetime', '')) + ' ' + text)
                if value:
                    return value
    for node in nodes:
        text = node.get_text(' ', strip=True)
        if len(text) <= 180:
            value = parse_date(text)
            if value:
                return value
    return ''


def _same_site(link, base):
    """学校栏目可汇总本校其他部门；普通网站仍限定在同一主机。"""
    left, right = urlsplit(link).hostname or '', urlsplit(base).hostname or ''
    if left == right:
        return True
    return (left.endswith('.edu.cn') and right.endswith('.edu.cn')
            and left.split('.')[-3:] == right.split('.')[-3:])


def _article_title(anchor):
    title = anchor.get('title') or anchor.get('alt')
    if not title:
        nested = anchor.select_one('a[title]')
        title = nested.get('title') if nested else ''
    if not title:
        headings = anchor.select('h1, h2, h3, h4, h5')
        title = next((h.get_text(' ', strip=True) for h in headings if h.get_text(strip=True)), '')
    if not title:
        for node in anchor.find_all(['span', 'p', 'div', 'b', 'strong']):
            marker = ' '.join(node.get('class', []))
            if re.search(r'(?:title|subject|(?:^|[-_])(?:tit|bt|txt)(?:$|[-_]))', marker, re.I):
                title = node.get_text(' ', strip=True)
                if title:
                    break
    if not title:
        # 卡片链接经常包含日期、浏览数和摘要，只取剩余的标题文字。
        clone = BeautifulSoup(str(anchor), 'html.parser')
        for node in list(clone.find_all(['time', 'span', 'div', 'p', 'em', 'i', 'small'])):
            if node.parent is None:
                continue
            marker = ' '.join(node.get('class', []))
            text = node.get_text(' ', strip=True)
            if (node.name == 'time' or re.search(r'(?:date|time|views|desc|summary|news_meta|news-meta)', marker, re.I)
                    or len(text) <= 35 and re.fullmatch(r'[\d\s./年月日:,，-]+', text)):
                node.decompose()
        # dl/dd 卡片常用第一个 span 放标题、后面的 p 放摘要。
        lead = clone.select_one('dd > span')
        if lead and lead.get_text(strip=True):
            title = lead.get_text(' ', strip=True)
        else:
            title = clone.get_text(' ', strip=True)
    return re.sub(r'\s+', ' ', title).strip().lstrip('·• ').strip()


def _excluded_region(anchor):
    for node in anchor.parents:
        marker = str(node.get('id', '')) + ' ' + ' '.join(node.get('class', []))
        style = re.sub(r'\s+', '', str(node.get('style', '')).lower())
        if (node.name in ('nav', 'header', 'footer', 'aside') or node.has_attr('hidden')
                or 'display:none' in style
                or set(marker.lower().split()) & {'nav', 'sub-nav', 'subnav', 'navbar', 'sidebar', 'sidebar-list', 'menu', 'navul', 'mnavul', 'zjgx'}
                or 'wp_articlecontent' in node.get('class', [])):
            return True
    return False


def _article(anchor, base, manual=False):
    href = str(anchor.get('href', '')).strip()
    if not href or href.startswith(('#', 'javascript:', 'mailto:', 'tel:')):
        return None
    link = urljoin(base, href)
    parts, source = urlsplit(link), urlsplit(base)
    if parts.scheme not in ('http', 'https') or not _same_site(link, base):
        return None
    if parts.path.lower().endswith(('.pdf', '.doc', '.docx', '.xls', '.xlsx', '.zip', '.jpg', '.png')):
        return None
    query = parse_qs(parts.query)
    vsb_link = bool(re.search(r'/info/\d+/\d+\.htm$', parts.path))
    known = vsb_link or bool(re.search(
        r'/c\d+a\d+/(?:page|pagem)\.(?:htm|psp)$|/t\d{8}_\d+\.(?:s?html?)$|/[0-9a-f]{16,64}\.(?:html?|shtml)$',
        parts.path, re.I))
    if parts.path.endswith('/nr.jsp') and query.get('wbnewsid') and query.get('wbtreeid'):
        category, article_id = query['wbtreeid'][0], query['wbnewsid'][0]
        if not category.isdigit() or not article_id.isdigit():
            return None
        link = f'{parts.scheme}://{parts.netloc}/info/{category}/{article_id}.htm'
        known = True
    elif vsb_link:
        link = f'{parts.scheme}://{parts.netloc}{parts.path}'
    else:
        # 保留影响文章定位的查询参数，去掉片段和常见跟踪参数。
        from urllib.parse import urlencode
        clean = [(k, v) for k, values in query.items() for v in values
                 if not k.lower().startswith('utm_') and k.lower() not in ('from', 'spm')]
        link = parts._replace(query=urlencode(clean), fragment='').geturl()
    title = _article_title(anchor)
    date = _date_near(anchor)
    if not title or title.lower().startswith(('http://', 'https://')) or PAGE_TEXT.fullmatch(title.strip(' >»›')):
        return None
    if link == source._replace(fragment='').geturl():
        return None
    if not known:
        if LIST_PATH.search(parts.path) or any(k.lower() in ('page', 'pageno', 'pageindex') for k in query):
            return None
        content_path = bool(re.search(r'/(?:news|article|content|detail|show)/.+|/\d{4}/.+|/[^/]*\d{3,}[^/]*\.(?:html?|shtml)$', parts.path, re.I))
        content_query = any(k.lower() in ('id', 'articleid', 'newsid', 'infoid', 'contentid') for k in query)
        if not (content_path or content_query or date or manual and parts.path.endswith(('.htm', '.html', '.shtml'))):
            return None
        if len(title) < 6:
            return None
    return {'title': title, 'url': link, 'date': date}


def _region_selector(node):
    """仅用于预览解释所选区域，不把推测选择器写进用户配置。"""
    if node.get('id'):
        return node.name + '#' + str(node['id'])
    classes = node.get('class', [])
    return node.name + ''.join('.' + c for c in classes[:2])


def parse_page(raw, url, selector=''):
    soup = _soup(raw)
    reason = public_page_reason(soup)
    if reason:
        raise ValueError(reason)
    _prepare_public_form_links(soup, url)
    if selector and selector.strip() != 'a[href]':
        rows = [_article(a, url, manual=True) for a in soup.select(selector) if a.name == 'a']
        articles = list({a['url']: a for a in rows if a}.values())
        if not articles:
            raise ValueError('手动选择器未找到文章，请核对选择器或清空后使用自动识别')
        return articles, {'mode': '手动覆盖', 'region': selector}

    # 排除导航、页脚等区域，再按重复的父级结构聚合候选文章。
    anchors = []
    regions = {}
    for anchor in soup.select('a[href]'):
        if _excluded_region(anchor):
            continue
        article = _article(anchor, url)
        if not article:
            continue
        anchors.append((anchor, article))
        node = anchor.parent
        for _ in range(5):
            if node is None or node.name in ('html', '[document]'):
                break
            key = id(node)
            regions.setdefault(key, (node, []))[1].append((anchor, article))
            node = node.parent
    best = None
    source_path = urlsplit(url).path
    column_path = source_path if source_path.endswith('/') else source_path.rsplit('/', 1)[0] + '/'
    for node, rows in regions.values():
        unique = {a['url']: a for _, a in rows}
        n = len(unique)
        # TRS 等模板将本栏文章放在同一目录，相关栏目推荐常位于其他目录。
        column_ratio = (sum(urlsplit(a['url']).path.startswith(column_path) for a in unique.values()) / n
                        if n and column_path != '/' else 0)
        if n < 2 and not (n == 1 and column_ratio == 1 and next(iter(unique.values()))['date']):
            continue
        if n == 1:
            # 允许整栏只有一篇通知，但不从多篇文章的同一列表里只挑一行。
            list_parent = next((p for p in node.parents if p.name in ('ul', 'ol', 'table', 'tbody')), None)
            parent_region = regions.get(id(list_parent)) if list_parent is not None else None
            if parent_region and len({a['url'] for _, a in parent_region[1]}) > 1:
                continue
        dated = sum(bool(a['date']) for a in unique.values()) / n
        density = n / max(n, len(node.select('a[href]')))
        # 小而重复的文章区域优于包含多个新闻栏目的整页区域。
        direct = [a.parent.name for a, _ in rows]
        repeated = max(direct.count(tag) for tag in set(direct)) / len(direct)
        score = min(n, 30) ** 0.5 * 2 + dated * 4 + density * 3 + repeated + column_ratio * 8
        # 分页属于正式列表；侧栏“最近更新”不应盖过该页的文章。
        context = node
        for _ in range(2):
            if context is None or context.name in ('body', 'html'):
                break
            marker = ' '.join(context.get('class', []))
            if set(marker.lower().split()) & {'zjgx', 'recent', 'sidebar', 'sub-nav'}:
                score -= 8
            if context.select_one('.p_pages, .pagination, .wp_paging, .paginator, .pagebar'):
                score += 4
                break
            context = context.parent
        if node.name == 'body':
            score -= 3
        if best is None or score > best[0]:
            best = (score, list(unique.values()), node)
    if best:
        return best[1], {'mode': '自动识别', 'region': _region_selector(best[2])}
    unique = {a['url']: a for _, a in anchors}
    if len(unique) == 1:
        article = next(iter(unique.values()))
        if article['date'] or '/info/' in article['url']:
            return [article], {'mode': '自动识别', 'region': '单条文章列表'}
    for script in soup.select('script[type="application/ld+json"], script[type="application/json"]'):
        try:
            articles = structured_articles(json.loads(script.get_text()), url)
        except (ValueError, TypeError):
            continue
        if articles:
            return articles, {'mode': '内嵌数据', 'region': 'JSON文章列表'}
    raise ValueError('未识别出通知列表，请确认该页有公开文章列表；可使用高级选择器或补充该网站接口适配')


def public_page_reason(soup):
    title = soup.title.get_text(' ', strip=True) if soup.title else ''
    if (re.search(r'统一身份认证|身份认证平台|用户登录|用户登陆|用户登入', title)
            or soup.select_one('form input[type="password"]')):
        return '该页面需要登录，已跳过；请使用无需登录的公开栏目'
    if title in ('提示信息', '系统提示') and re.search(r'仅允许校内|并非校内地址|没有访问权限|无权访问|请先登录', soup.get_text(' ', strip=True)[:2000]):
        return '该原文限制校内或授权访问，已跳过；保留栏目公开信息'
    for script in soup.find_all('script'):
        text = script.get_text()
        if 'dynamic_challenge' in text and 'challengeId' in text:
            return '网站要求浏览器验证，已跳过；请换用可直接访问的公开栏目'
        if '/module/permissionread/' in text and 'location' in text:
            return '该栏目跳向权限验证入口，已跳过；请使用无需验证的公开栏目'
    return ''


def _prepare_public_form_links(soup, url):
    """西交 OA 的公开列表用表单传原文 ID；详情 GET 地址已实测可公开读取。"""
    if urlsplit(url).hostname != 'oa.xjtu.edu.cn' or not soup.select_one('input[name="processInsId"]'):
        return
    scripts = '\n'.join(node.get_text() for node in soup.find_all('script'))
    if 'zxgg_readcount.jsp' not in scripts or 'gotodetail' not in scripts:
        return
    from urllib.parse import urlencode
    for anchor in soup.select('a[onclick]'):
        match = re.fullmatch(r"\s*gotodetail\(['\"]([A-Za-z0-9\[\]_-]{1,100})['\"]\)\s*;?\s*", anchor['onclick'])
        if match:
            anchor['href'] = urljoin(url, 'zxgg_infonew.jsp?' + urlencode({'processInsId': match[1]}))


def structured_articles(data, url):
    """只接受同时提供标题和原文链接的记录，不从任意字符串猜链接。"""
    result = {}
    stack = [data]
    visited = 0
    soup = BeautifulSoup('', 'html.parser')
    while stack and visited < 20000:
        node = stack.pop()
        visited += 1
        if isinstance(node, list):
            stack.extend(reversed(node))
        elif isinstance(node, dict):
            title = node.get('title') or node.get('headline') or node.get('articleTitle') or node.get('name')
            link = node.get('url') or node.get('link') or node.get('articleUrl') or node.get('aurl')
            if isinstance(title, str) and isinstance(link, str):
                if str(node.get('isLogin', '0')).lower() in ('1', 'true'):
                    continue
                anchor = soup.new_tag('a', href=link)
                anchor.string = BeautifulSoup(title, 'html.parser').get_text(' ', strip=True)
                article = _article(anchor, url, manual=True)
                if article:
                    raw_date = str(node.get('datePublished') or node.get('publishTime') or node.get('publishDate') or node.get('date') or '')
                    if not raw_date and all(node.get('inputtime_' + part) for part in ('year', 'month', 'day')):
                        raw_date = '-'.join(str(node['inputtime_' + part]) for part in ('year', 'month', 'day'))
                    if not raw_date and all(node.get('publish' + part) is not None for part in ('Year', 'Month', 'Day')):
                        raw_date = '-'.join(str(node['publish' + part]) for part in ('Year', 'Month', 'Day'))
                    match = DATE_PATTERN.search(raw_date)
                    if match:
                        from datetime import date
                        try:
                            article['date'] = date(*map(int, match.groups())).isoformat()
                        except ValueError:
                            pass
                    result.setdefault(article['url'], article)
            # Records with a title+URL are leaves; avoid traversing large article bodies.
            if not (isinstance(title, str) and isinstance(link, str)):
                stack.extend(reversed([v for v in node.values() if isinstance(v, (dict, list))]))
    return list(result.values())


def ajax_list_spec(raw):
    """读取维网列表模板中的常量参数，不运行网页JavaScript。"""
    soup = _soup(raw)
    for script in soup.find_all('script'):
        text = script.get_text()
        endpoint = re.search(r'url\s*:\s*["\'](api-ajax_list-)["\']\s*\+\s*\w+\s*\+\s*["\'](\.html)["\']', text)
        array = re.search(r'["\']ajax_type["\']\s*:\s*(\[.*?\])\s*,\s*["\']is_ds["\']', text, re.S)
        if not endpoint or not array:
            continue
        try:
            values = json.loads(array[1])
        except ValueError:
            continue
        if not isinstance(values, list) or len(values) > 20:
            continue
        form = []
        for i, value in enumerate(values):
            if isinstance(value, list) and all(isinstance(v, (str, int, float)) for v in value):
                form.extend((f'ajax_type[{i}][]', str(v)) for v in value)
            elif isinstance(value, (str, int, float)):
                form.append(('ajax_type[]', str(value)))
            else:
                break
        else:
            form.append(('is_ds', '1'))
            size = int(values[6]) if len(values) > 6 and str(values[6]).isdigit() else 10
            return {'prefix': endpoint[1], 'suffix': endpoint[2], 'form': form, 'size': max(1, size)}
    return None


def json_list_url(raw, url):
    """识别明确把同站静态 JSON 交给分页组件的模板，不运行网页脚本。"""
    for script in _soup(raw).find_all('script'):
        text = script.get_text()
        if 'setDataAndPagination(' not in text or 'JSON.parse(data)' not in text:
            continue
        match = re.search(r'\$\.getScript\(\s*["\']([^"\']+\.js)(?:\?[^"\']*)?["\']', text)
        if match:
            link = urljoin(url, match[1])
            if urlsplit(link).scheme in ('http', 'https') and urlsplit(link).netloc == urlsplit(url).netloc:
                return link
    return None


def parse_articles(raw, url, selector=''):
    return parse_page(raw, url, selector)[0]


def next_page(raw, url):
    soup = _soup(raw)
    for a in soup.select('a[href]'):
        text = re.sub(r'\s+', '', a.get_text(' ', strip=True))
        hints = [str(a.get('title', '')).strip().lower(), str(a.get('aria-label', '')).strip().lower()]
        next_class = any(c.lower() in ('next', 'nextpage', 'next-page', 'p_next', 'pn_next', 'next_page') for c in a.get('class', []))
        if ('next' in a.get('rel', []) or re.fullmatch(r'(?:下(?:一)?页|next(?:page)?)(?:[>»›]+)?', text, re.I)
                or any(h in ('下一页', '下页', 'next', 'next page') for h in hints) or next_class):
            link = _page_link(a['href'], url)
            if any(c in a.get('class', []) for c in ('disabled', 'disable')) or a.get('aria-disabled') == 'true':
                continue
            if link:
                return link
    # 只有页码、没有“下一页”文字时，在明确的分页区域查找相邻页。
    for box in soup.find_all(['div', 'ul', 'nav', 'p']):
        marker = str(box.get('id', '')) + ' ' + ' '.join(box.get('class', []))
        if not re.search(r'pag(?:e|ing|ination)', marker, re.I):
            continue
        current = box.select_one('[aria-current="page"], .current, .active, .p_no_d')
        number = current.get_text(strip=True) if current else ''
        if number.isdigit():
            for anchor in box.select('a[href]'):
                if anchor.get_text(strip=True) == str(int(number) + 1):
                    link = _page_link(anchor['href'], url)
                    if link:
                        return link
    if urlsplit(url).hostname == 'oa.xjtu.edu.cn' and soup.select_one('input[name="processInsId"]'):
        from urllib.parse import urlencode
        for anchor in soup.select('a[onclick]'):
            if anchor.get_text(strip=True) not in ('下一页', '下页'):
                continue
            match = re.fullmatch(r'\s*fenye\((\d{1,5})\)\s*;?\s*', anchor['onclick'])
            if match and 1 < int(match[1]) <= 10000:
                return _page_link('zxgg_index.jsp?' + urlencode({'strPageNo': match[1]}), url)
    # 一些高校模板只在脚本里声明分页，按已知模板参数读取下一页。
    for script in soup.find_all('script'):
        match = re.search(r"createPageHTML\(\s*(\d+)\s*,\s*(\d+)\s*,\s*['\"]([\w-]+)['\"]\s*,\s*['\"](html?|shtml)['\"]", script.get_text())
        if match:
            total, current = int(match[1]), int(match[2])
            if 0 <= current < total - 1 and total <= 10000:
                return urljoin(url, f'{match[3]}_{current + 1}.{match[4]}')
    return None


def _page_link(href, base):
    """页内轮播和锚点不会产生下一页 HTTP 内容。"""
    if str(href).strip().startswith(('#', 'javascript:')):
        return None
    link = urlsplit(urljoin(base, href))._replace(fragment='')
    source = urlsplit(base)._replace(fragment='')
    if link.scheme in ('http', 'https') and link.netloc == source.netloc and link != source:
        return link.geturl()
    return None


def article_metadata(raw, article):
    """只用原文明确的标题、发布日期；摘要中的活动时间不参与补全。"""
    soup = _soup(raw)
    reason = public_page_reason(soup)
    if reason:
        raise ValueError(reason)
    candidates = []
    dates = []
    for node in soup.select('meta[name], meta[property]'):
        key = str(node.get('name') or node.get('property') or '').lower()
        value = str(node.get('content') or '')
        if key in ('articletitle', 'og:title', 'twitter:title', 'dc.title'):
            candidates.append(value)
        if key in ('pubdate', 'publishdate', 'datepublished', 'article:published_time', 'dc.date', 'dcterms.date'):
            dates.append(value)
    for node in soup.select('h1, h2, h3, .article-title, .arti_title, .Article_Title, .articleTitle, .v_news_content_title'):
        candidates.append(node.get_text(' ', strip=True))
    for node in soup.select('.pubdate, .publish-time, .arti_metas .arti_update, .article-meta .date'):
        dates.append(node.get_text(' ', strip=True))
    normalize = lambda text: re.sub(r'\s+', '', text)
    prefix = re.sub(r'(?:\.{3}|…)+\s*$', '', article['title'])
    result = {}
    if prefix != article['title']:
        for value in candidates:
            title = re.sub(r'\s+', ' ', value).strip()
            if normalize(title).startswith(normalize(prefix)) and len(title) > len(prefix):
                result['title'] = title
                break
    if not article.get('date'):
        from datetime import date
        for value in dates:
            match = DATE_PATTERN.search(value)
            if match:
                try:
                    result['date'] = date(*map(int, match.groups())).isoformat()
                    break
                except ValueError:
                    continue
    return result


def rule_selector(rule):
    advanced = rule.get('advanced', {})
    return str(advanced.get('selector', rule.get('selector', '')) or '').strip()


def matches(title: str, rule: dict) -> bool:
    words = [str(w).strip() for w in rule.get("keywords", []) if str(w).strip()]
    excluded = [str(w).strip() for w in rule.get("exclude", []) if str(w).strip()]
    return (not words or any(w in title for w in words)) and not any(w in title for w in excluded)


def render_notice(rule: dict, article: dict) -> str:
    """仅替换约定占位符，其他括号或文字原样保留。"""
    text = rule.get("message_template") or "【{source}】{title}\n{url}"
    values = dict(source=rule.get("source") or rule["name"], title=article["title"],
                  url=article["url"], date=article.get("date", ""), subscription=rule["name"])
    return re.sub(r"\{(source|title|url|date|subscription)\}", lambda m: values[m[1]], text)


def official_origins(rule: dict) -> set[str]:
    """每个官方群OpenID只属于指定机器人平台，不与QQ群号混用。"""
    entries = rule.get('official_group_openids', [])
    if not isinstance(entries, list):
        raise ValueError('官方群OpenID请逐条添加')
    openids = {str(value).strip() for value in entries if str(value).strip()}
    if not openids:
        return set()
    platform_id = str(rule.get('official_platform_id', '')).strip()
    if not platform_id or ':' in platform_id or any(c.isspace() for c in platform_id):
        raise ValueError('填写官方群OpenID时，请选择对应的官方机器人平台ID')
    if any(not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value) for value in openids):
        raise ValueError('官方群OpenID格式不正确，请填写群OpenID本身')
    return {f'{platform_id}:GroupMessage:{value}' for value in openids}


INTERVAL_PRESETS = {'每1分钟': 60, '每3分钟': 180, '每5分钟': 300, '每10分钟': 600, '每30分钟': 1800, '每1小时': 3600}


def configured_interval(config):
    preset = config.get('interval_preset')
    if preset in INTERVAL_PRESETS:
        return INTERVAL_PRESETS[preset]
    try:
        return max(60, int(config.get('interval_seconds', 180)))
    except (TypeError, ValueError):
        return 180


def migrate_settings_layout(config):
    """只迁移设置页的显示方式，保留计时、筛选与消息内容。"""
    if int(config.get('_settings_version', 0)) >= 1:
        return
    try:
        seconds = max(60, int(config.get('interval_seconds', 180)))
    except (TypeError, ValueError):
        seconds = 180
    config['interval_preset'] = next((name for name, value in INTERVAL_PRESETS.items() if value == seconds), '自定义')
    config['show_advanced'] = config.get('max_pages', 10) != 10 or config.get('pending_expiry_hours', 168) != 168
    for rule in config.get('subscriptions', []):
        advanced = rule.get('advanced', {})
        custom = (bool(rule.get('exclude'))
                  or rule.get('source', '') not in ('', rule.get('name', ''))
                  or rule.get('message_template', '') not in ('', '【{source}】{title}\n{url}')
                  or bool(advanced.get('selector'))
                  or not advanced.get('complete_metadata', True))
        rule['show_more'] = custom
    config['_settings_version'] = 1


@register("astrbot_plugin_school_notices", "Sconance", "网站栏目订阅、标题筛选与自定义多群推送", "1.4.4")
class SchoolNotices(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        migrate_settings_layout(self.config)
        self.path = StarTools.get_data_dir("astrbot_plugin_school_notices") / "state.json"
        # 损坏的状态不静默重置，以免重复推送或丢失待发送通知。
        self.state = json.loads(self.path.read_text("utf-8")) if self.path.exists() else {"sources": {}, "pending": {}}
        self.lock = asyncio.Lock()
        self.task = None
        self.status = {}
        self.group_choices = self.state.get("groups", {})
        self.active_groups = self.state.get('active_groups', dict(self.group_choices))
        self.state.setdefault('sent', {})
        used = set()
        for rule in self.config.get('subscriptions', []):
            if not rule.get('id') or rule['id'] in used:
                rule['id'] = uuid.uuid4().hex
            used.add(rule['id'])
            if 'selector' in rule:
                old_selector = str(rule.pop('selector') or '')
                # 常用内置选择器切换为自动识别，其余自定义选择器保留为高级覆盖。
                selector = '' if old_selector in ('a.news-title', 'ul.listul a[href]', 'a[href]') else old_selector
                advanced = rule.setdefault('advanced', {})
                if not advanced.get('selector'):
                    advanced['selector'] = selector
                old_key = hashlib.sha256((rule['url'] + '|' + old_selector).encode()).hexdigest()
                new_key = self.source_key(rule)
                if old_key != new_key and old_key in self.state['sources']:
                    history = set(self.state['sources'].get(new_key, [])) | set(self.state['sources'][old_key])
                    self.state['sources'][new_key] = sorted(history)
            # 兼容上一版分开的官方平台配置，统一存入接收群聊。
            if rule.get('official_group_openids'):
                try:
                    rule['targets'] = sorted(set(rule.get('targets', [])) | official_origins(rule))
                    rule.pop('official_group_openids', None)
                    rule.pop('official_platform_id', None)
                except ValueError:
                    pass
        self.config.save_config()
        for item in self.state['pending'].values():
            item.setdefault('created_at', time.time())
            item.setdefault('rule_ids', [r['id'] for r in self.config.get('subscriptions', []) if r['name'] == item.get('source')])
        self.save()

    async def initialize(self):
        await self.refresh_groups()
        self.task = asyncio.create_task(self.watch())
        logger.info("[学校通知] 已启动；首次检查只建档，未配置接收会话时不推送。")

    def save(self):
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), "utf-8")
        temporary.replace(self.path)

    def rules(self):
        # 接收群逐个校验；一个无效群不应停用整个栏目。
        return [r for r in self.config.get('subscriptions', []) if r.get('enabled', True)]

    def resolve_target(self, value):
        """所有添加入口共用：群号/OpenID、旧标签和旧会话统一解析。"""
        value = str(value).strip()
        origin = self.group_choices.get(value, value)
        if len(origin.split(':', 2)) == 3:
            return origin
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', origin):
            raise ValueError(f'接收群格式不正确：{value}')
        known = {v for v in self.group_choices.values()
                 if v.split(':', 2)[-1] == origin}
        if len(known) == 1:
            return next(iter(known))
        if len(known) > 1:
            raise ValueError(f'有多个机器人连接群 {origin}，请在目标群发送 学校通知 订阅')
        manager = getattr(self.context, 'platform_manager', None)
        platforms = getattr(manager, 'platform_insts', [])
        kind = 'aiocqhttp' if origin.isdigit() else 'qq_official'
        candidates = [p for p in platforms if p.meta().name == kind]
        if len(candidates) != 1:
            raise ValueError(f'无法确定群 {origin} 对应的机器人，请在目标群发送 学校通知 订阅')
        return f'{candidates[0].meta().id}:GroupMessage:{origin}'

    def normalized_targets(self, values):
        labels = {origin: label for label, origin in self.active_groups.items()}
        result = set()
        for value in values:
            if not str(value).strip():
                continue
            try:
                origin = self.resolve_target(value)
                result.add(labels.get(origin, origin))
            except ValueError:
                result.add(str(value).strip())  # 保留输入，供用户修正。
        return sorted(result)

    def target_details(self, rule):
        targets, errors = set(), []
        for value in rule.get('targets', []):
            if not value:
                continue
            try:
                targets.add(self.resolve_target(value))
            except ValueError as exc:
                errors.append(str(exc))
        try:
            targets.update(official_origins(rule))
        except ValueError as exc:
            errors.append(str(exc))
        return targets, errors

    def targets(self, rule):
        return self.target_details(rule)[0]

    def target_is(self, value, origin):
        try:
            return self.resolve_target(value) == origin
        except ValueError:
            return False

    async def refresh_groups(self):
        """从已连接的 OneBot 读取群名和群号，给原生设置页提供多选项。"""
        choices = dict(self.group_choices)
        connected = {p.meta().id for p in self.context.platform_manager.platform_insts if p.meta().name in ('aiocqhttp', 'qq_official')}
        active = {label: origin for label, origin in self.active_groups.items() if origin.split(':', 1)[0] in connected}
        for platform in self.context.platform_manager.platform_insts:
            if platform.meta().name != "aiocqhttp":
                continue
            try:
                groups = await asyncio.wait_for(platform.get_client().api.call_action("get_group_list"), 12)
                if isinstance(groups, dict):
                    groups = groups.get("data", [])
                # 请求成功才替换该平台列表；失败时保留上次成功结果。
                if not isinstance(groups, list):
                    raise ValueError('群列表响应格式不正确')
                fresh = {}
                for group in groups:
                    gid = str(group["group_id"])
                    origin = f"{platform.meta().id}:GroupMessage:{gid}"
                    label = f"{group.get('group_name', gid)}（{gid}） · {platform.meta().id}"
                    # 保留已保存的旧标签映射，群改名后也能继续推送。
                    choices[label] = origin
                    fresh[label] = origin
                active = {label: origin for label, origin in active.items() if origin.split(':', 1)[0] != platform.meta().id}
                active.update(fresh)
            except Exception as exc:
                logger.warning(f"[学校通知] 获取群列表失败，保留缓存：{exc}")
        self.group_choices = choices
        self.active_groups = active
        # 把旧群名标签换成当前标签，退群目标保留原始ID便于识别和取消。
        by_origin = {origin: label for label, origin in active.items()}
        changed = False
        for rule in self.config.get('subscriptions', []):
            try:
                targets = self.normalized_targets(rule.get('targets', []))
            except ValueError:
                # 无法唯一确定时保留输入，在状态中说明，不猜测发送对象。
                continue
            if targets != rule.get('targets', []):
                rule['targets'] = targets
                changed = True
        if changed:
            self.config.save_config()
        self.state["groups"] = choices
        self.state['active_groups'] = active
        self.save()
        schema = getattr(self.config, "schema", None)
        if schema:
            schema["subscriptions"]["templates"]["column"]["items"]["targets"]["options"] = sorted(active)

    @staticmethod
    def source_key(rule):
        # 改关键词不重新补发旧文章；不同栏目各自建档。
        return hashlib.sha256((rule["url"] + "|" + rule_selector(rule)).encode()).hexdigest()

    async def fetch_page(self, url):
        """仅重试暂时性网络错误；解析与普通HTTP错误直接交给上层报告。"""
        for attempt in range(1, 4):
            try:
                raw = await self._fetch_page_once(url)
                if attempt > 1:
                    logger.info(f"[学校通知] 网站请求已恢复：{url}，第{attempt}次尝试成功")
                return raw
            except (asyncio.TimeoutError, aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, aiohttp.ClientResponseError) as exc:
                if isinstance(exc, aiohttp.ClientResponseError) and exc.status not in (408, 429, 500, 502, 503, 504):
                    raise
                reason = '请求超过25秒未完成' if isinstance(exc, asyncio.TimeoutError) else f'{type(exc).__name__}: {exc}'
                if attempt == 3:
                    raise RuntimeError(f'网站暂时无法访问：{url}；{reason}；已尝试3次，下轮自动重试，原有记录保留') from exc
                logger.debug(f"[学校通知] 网站请求暂时失败：{url}；{reason}；准备第{attempt + 1}次尝试")
                await asyncio.sleep(attempt)

    async def _fetch_page_once(self, url):
        if urlsplit(url).scheme not in ("http", "https"):
            raise ValueError("栏目地址必须是 HTTP 或 HTTPS")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25), trust_env=False) as session:
            async with session.get(url, headers={"User-Agent": "Mozilla/5.0 AstrBot-SchoolNotices/1.0"}) as response:
                if response.status in (401, 403, 412):
                    raise ValueError(f'网站限制直接访问（HTTP {response.status}），已跳过；请使用可直接读取的公开栏目')
                response.raise_for_status()
                if re.search(r'/(?:authserver|cas/login|system/resource/code/auth|module/permissionread)(?:/|\.|$)', urlsplit(str(response.url)).path, re.I):
                    raise ValueError('页面转入认证或权限检查入口，已跳过；请使用公开栏目')
                if response.content_length and response.content_length > 4_000_000:
                    raise ValueError("栏目页面过大")
                chunks = []
                size = 0
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > 4_000_000:
                        raise ValueError("栏目页面过大")
                    chunks.append(chunk)
                raw = b"".join(chunks)
                reason = public_page_reason(_soup(raw))
                if reason:
                    raise ValueError(reason)
                if not hasattr(self, 'response_urls'):
                    self.response_urls = {}
                if len(self.response_urls) > 1000:
                    self.response_urls.clear()
                self.response_urls[url] = str(response.url)
        return raw

    async def send_notice(self, target: str, message: str):
        """官方群主动消息直接检查API回执，避免适配器静默跳过后误报成功。"""
        platform_id, kind, session_id = target.split(':', 2)
        platforms = getattr(getattr(self.context, 'platform_manager', None), 'platform_insts', [])
        platform = next((p for p in platforms if p.meta().id == platform_id), None)
        if platform is not None and platform.meta().name == 'qq_official' and kind == 'GroupMessage':
            result = await asyncio.wait_for(platform.get_client().api.post_group_message(
                group_openid=session_id, msg_type=0, content=message,
            ), timeout=30)
            # SDK正常响应含消息ID；无ID、错误码、空响应均保留任务等待重试。
            message_id = result.get('id') if isinstance(result, dict) else getattr(result, 'id', None)
            if not message_id or (isinstance(result, dict) and result.get('code') not in (None, 0)):
                code = result.get('code', '无消息ID') if isinstance(result, dict) else '无消息ID'
                raise RuntimeError(f'QQ官方平台未确认发送成功：{code}')
            return
        result = await self.context.send_message(target, MessageChain().message(message))
        if result is False:
            raise RuntimeError('平台未找到或返回发送失败')

    async def dynamic_payload(self, endpoint, form, referer):
        for attempt in range(1, 4):
            try:
                return await self._dynamic_payload_once(endpoint, form, referer)
            except (asyncio.TimeoutError, aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, aiohttp.ClientResponseError) as exc:
                if isinstance(exc, aiohttp.ClientResponseError) and exc.status not in (408, 429, 500, 502, 503, 504):
                    raise
                if attempt == 3:
                    raise RuntimeError(f'动态列表请求失败：{endpoint}；已尝试3次，下轮继续检查') from exc
                await asyncio.sleep(attempt)

    async def _dynamic_payload_once(self, endpoint, form, referer):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25), trust_env=False) as session:
            async with session.post(endpoint, data=form, headers={'Referer': referer, 'User-Agent': 'Mozilla/5.0'}, allow_redirects=False) as response:
                response.raise_for_status()
                if response.status != 200:
                    raise ValueError('动态列表接口发生跳转，请检查栏目网址')
                chunks, size = [], 0
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > 4_000_000:
                        raise ValueError('动态列表响应过大')
                    chunks.append(chunk)
                data = json.loads(b''.join(chunks))
        return data

    async def fetch_dynamic(self, raw, url, rule, seen, limit):
        data_url = json_list_url(raw, url)
        if data_url:
            data = json.loads(await self.fetch_page(data_url))
            if not isinstance(data, list):
                raise ValueError('公开列表数据格式已变化')
            articles = structured_articles(data, url)
            if not articles:
                raise ValueError('公开列表数据中没有可识别文章')
            self.parsing_status[rule.get('id', rule['name'])] = {'mode': '公开数据列表', 'region': 'JSON分页列表'}
            return articles
        spec = ajax_list_spec(raw)
        if not spec:
            raise ValueError('未识别出文章列表；此页面可能为空、需要登录或尚未适配其动态接口')
        articles = {}
        for page_number in range(1, limit + 1 if seen else 2):
            endpoint = urljoin(url, f"{spec['prefix']}{page_number}{spec['suffix']}")
            data = await self.dynamic_payload(endpoint, spec['form'], url)
            if not isinstance(data, dict) or not isinstance(data.get('data'), list):
                raise ValueError('动态列表接口格式已变化')
            current = structured_articles(data['data'], url)
            if not current:
                if not articles:
                    raise ValueError('动态栏目暂无可识别文章，保留原记录')
                break
            articles.update({a['url']: a for a in current})
            if not seen or current[-1]['url'] in seen or page_number * spec['size'] >= int(data.get('total', len(current))):
                break
        self.parsing_status[rule.get('id', rule['name'])] = {'mode': '动态接口', 'region': '维网列表'}
        return list(articles.values())

    async def fetch(self, rule, seen=None):
        url = rule['url'].strip()
        articles = {}
        visited = set()
        if not hasattr(self, 'parsing_status'):
            self.parsing_status = {}
        limit = max(1, min(50, int(self.config.get('max_pages', 10))))
        # 首次建档只读首页；之后沿下一页补查，直到列表末尾遇到已知文章。
        for _ in range(limit if seen else 1):
            if url in visited:
                break
            visited.add(url)
            raw = await self.fetch_page(url)
            url = getattr(self, 'response_urls', {}).get(url, url)
            if rule_selector(rule) in ('', 'a[href]') and json_list_url(raw, url):
                return await self.complete_metadata(await self.fetch_dynamic(raw, url, rule, seen, limit), rule)
            try:
                page, detected = parse_page(raw, url, rule_selector(rule))
            except ValueError:
                if rule_selector(rule) not in ('', 'a[href]'):
                    raise
                return await self.complete_metadata(await self.fetch_dynamic(raw, url, rule, seen, limit), rule)
            if not hasattr(self, 'parsing_status'):
                self.parsing_status = {}
            self.parsing_status[rule.get('id', rule['name'])] = detected
            current_links = {a['url'] for a in page}
            if articles and current_links <= articles.keys():
                # 部分页码被网站重定向回首页；重复页不再继续请求。
                self.parsing_status[rule.get('id', rule['name'])]['pagination'] = '已停止：下一页没有新增文章'
                break
            articles.update({a['url']: a for a in page})
            if not seen or page[-1]['url'] in seen:
                break
            following = next_page(raw, url)
            if not following:
                break
            url = following
        else:
            logger.warning(f"[学校通知] {rule['name']} 达到补查页数上限{limit}，建议提高上限或缩短检查间隔")
        return await self.complete_metadata(list(articles.values()), rule)

    async def complete_metadata(self, articles, rule):
        if not rule.get('advanced', {}).get('complete_metadata', True):
            return articles
        if not hasattr(self, 'metadata_cache'):
            self.metadata_cache = {}
        if len(self.metadata_cache) > 1000:
            self.metadata_cache.clear()
        gate = asyncio.Semaphore(3)
        completed, unchanged = 0, 0

        async def read(article):
            nonlocal completed, unchanged
            needs_title = bool(re.search(r'(?:\.{3}|…)\s*$', article['title']))
            needs_date = not article.get('date') and '{date}' in str(rule.get('message_template') or '')
            if not needs_title and not needs_date:
                return article
            cached = self.metadata_cache.get(article['url'])
            if not cached or time.time() - cached[0] > 3600:
                async with gate:
                    try:
                        raw = await asyncio.wait_for(self.fetch_page(article['url']), timeout=8)
                        fields = article_metadata(raw, article)
                    except (asyncio.TimeoutError, aiohttp.ClientError, ValueError, RuntimeError):
                        fields = {}
                self.metadata_cache[article['url']] = (time.time(), fields)
            else:
                fields = cached[1]
            if fields:
                completed += 1
                return {**article, **fields}
            unchanged += 1
            return article

        result = await asyncio.gather(*(read(article) for article in articles))
        if completed or unchanged:
            self.parsing_status.setdefault(rule.get('id', rule['name']), {})['metadata'] = f'原文补全{completed}条，保留列表信息{unchanged}条'
        return result

    def clean_pending(self):
        """设置变化后立即重新校验待发任务，不恢复已取消的旧消息。"""
        rules = {r['id']: r for r in self.rules()}
        ttl = max(1, int(self.config.get('pending_expiry_hours', 168))) * 3600
        for key, item in list(self.state['pending'].items()):
            owners = [rid for rid in item.get('rule_ids', []) if rid in rules
                      and (item['target'] in self.targets(rules[rid]) or self.target_details(rules[rid])[1])
                      and matches(item['article']['title'], rules[rid])]
            if not owners or time.time() - item['created_at'] > ttl:
                del self.state['pending'][key]
            else:
                item['rule_ids'] = owners

    async def check(self):
        async with self.lock:
            rules = self.rules()
            self.clean_pending()
            self.save()
            # 同源多个规则共用一次请求，避免先后更新历史导致后面的规则漏发。
            sources = {}
            for rule in rules:
                sources.setdefault(self.source_key(rule), []).append(rule)
            for key, group in sources.items():
                rule = group[0]
                try:
                    previous = self.state["sources"].get(key)
                    seen = set(previous or [])
                    articles = await self.fetch(rule, seen)
                    added = [a for a in articles if a["url"] not in seen]
                    if previous is not None:
                        for current in group:
                            targets = self.targets(current)
                            for article in reversed(added):
                                if not matches(article["title"], current):
                                    continue
                                for target in targets:
                                    delivery = hashlib.sha256((article["url"] + "|" + target).encode()).hexdigest()
                                    if delivery in self.state['sent']:
                                        continue
                                    item = self.state["pending"].setdefault(delivery, {"target": target, "article": article, "rule_ids": [], "created_at": time.time(), "attempts": 0})
                                    if current['id'] not in item['rule_ids']:
                                        item['rule_ids'].append(current['id'])
                    self.state["sources"][key] = sorted(seen | {a["url"] for a in articles})
                    self.status[key] = f"成功：{len(articles)}条，{'首次建档' if previous is None else str(len(added))+'条新文章'}"
                    self.save()
                    logger.info(f"[学校通知] {rule['name']} {self.status[key]}")
                except Exception as exc:
                    self.status[key] = f"失败：{type(exc).__name__}: {exc}"
                    logger.warning(f"[学校通知] {rule.get('name')} {self.status[key]}")
            allowed = {t for r in rules for t in self.targets(r)}
            for delivery, item in list(self.state["pending"].items()):
                if item["target"] not in allowed or item.get("next_retry", 0) > time.time():
                    continue
                article = item["article"]
                rule = next((r for r in rules if r['id'] in item['rule_ids'] and item["target"] in self.targets(r)), None)
                if rule is None:
                    continue
                message = render_notice(rule, article)
                try:
                    await self.send_notice(item['target'], message)
                    del self.state["pending"][delivery]
                    self.state['sent'][delivery] = time.time()
                    logger.info(f"[学校通知] 推送成功：{article['title']}")
                except Exception as exc:
                    item['last_error'] = f'{type(exc).__name__}: {exc}'
                    item["attempts"] += 1
                    item["next_retry"] = time.time() + min(3600, 60 * 2 ** min(item["attempts"], 6))
                    logger.warning(f"[学校通知] 推送失败，保留重试：{exc}")
                self.save()

    async def watch(self):
        while True:
            try:
                # 总开关关闭时仍清理已取消的待发任务和刷新群选项。
                async with self.lock:
                    await self.refresh_groups()
                    self.clean_pending()
                    self.save()
                if self.config.get("enabled", True):
                    await self.check()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[学校通知] 检查任务异常，下轮继续")
            interval = configured_interval(self.config)
            await asyncio.sleep(interval)

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def direct_command(self, event: AstrMessageEvent):
        """管理订阅、预览通知和查看运行状态。"""
        # 官方平台不提供完整群列表，从收到的群消息中收集可选接收群。
        origin = event.unified_msg_origin
        parts = origin.split(':', 2)
        gid = str(event.get_group_id() or '')
        if gid and len(parts) == 3:
            origin = f'{parts[0]}:GroupMessage:{gid}'
            parts = origin.split(':', 2)
        if len(parts) == 3 and parts[1] == 'GroupMessage':
            platforms = self.context.platform_manager.platform_insts
            official = any(p.meta().id == parts[0] and p.meta().name == 'qq_official' for p in platforms)
            if official and origin not in self.active_groups.values():
                async with self.lock:
                    label = f'官方群（{parts[2]}） · {parts[0]}'
                    self.group_choices[label] = origin
                    self.active_groups[label] = origin
                    await self.refresh_groups()
        text = event.get_message_str().strip()
        if not re.match(r"^/?学校通知(?:\s|$)", text):
            return
        if not event.is_admin():
            return
        event.stop_event()
        parts = re.sub(r"^/?学校通知", "", text, count=1).strip().split(maxsplit=1)
        action = parts[0] if parts else "状态"
        name = parts[1].strip() if len(parts) > 1 else ""
        async for result in self.command(event, action, name):
            yield result

    async def command(self, event: AstrMessageEvent, action: str = "状态", name: str = ""):
        """学校通知 状态/检查/预览/订阅/退订 [订阅名称]。"""
        if action in ("订阅", "退订"):
            candidates = [r for r in self.config.get('subscriptions', []) if action == '退订' or r.get('enabled', True)]
            selected = [r for r in candidates if not name or name == r["name"]]
            if not selected:
                yield event.plain_result("未找到订阅名称，请先发送 学校通知 状态。")
                return
            async with self.lock:
                for rule in selected:
                    targets = rule.setdefault("targets", [])
                    origin = event.unified_msg_origin
                    get_group = getattr(event, 'get_group_id', None)
                    gid = str(get_group() or '') if get_group else ''
                    if gid:
                        origin = f"{origin.split(':', 1)[0]}:GroupMessage:{gid}"
                    if gid:
                        # 群内绑定提供确切平台，可补全此前无法唯一识别的裸标识。
                        targets = [origin if str(value).strip() == gid else value for value in targets]
                        rule['targets'] = targets
                    if action == "订阅" and origin not in self.targets(rule):
                        label = next((k for k, v in self.active_groups.items() if v == origin), origin)
                        targets.append(label)
                    elif action == "退订":
                        rule['targets'] = [t for t in targets if not self.target_is(t, origin)]
                        pid = str(rule.get('official_platform_id', '')).strip()
                        rule['official_group_openids'] = [value for value in rule.get('official_group_openids', [])
                            if f'{pid}:GroupMessage:{str(value).strip()}' != origin]
                    rule['targets'] = self.normalized_targets(rule['targets'])
                self.config.save_config()
                self.clean_pending()
                self.save()
            yield event.plain_result(f"已为当前会话{action}：" + "、".join(r["name"] for r in selected))
        elif action == "检查":
            if not self.config.get("enabled", True):
                yield event.plain_result("总开关已关闭，请先在配置页启用。")
                return
            await self.check()
            yield event.plain_result(self.describe())
        elif action == '测试':
            selected = [r for r in self.rules() if not name or r['name'] == name]
            targets = {target for rule in selected for target in self.targets(rule)}
            if not targets:
                yield event.plain_result('没有配置接收目标，请先选择接收群聊，或在目标群发送 学校通知 订阅。')
                return
            for target in sorted(targets):
                try:
                    await self.send_notice(target, '【网站通知订阅】推送测试成功。')
                    yield event.plain_result(f'测试成功：{target}')
                except Exception as exc:
                    yield event.plain_result(f'测试失败：{target}\n{type(exc).__name__}: {exc}')
        elif action == "预览":
            for rule in self.rules():
                if name and name != rule["name"]:
                    continue
                try:
                    articles = await self.fetch(rule)
                    hits = [a for a in articles if matches(a["title"], rule)]
                    detected = self.parsing_status.get(rule.get('id', rule['name']), {})
                    summary = f"识别：{detected.get('mode', '')} · {detected.get('region', '')}"
                    notes = [detected.get('metadata'), detected.get('pagination')]
                    if any(notes):
                        summary += '\n' + '；'.join(note for note in notes if note)
                    lines = [f"{a['date'] + ' ' if a['date'] else ''}{a['title']}\n{a['url']}" for a in hits[:5]]
                    yield event.plain_result(f"【{rule['name']}】{summary}\n读取{len(articles)}条，命中{len(hits)}条（最多展示5条）\n" + ("\n\n".join(lines) or "当前页没有匹配标题。"))
                except Exception as exc:
                    yield event.plain_result(f"{rule['name']} 读取失败：{exc}")
        else:
            yield event.plain_result(self.describe())

    def describe(self):
        lines = [f"学校通知：{'开启' if self.config.get('enabled', True) else '关闭'}，间隔{configured_interval(self.config)}秒"]
        for rule in self.rules():
            try:
                total = len(self.targets(rule))
                lines.append(f"{rule['name']}：{total}个接收会话；{self.status.get(self.source_key(rule), '等待检查')}")
            except ValueError as exc:
                lines.append(f"{rule['name']}：配置错误：{exc}")
        lines.append(f"待发送/重试：{len(self.state['pending'])}条\n管理员在目标群发送 学校通知 订阅 即可接收已启用订阅；学校通知 预览 可测试筛选。")
        errors = [item['last_error'] for item in self.state['pending'].values() if item.get('last_error')]
        if errors:
            lines.append('最近发送异常：' + errors[-1][:250])
        for rule in self.rules():
            for error in self.target_details(rule)[1]:
                lines.append(f"{rule['name']}：接收目标待修正：{error}")
        return "\n".join(lines)

    async def terminate(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
