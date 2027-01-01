import re
from datetime import datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.utils import timezone as dj_timezone
from rest_framework.fields import DateTimeField


def current_zoneinfo(tz: tzinfo | None = None) -> tzinfo:
    """Return a ZoneInfo for named timezones so make_aware uses the correct DST offset.

    TimezoneMiddleware activates pytz zones. Django 5.2 make_aware() attaches those
    with replace(tzinfo=...), which keeps pytz's default LMT offset instead of the
    offset for the given local date.
    """
    tz = tz or dj_timezone.get_current_timezone()
    if isinstance(tz, ZoneInfo):
        return tz
    key = getattr(tz, 'key', None) or getattr(tz, 'zone', None)
    if isinstance(key, str) and key:
        try:
            return ZoneInfo(key)
        except ZoneInfoNotFoundError:
            return tz
    return tz


def make_current_aware(value: datetime, tz: tzinfo | None = None) -> datetime:
    return dj_timezone.make_aware(value, current_zoneinfo(tz))


def as_current_tz(dt: datetime):
    return dt.astimezone(dj_timezone.get_current_timezone())


def utc_now():
    return dj_timezone.now()


def local_now():
    return dj_timezone.localtime(dj_timezone.now())


def local_now_display(fmt='%Y-%m-%d %H:%M:%S'):
    return local_now().strftime(fmt)


def local_now_filename():
    return local_now().strftime('%Y%m%d-%H%M%S')


def local_now_date_display(fmt='%Y-%m-%d'):
    return local_now().strftime(fmt)


def local_zero_hour(fmt: str = '%Y-%m-%d') -> datetime:
    dt = datetime.strptime(local_now().strftime(fmt), fmt)
    return make_current_aware(dt)


def local_monday():
    zero_hour_time = local_zero_hour()
    return zero_hour_time - timedelta(zero_hour_time.weekday())


def is_date_more_than(d1, d2, threshold='1d'):
    if d1 is None:
        return False
    if d2 is None:
        return True

    kwargs = {}
    if 'd' in threshold:
        kwargs['days'] = int(threshold[:-1])
    elif 'h' in threshold:
        kwargs['hours'] = int(threshold[:-1])
    elif 'm' in threshold:
        kwargs['minutes'] = int(threshold[:-1])
    else:
        raise ValueError('Invalid threshold format')

    delta = dj_timezone.timedelta(**kwargs)
    return d1 - d2 > delta


_TIME_OF_DAY = re.compile(r'(?:[01]\d|2[0-3]):[0-5]\d')


def parse_time_range(value: str) -> tuple[str, str] | None:
    """
    Parses "HH:MM~HH:MM" into comparable (start, end) strings, or returns None when malformed.
    An end of "00:00" means midnight at the end of the day.
    """
    parts = value.split('~')
    if len(parts) != 2:
        return None
    start, end = (part.strip() for part in parts)
    if not _TIME_OF_DAY.fullmatch(start) or not _TIME_OF_DAY.fullmatch(end):
        return None
    return start, "24:00" if end == "00:00" else end


def contains_time_period(time_periods: list[dict] | None, ctime: datetime | None = None) -> bool:
    """
    time_periods: [{"id": 1, "value": "00:00~07:30、10:00~13:00"}, {"id": 2, "value": "00:00~00:00"}]
    """
    if not time_periods or all(item.get('value') == "" for item in time_periods):
        # 需要处理 [{"id":1,"value":""},{"id":2,"value":""},{"id":3,"value":""},...]情况
        # 都没选择相当于全选
        return True

    if ctime is None:
        ctime = local_now()
    elif dj_timezone.is_aware(ctime):
        ctime = dj_timezone.localtime(ctime)
    current_time = ctime.strftime('%H:%M')
    weekday = ctime.strftime('%w')
    # A weekday missing from the rule (e.g. created through the API) has no allowed period.
    today_time_period = next((item for item in time_periods if str(item.get('id')) == weekday), None)
    today_time_period = (today_time_period or {}).get('value')
    if not today_time_period:
        return False

    for time in today_time_period.split('、'):
        time_range = parse_time_range(time)
        if time_range and time_range[0] <= current_time <= time_range[1]:
            return True
    return False


_rest_dt_field = DateTimeField()
dt_parser = _rest_dt_field.to_internal_value
dt_formatter = _rest_dt_field.to_representation
