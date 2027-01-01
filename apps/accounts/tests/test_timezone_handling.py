from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytz

from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from accounts.api.automations.change_secret_dashboard import ChangeSecretDashboardApi
from accounts.automations.gather_account.filter import parse_date
from accounts.automations.gather_account.manager import format_datetime, get_item_diff
from accounts.const import ChangeSecretRecordStatusChoice


class _DummyQuerySet:
    def __init__(self, rows: list[tuple[datetime, str]]) -> None:
        self.rows = rows
        self.filter_kwargs: dict[str, datetime] | None = None

    def filter(self, **kwargs: datetime) -> '_DummyQuerySet':
        self.filter_kwargs = kwargs
        return self

    def values_list(self, *fields: str) -> list[tuple[datetime, str]]:
        return self.rows


class AccountTimezoneHandlingTests(SimpleTestCase):
    def test_gather_account_format_datetime_avoids_utc_vs_local_false_diff(self) -> None:
        shanghai = ZoneInfo('Asia/Shanghai')
        with timezone.override(shanghai):
            gathered_dt = parse_date('2026-06-15 00:30:00')
            assert gathered_dt is not None
            db_utc_dt = gathered_dt.astimezone(dt_timezone.utc)

            self.assertEqual(format_datetime(db_utc_dt), '2026-06-15 00:30:00')
            self.assertEqual(format_datetime(gathered_dt), '2026-06-15 00:30:00')

            ori_account = SimpleNamespace(date_last_login=db_utc_dt, detail={})
            diff: dict[str, object] = {}
            get_item_diff('date_last_login', ori_account, {'date_last_login': gathered_dt}, diff)
            self.assertEqual(diff, {})

    def test_gather_account_same_instant_with_different_offsets_is_equal(self) -> None:
        shanghai = ZoneInfo('Asia/Shanghai')
        utc_value = datetime(2026, 6, 14, 16, 30, 0, tzinfo=dt_timezone.utc)
        shanghai_value = datetime(2026, 6, 15, 0, 30, 0, tzinfo=shanghai)

        with timezone.override(shanghai):
            ori_account = SimpleNamespace(date_last_login=utc_value, detail={})
            diff: dict[str, object] = {}
            get_item_diff('date_last_login', ori_account, {'date_last_login': shanghai_value}, diff)
            self.assertEqual(diff, {})

    def test_gather_account_dst_fallback_same_clock_time_is_different_instant(self) -> None:
        la = ZoneInfo('America/Los_Angeles')
        old = datetime(2026, 11, 1, 8, 30, 0, tzinfo=dt_timezone.utc)  # 01:30-07:00
        new = datetime(2026, 11, 1, 9, 30, 0, tzinfo=dt_timezone.utc)  # 01:30-08:00

        with timezone.override(la):
            self.assertEqual(format_datetime(old), '2026-11-01 01:30:00')
            self.assertEqual(format_datetime(new), '2026-11-01 01:30:00')
            ori_account = SimpleNamespace(date_last_login=old, detail={})
            diff: dict[str, object] = {}
            get_item_diff('date_last_login', ori_account, {'date_last_login': new}, diff)
            self.assertIn('date_last_login', diff)

    def test_change_secret_dashboard_filter_and_bucketing_use_aware_local_day(self) -> None:
        shanghai = ZoneInfo('Asia/Shanghai')
        fixed_now_utc = datetime(2026, 6, 15, 4, 0, 0, tzinfo=dt_timezone.utc)  # 2026-06-15 12:00+08:00
        early_utc = datetime(2026, 6, 14, 16, 30, 0, tzinfo=dt_timezone.utc)  # 2026-06-15 00:30+08:00

        with timezone.override(shanghai), patch('django.utils.timezone.now', return_value=fixed_now_utc):
            api = ChangeSecretDashboardApi()
            api.request = api.initialize_request(APIRequestFactory().get('/', {'days': '1'}))
            qs = _DummyQuerySet([(early_utc, ChangeSecretRecordStatusChoice.success)])

            metrics = api.calculate_daily_metrics(qs, 'date_finished')

            self.assertEqual(
                qs.filter_kwargs,
                {
                    'date_finished__gte': datetime(2026, 6, 15, 0, 0, 0, tzinfo=shanghai),
                    'date_finished__lt': datetime(2026, 6, 16, 0, 0, 0, tzinfo=shanghai),
                },
            )
            self.assertEqual(metrics['success'], [1])
            self.assertEqual(metrics['failed'], [0])

    def test_change_secret_dashboard_pytz_bounds_include_early_local_record(self) -> None:
        la = pytz.timezone('America/Los_Angeles')
        fixed_now_utc = datetime(2026, 6, 15, 18, 0, 0, tzinfo=dt_timezone.utc)
        early_utc = datetime(2026, 6, 15, 7, 30, 0, tzinfo=dt_timezone.utc)  # 00:30 PDT

        with timezone.override(la), patch('django.utils.timezone.now', return_value=fixed_now_utc):
            api = ChangeSecretDashboardApi()
            api.request = api.initialize_request(APIRequestFactory().get('/', {'days': '1'}))
            qs = _DummyQuerySet([(early_utc, ChangeSecretRecordStatusChoice.success)])

            api.calculate_daily_metrics(qs, 'date_finished')

            assert qs.filter_kwargs is not None
            start = qs.filter_kwargs['date_finished__gte']
            self.assertEqual(start.utcoffset(), timedelta(hours=-7))
            self.assertLessEqual(start, early_utc)
