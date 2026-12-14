"""HTML/JSON list recognition without network or AstrBot side effects."""
import json
import re
from urllib.parse import urljoin, urlsplit, parse_qs
from bs4 import BeautifulSoup
from ..publication import normalize_publication_date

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
    if len(raw) > 4_000_000 or raw.count('<') > 60_000:
        raise ValueError('网页结构过大，超过解析限制')
    # 老模板的 href 常直接写 &currentnum，避免 HTML 把它当作 &curren 实体。
    raw = re.sub(r'\b(href|action)\s*=\s*(["\'])(.*?)\2',
                 lambda match: match[1] + '=' + match[2] + re.sub(r'&(?!#\d+;|#x[0-9a-fA-F]+;|[A-Za-z][A-Za-z0-9]+;)', '&amp;', match[3]) + match[2],
                 raw, flags=re.I | re.S)
    soup = BeautifulSoup(raw, 'html.parser')
    pending = [(soup, 0)]
    count = 0
    while pending:
        node, depth = pending.pop()
        count += 1
        if count > 20000 or depth > 128:
            raise ValueError('网页结构过大或嵌套过深，超过解析限制')
        pending.extend((child, depth + 1) for child in node.children if getattr(child, 'name', None))
    return soup


def _link_counts(soup):
    """一次自底向上统计每个节点的 a[href] 后代数量。

    旧实现对每个候选区域调用 node.select('a[href]')，大列表页会把整棵子树
    重复遍历上百次；这里改成单次线性累加，density 直接查表。
    """
    counts = {}
    # find_all 是文档序（祖先在前），倒序即保证子节点先于父节点处理。
    # 语义与 node.select('a[href]') 一致：只统计后代，不含节点自身。
    for node in reversed(soup.find_all(True)):
        key = id(node)
        total = counts.get(key, 0)
        counts[key] = total
        parent = node.parent
        if parent is not None:
            parent_key = id(parent)
            counts[parent_key] = counts.get(parent_key, 0) + total + (1 if node.name == 'a' and node.has_attr('href') else 0)
    return counts



def _date_near(anchor, cache=None):
    def parse_date(text):
        precise = normalize_publication_date(text)
        if precise:
            return precise
        timestamp = re.search(
            r'20\d{2}[-./年]\d{1,2}[-./月]\d{1,2}(?:日)?[ T]+\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?',
            text, re.I)
        if timestamp:
            precise = normalize_publication_date(timestamp[0])
            if precise:
                return precise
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

    def content_link(href):
        try:
            return not LIST_PATH.search(urlsplit(href).path) and not str(href).startswith(('#', 'javascript:'))
        except ValueError:
            return False

    def fields_of(node):
        # 同一行的多个链接会重复扫描同一批祖先节点，按节点记忆化。
        key = id(node)
        if cache is not None:
            cached = cache.get(('fields', key))
            if cached is not None:
                return cached
        value = [node] + node.find_all(['time', 'span', 'div', 'em', 'p', 'small'])
        if cache is not None:
            cache[('fields', key)] = value
        return value

    def break_climb(node):
        key = id(node)
        if cache is not None:
            cached = cache.get(('climb', key))
            if cached is not None:
                return cached
        links = {a.get('href') for a in node.find_all('a', href=True, limit=8)
                 if content_link(a['href'])}
        row_classes = ' '.join(node.get('class', []))
        is_row = node.name in ('li', 'tr', 'article') or bool(re.search(r'(?:^|\s)(?:news|news-item|list-item|news_con|news-con|article-list-item)(?:\s|$)', row_classes))
        value = len(links) > 1 and not is_row
        if cache is not None:
            cache[('climb', key)] = value
        return value

    nodes = []
    node = anchor
    for _ in range(5):
        if node is None:
            break
        if node is not anchor and break_climb(node):
            break
        nodes.append(node)
        node = node.parent
    # 先在整条文章的范围内找日期元数据，再考虑标题附近的普通日期。
    for node in nodes:
        for field in fields_of(node):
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


_EXCLUDED_TOKENS = {'nav', 'sub-nav', 'subnav', 'navbar', 'sidebar', 'sidebar-list', 'menu', 'navul', 'mnavul', 'zjgx', 'recommend', 'recommended', 'related', 'hot-news', 'breadcrumb', 'breadcrumbs'}


def _excluded_region(anchor, cache=None):
    """判断锚点是否落在导航/页脚/侧栏等区域；同一节点在本次解析内只判定一次。"""
    for node in anchor.parents:
        key = id(node)
        if cache is not None and key in cache:
            if cache[key]:
                return True
            continue
        marker = str(node.get('id', '')) + ' ' + ' '.join(node.get('class', []))
        style = re.sub(r'\s+', '', str(node.get('style', '')).lower())
        excluded = (node.name in ('nav', 'header', 'footer', 'aside') or node.has_attr('hidden')
                    or 'display:none' in style
                    or bool(set(marker.lower().split()) & _EXCLUDED_TOKENS)
                    or 'wp_articlecontent' in node.get('class', []))
        if cache is not None:
            cache[key] = excluded
        if excluded:
            return True
    return False


def _valid_port(parts):
    try:
        parts.port
    except ValueError:
        return False
    return True


def _article(anchor, base, manual=False, allow_attachments=False, cache=None):
    href = str(anchor.get('href', '')).strip()
    if not href or len(href) > 8192 or href.startswith(('#', 'javascript:', 'mailto:', 'tel:')):
        return None
    try:
        link = urljoin(base, href)
        parts, source = urlsplit(link), urlsplit(base)
        if not _valid_port(parts):
            return None
    except ValueError:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.scheme not in ('http', 'https') or not _same_site(link, base):
        return None
    suffix = parts.path.lower()
    # 压缩包和图片/音视频永远不是一篇文章，附件文档按需放行。
    if suffix.endswith(('.zip', '.rar', '.7z', '.tar', '.gz', '.jpg', '.jpeg', '.png',
                        '.gif', '.bmp', '.svg', '.webp', '.mp4', '.mp3', '.wmv', '.avi')):
        return None
    attachment = suffix.endswith(('.pdf', '.doc', '.docx', '.xls', '.xlsx'))
    if attachment and not allow_attachments:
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
    date = _date_near(anchor, cache)
    if not title or len(title) > 1000 or title.lower().startswith(('http://', 'https://')) or PAGE_TEXT.fullmatch(title.strip(' >»›')):
        return None
    if link == source._replace(fragment='').geturl():
        return None
    if not known and not (attachment and allow_attachments):
        if LIST_PATH.search(parts.path) or any(k.lower() in ('page', 'pageno', 'pageindex') for k in query):
            return None
        content_path = bool(re.search(r'/(?:news|article|content|detail|show)/.+|/\d{4}/.+|/[^/]*\d{3,}[^/]*\.(?:html?|shtml)$', parts.path, re.I))
        content_query = any(k.lower() in ('id', 'articleid', 'newsid', 'infoid', 'contentid') for k in query)
        if not (content_path or content_query or date or manual and parts.path.endswith(('.htm', '.html', '.shtml'))):
            return None
        if len(title) < 6:
            return None
    if attachment and re.fullmatch(r'(?:点击)?(?:下载|查看|打开|附件)(?:附件|文件)?(?:\s*\d+)?', title.strip(), re.I):
        # “点击下载”这类按钮文字不是文章标题。
        return None
    return {'title': title, 'url': link, 'date': date}


def _region_selector(node):
    """仅用于预览解释所选区域，不把推测选择器写进用户配置。"""
    if node.get('id'):
        return node.name + '#' + str(node['id'])
    classes = node.get('class', [])
    return node.name + ''.join('.' + c for c in classes[:2])


def parse_page(raw, url, selector='', soup=None, allow_attachments=False):
    soup = soup if soup is not None else _soup(raw)
    reason = public_page_reason(soup)
    if reason:
        raise ValueError(reason)
    _prepare_public_form_links(soup, url)
    if selector and selector.strip() != 'a[href]':
        try:
            selected = soup.select(selector)
        except Exception as exc:
            # soupsieve 抛的是 SelectorSyntaxError（还带源码上下文），不是 ValueError。
            raise ValueError(f'手动选择器语法有误，请在浏览器里核对后重新填写：{exc.__class__.__name__}') from None
        rows = [_article(a, url, manual=True, allow_attachments=allow_attachments, cache={})
                for a in selected if getattr(a, 'name', None) == 'a']
        articles = list({a['url']: a for a in rows if a}.values())
        if not articles:
            raise ValueError('手动选择器未找到文章，请核对选择器或清空后使用自动识别')
        return articles, {'mode': '手动覆盖', 'region': selector}

    # 排除导航、页脚等区域，再按重复的父级结构聚合候选文章。
    anchors = []
    regions = {}
    excluded_cache = {}
    date_cache = {}
    if len(soup.find_all('a', href=True, limit=4001)) > 4000:
        raise ValueError('网页链接过多，超过解析限制')
    for anchor in soup.select('a[href]'):
        if _excluded_region(anchor, excluded_cache):
            continue
        article = _article(anchor, url, allow_attachments=allow_attachments, cache=date_cache)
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
    link_counts = _link_counts(soup) if regions else {}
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
        density = n / max(n, link_counts.get(id(node), 0) or n)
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
        marker = str(node.get('id', '')) + ' ' + ' '.join(node.get('class', []))
        if re.search(r'(?:recommend|related|hotnews|recent|sidebar|breadcrumb)', marker, re.I):
            score -= 8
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
    """公开表单列表模板：读取常量原文 ID，不执行网页脚本。"""
    if not (soup.select_one('input[name="processInsId"]') and soup.select_one('a[onclick*="gotodetail"]')):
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
        if len(stack) > 20000:
            raise ValueError('公开数据列表超出解析限制')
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
                    article['date'] = normalize_publication_date(raw_date)
                    result.setdefault(article['url'], article)
            # Records with a title+URL are leaves; avoid traversing large article bodies.
            if not (isinstance(title, str) and isinstance(link, str)):
                stack.extend(reversed([v for v in node.values() if isinstance(v, (dict, list))]))
    if stack:
        raise ValueError('公开数据列表超出解析限制')
    return list(result.values())


def ajax_list_spec(raw, soup=None):
    """读取维网列表模板中的常量参数，不运行网页JavaScript。"""
    soup = soup if soup is not None else _soup(raw)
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


def json_list_url(raw, url, soup=None):
    """识别明确把同站静态 JSON 交给分页组件的模板，不运行网页脚本。"""
    for script in (soup if soup is not None else _soup(raw)).find_all('script'):
        text = script.get_text()
        if 'setDataAndPagination(' not in text or 'JSON.parse(data)' not in text:
            continue
        match = re.search(r'\$\.getScript\(\s*["\']([^"\']+\.js)(?:\?[^"\']*)?["\']', text)
        if match:
            link = urljoin(url, match[1])
            if urlsplit(link).scheme in ('http', 'https') and urlsplit(link).netloc == urlsplit(url).netloc:
                return link
    return None


def parse_articles(raw, url, selector='', soup=None, allow_attachments=False):
    return parse_page(raw, url, selector, soup, allow_attachments)[0]


def next_page(raw, url, soup=None):
    soup = soup if soup is not None else _soup(raw)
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
    if soup.select_one('input[name="processInsId"]') and soup.select_one('a[onclick*="fenye"]'):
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
    if len(str(href)) > 8192:
        return None
    try:
        link = urlsplit(urljoin(base, href))._replace(fragment='')
        source = urlsplit(base)._replace(fragment='')
        if not _valid_port(link):
            return None
    except ValueError:
        return None
    if link.username is not None or link.password is not None:
        return None
    if link.scheme in ('http', 'https') and link.netloc == source.netloc and link != source:
        return link.geturl()
    return None


def article_metadata(raw, article, soup=None):
    """只用原文明确的标题、发布日期；摘要中的活动时间不参与补全。"""
    soup = soup if soup is not None else _soup(raw)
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
    for node in soup.select('[itemprop~="datePublished"]'):
        dates.append(str(node.get('content') or node.get('datetime') or node.get_text(' ', strip=True)))
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.get_text())
        except (ValueError, TypeError):
            continue
        pending = [data]
        visited = 0
        while pending and visited < 20000:
            node = pending.pop()
            visited += 1
            if isinstance(node, dict):
                value = node.get('datePublished')
                if isinstance(value, str):
                    dates.append(value)
                pending.extend(value for value in node.values() if isinstance(value, (dict, list)))
            elif isinstance(node, list):
                pending.extend(value for value in node if isinstance(value, (dict, list)))
    for node in soup.select('h1, h2, h3, .article-title, .arti_title, .Article_Title, .articleTitle, .v_news_content_title'):
        candidates.append(node.get_text(' ', strip=True))
    for node in soup.select('.pubdate, .publish-time, .arti_metas .arti_update, .article-meta .date'):
        dates.append(node.get_text(' ', strip=True))
    def normalize(text):
        return re.sub(r'\s+', '', text)
    prefix = re.sub(r'(?:\.{3}|…)+\s*$', '', article['title'])
    result = {}
    if prefix != article['title']:
        for value in candidates:
            title = re.sub(r'\s+', ' ', value).strip()
            if normalize(title).startswith(normalize(prefix)) and len(title) > len(prefix):
                result['title'] = title
                break
    normalized_dates = {normalize_publication_date(value) for value in dates}
    normalized_dates.discard('')
    if len(normalized_dates) == 1:
        result['date'] = next(iter(normalized_dates))
    elif normalized_dates:
        day_values = {value[:10] for value in normalized_dates}
        timestamps = {value for value in normalized_dates if 'T' in value}
        if len(day_values) == 1 and len(timestamps) == 1:
            result['date'] = next(iter(timestamps))
        else:
            result['publication_date_conflict'] = True
    return result


