import re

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


