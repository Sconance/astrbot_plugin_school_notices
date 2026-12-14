"""Publication-time identity and retention helpers."""
import re
from datetime import date, datetime, time, timedelta, timezone


RETENTION_DAYS = 30
PUBLICATION_TIMEZONE = timezone(timedelta(hours=8), 'Asia/Shanghai')
_DATE_ONLY = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def normalize_publication_date(value):
    """Return a local ISO date or timestamp, retaining available time precision."""
    if not isinstance(value, str) or not value.strip():
        return ''
    text = value.strip()
    if _DATE_ONLY.fullmatch(text):
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError:
            return ''

    candidate = text.replace('年', '-').replace('月', '-').replace('日', '')
    candidate = re.sub(r'(\d)\s*时\s*(?=\d)', r'\1:', candidate)
    candidate = re.sub(r'(\d)\s*分\s*(?=\d)', r'\1:', candidate)
    candidate = re.sub(r'(\d)\s*分(?!\d)', r'\1', candidate)
    candidate = re.sub(r'(\d)\s*秒', r'\1', candidate)
    candidate = re.sub(r'\s+', 'T', candidate.strip(), count=1)

    # Accept a date without a time, including common Chinese and slash forms.
    date_match = re.search(r'(?<!\d)(20\d{2})[-./](\d{1,2})[-./](\d{1,2})(?!\d)', candidate)
    if not date_match:
        return ''
    try:
        date_value = date(*map(int, date_match.groups()))
    except ValueError:
        return ''
    remainder = candidate[date_match.end():].strip()
    if not remainder:
        return date_value.isoformat()
    remainder = remainder.lstrip('T ,')
    if not remainder:
        return date_value.isoformat()

    try:
        parsed = datetime.fromisoformat(f'{date_value.isoformat()}T{remainder}'.replace('Z', '+00:00'))
    except ValueError:
        return ''
    has_seconds = bool(re.search(r'\d{1,2}:\d{2}:\d{2}', remainder))
    parsed = parsed.replace(tzinfo=PUBLICATION_TIMEZONE) if parsed.tzinfo is None else parsed
    parsed = parsed.astimezone(PUBLICATION_TIMEZONE)
    if parsed.microsecond:
        timestamp = parsed.isoformat(timespec='microseconds')
    else:
        timestamp = parsed.isoformat(timespec='seconds' if has_seconds else 'minutes')
    return timestamp


def _as_local_datetime(value):
    normalized = normalize_publication_date(value)
    if not normalized:
        return None
    try:
        if 'T' in normalized:
            return datetime.fromisoformat(normalized).astimezone(PUBLICATION_TIMEZONE)
        return datetime.combine(date.fromisoformat(normalized), time.min, PUBLICATION_TIMEZONE)
    except ValueError:
        return None


def retention_cutoff(today=None):
    current = today or datetime.now(PUBLICATION_TIMEZONE).date()
    if isinstance(current, datetime):
        current = current.astimezone(PUBLICATION_TIMEZONE).date() if current.tzinfo else current.date()
    return (current - timedelta(days=RETENTION_DAYS)).isoformat()


def is_recent_publication(value, today=None):
    published = normalize_publication_date(value)
    if not published:
        return False
    current = today or datetime.now(PUBLICATION_TIMEZONE).date()
    if isinstance(current, datetime):
        current_date = (current.astimezone(PUBLICATION_TIMEZONE).date()
                        if current.tzinfo else current.date())
    else:
        current_date = current
    day = published[:10]
    if not retention_cutoff(current_date) <= day <= current_date.isoformat():
        return False
    if today is None and 'T' in published:
        return _as_local_datetime(published) <= datetime.now(PUBLICATION_TIMEZONE)
    return True


def is_after_start(value, started_at):
    normalized = normalize_publication_date(value)
    published = _as_local_datetime(normalized)
    if published is None:
        return False
    try:
        start = datetime.fromtimestamp(float(started_at), PUBLICATION_TIMEZONE)
    except (TypeError, ValueError, OverflowError, OSError):
        return False
    # Date-only sources cannot prove that a same-day notice appeared after enablement.
    if 'T' not in normalized:
        return published.date() > start.date()
    if re.search(r'T\d{2}:\d{2}:\d{2}', normalized) and '.' not in normalized:
        start = start.replace(microsecond=0)
    elif re.search(r'T\d{2}:\d{2}', normalized):
        start = start.replace(second=0, microsecond=0)
    return published > start
