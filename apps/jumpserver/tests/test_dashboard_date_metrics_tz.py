from datetime import datetime, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase
from django.utils import timezone

from jumpserver.api.dashboard import IndexApi


class _FakeQuerySet:
    def __init__(self, rows):
        self.rows = rows
        self.filter_kwargs = None

    def filter(self, **kwargs):
        self.filter_kwargs = kwargs
        return self

    def values_list(self, *fields):
        return self.rows


class DashboardDateMetricsTimezoneTests(SimpleTestCase):
    def test_early_morning_positive_offset_record_is_counted_on_local_day(self):
        shanghai = ZoneInfo('Asia/Shanghai')
        fixed_now_utc = datetime(2026, 6, 15, 4, 0, 0, tzinfo=dt_timezone.utc)  # 12:00+08:00
        early_local = datetime(2026, 6, 15, 0, 30, 0, tzinfo=shanghai)
        early_utc = early_local.astimezone(dt_timezone.utc)  # 2026-06-14 16:30Z

        with timezone.override(shanghai), patch('django.utils.timezone.now', return_value=fixed_now_utc):
            api = IndexApi()
            api.request = SimpleNamespace(query_params={'days': '1'})
            queryset = _FakeQuerySet([(early_utc, 'session-id')])

            counts = api.get_date_metrics(queryset, 'date_start', 'id').get('id', [])

            self.assertEqual(counts, [1])
            start, end = queryset.filter_kwargs['date_start__range']
            self.assertTrue(timezone.is_aware(start))
            self.assertLessEqual(start, early_utc)
            self.assertLessEqual(early_utc, end)

    def test_late_evening_negative_offset_record_is_counted_on_local_day(self):
        la = ZoneInfo('America/Los_Angeles')
        fixed_now_utc = datetime(2026, 6, 16, 6, 50, 0, tzinfo=dt_timezone.utc)  # 2026-06-15 23:50-07:00
        late_local = datetime(2026, 6, 15, 23, 30, 0, tzinfo=la)
        late_utc = late_local.astimezone(dt_timezone.utc)  # 2026-06-16 06:30Z

        with timezone.override(la), patch('django.utils.timezone.now', return_value=fixed_now_utc):
            api = IndexApi()
            api.request = SimpleNamespace(query_params={'days': '1'})
            queryset = _FakeQuerySet([(late_utc, 'session-id')])

            counts = api.get_date_metrics(queryset, 'date_start', 'id').get('id', [])

            self.assertEqual(counts, [1])
            start, end = queryset.filter_kwargs['date_start__range']
            self.assertLessEqual(start, late_utc)
            self.assertLessEqual(late_utc, end)

    def test_days_to_datetime_is_aware_local_midnight(self):
        shanghai = ZoneInfo('Asia/Shanghai')
        fixed_now_utc = datetime(2026, 6, 15, 4, 0, 0, tzinfo=dt_timezone.utc)  # 2026-06-15 12:00+08:00

        with timezone.override(shanghai), patch('django.utils.timezone.now', return_value=fixed_now_utc):
            api = IndexApi()
            api.request = SimpleNamespace(query_params={'days': '1'})
            start = api.days_to_datetime
            self.assertTrue(timezone.is_aware(start))
            local_start = timezone.localtime(start)
            self.assertEqual(local_start, datetime(2026, 6, 15, 0, 0, 0, tzinfo=shanghai))

            api_week = IndexApi()
            api_week.request = SimpleNamespace(query_params={'days': '7'})
            self.assertTrue(timezone.is_aware(api_week.days_to_datetime))
            self.assertEqual(api_week.days_to_datetime, start - timezone.timedelta(days=7))
