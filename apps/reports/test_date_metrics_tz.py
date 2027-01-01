from datetime import date, datetime, timedelta, timezone as dt_timezone
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytz

from django.db.models import Count
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from audits.const import LoginStatusChoices, LoginTypeChoices
from audits.models import UserLoginLog
from reports.mixins import DateRangeMixin, aggregate_by_date


class AggregateByDateTimezoneTests(TestCase):
    def test_default_buckets_by_local_day_positive_offset(self) -> None:
        shanghai = ZoneInfo('Asia/Shanghai')
        local_day = date(2026, 6, 15)
        # 00:30+08:00 is 2026-06-14 16:30 UTC (previous UTC day).
        early_local = datetime(2026, 6, 15, 0, 30, 0, tzinfo=shanghai)

        with timezone.override(shanghai):
            UserLoginLog.objects.create(
                username='tz-report-user-shanghai',
                type=LoginTypeChoices.web,
                ip='127.0.0.1',
                datetime=early_local,
                status=LoginStatusChoices.success,
            )
            queryset = UserLoginLog.objects.filter(username='tz-report-user-shanghai')
            data = aggregate_by_date(queryset, 'datetime', [local_day], total=Count('id'))
            self.assertEqual(data[local_day]['total'], 1)

            utc_data = aggregate_by_date(
                queryset, 'datetime', [date(2026, 6, 14), local_day], localtime=False, total=Count('id')
            )
            self.assertEqual(utc_data[date(2026, 6, 14)]['total'], 1)
            self.assertEqual(utc_data[local_day]['total'], 0)

    def test_default_buckets_by_local_day_negative_offset(self) -> None:
        la = ZoneInfo('America/Los_Angeles')
        local_day = date(2026, 6, 15)
        # 23:30-07:00 is 2026-06-16 06:30 UTC (next UTC day).
        late_local = datetime(2026, 6, 15, 23, 30, 0, tzinfo=la)

        with timezone.override(la):
            UserLoginLog.objects.create(
                username='tz-report-user-la',
                type=LoginTypeChoices.web,
                ip='127.0.0.1',
                datetime=late_local,
                status=LoginStatusChoices.success,
            )
            queryset = UserLoginLog.objects.filter(username='tz-report-user-la')
            data = aggregate_by_date(queryset, 'datetime', [local_day], total=Count('id'))
            self.assertEqual(data[local_day]['total'], 1)


class _DummyQuerySet:
    def __init__(self) -> None:
        self.filter_kwargs: dict[str, datetime] | None = None

    def filter(self, **kwargs: datetime) -> '_DummyQuerySet':
        self.filter_kwargs = kwargs
        return self


class DateRangeMixinTimezoneTests(SimpleTestCase):
    def test_filter_by_date_range_uses_aware_local_midnight_bounds(self) -> None:
        shanghai = ZoneInfo('Asia/Shanghai')
        fixed_now_utc = datetime(2026, 6, 15, 4, 0, 0, tzinfo=dt_timezone.utc)  # 2026-06-15 12:00+08:00

        with timezone.override(shanghai), patch('django.utils.timezone.now', return_value=fixed_now_utc):
            mixin = DateRangeMixin()
            mixin.request = APIView().initialize_request(APIRequestFactory().get('/', {'days': '1'}))
            qs: Any = _DummyQuerySet()
            mixin.filter_by_date_range(qs, 'date_created')

            assert qs.filter_kwargs is not None
            self.assertEqual(
                qs.filter_kwargs,
                {
                    'date_created__gte': datetime(2026, 6, 15, 0, 0, 0, tzinfo=shanghai),
                    'date_created__lt': datetime(2026, 6, 16, 0, 0, 0, tzinfo=shanghai),
                },
            )
            self.assertTrue(timezone.is_aware(qs.filter_kwargs['date_created__gte']))
            self.assertTrue(timezone.is_aware(qs.filter_kwargs['date_created__lt']))

    def test_filter_by_date_range_uses_correct_offset_with_pytz_timezone(self) -> None:
        la = pytz.timezone('America/Los_Angeles')
        fixed_now_utc = datetime(2026, 6, 15, 18, 0, 0, tzinfo=dt_timezone.utc)
        early_utc = datetime(2026, 6, 15, 7, 30, 0, tzinfo=dt_timezone.utc)

        with timezone.override(la), patch('django.utils.timezone.now', return_value=fixed_now_utc):
            mixin = DateRangeMixin()
            mixin.request = APIView().initialize_request(APIRequestFactory().get('/', {'days': '1'}))
            qs: Any = _DummyQuerySet()
            mixin.filter_by_date_range(qs, 'date_created')

            assert qs.filter_kwargs is not None
            start = qs.filter_kwargs['date_created__gte']
            self.assertEqual(start.utcoffset(), timedelta(hours=-7))
            self.assertLessEqual(start, early_utc)
