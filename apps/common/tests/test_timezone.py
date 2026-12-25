from datetime import datetime, timezone as dt_timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase
from django.utils import timezone

from common.plugins.es import ES
from common.templatetags.common_tags import ts_to_date
from common.utils.timezone import contains_time_period, local_monday, local_zero_hour


class TimezoneHelpersTests(SimpleTestCase):
    def test_local_zero_hour_and_local_monday_return_aware_local_datetimes(self):
        shanghai = ZoneInfo('Asia/Shanghai')
        # 2026-06-17 is Wednesday; 16:30 UTC on Jun 16 is 00:30+08:00 on Jun 17.
        fixed_now_utc = datetime(2026, 6, 16, 16, 30, 0, tzinfo=dt_timezone.utc)

        with timezone.override(shanghai), patch('django.utils.timezone.now', return_value=fixed_now_utc):
            zero = local_zero_hour()
            self.assertTrue(timezone.is_aware(zero))
            self.assertEqual(zero, datetime(2026, 6, 17, 0, 0, 0, tzinfo=shanghai))

            monday = local_monday()
            self.assertTrue(timezone.is_aware(monday))
            self.assertEqual(monday, datetime(2026, 6, 15, 0, 0, 0, tzinfo=shanghai))

    def test_contains_time_period_converts_aware_ctime_for_time_and_weekday(self):
        shanghai = ZoneInfo('Asia/Shanghai')
        # 2026-06-14 is Sunday (id='0'); 2026-06-15 is Monday (id='1').
        # 2026-06-14 16:30 UTC == 2026-06-15 00:30+08:00 (Monday 00:30 local).
        ctime_utc = datetime(2026, 6, 14, 16, 30, 0, tzinfo=dt_timezone.utc)
        # Freeze local_now to a different day (Wednesday) to ensure weekday comes from ctime.
        fixed_now_utc = datetime(2026, 6, 17, 4, 0, 0, tzinfo=dt_timezone.utc)
        time_periods = [
            {'id': 0, 'value': ''},
            {'id': 1, 'value': '00:00~01:00'},
            {'id': 2, 'value': ''},
            {'id': 3, 'value': ''},
            {'id': 4, 'value': ''},
            {'id': 5, 'value': ''},
            {'id': 6, 'value': ''},
        ]

        with timezone.override(shanghai), patch('django.utils.timezone.now', return_value=fixed_now_utc):
            self.assertTrue(contains_time_period(time_periods, ctime=ctime_utc))

    def test_es_handler_time_field_converts_aware_utc_datetimes_to_local_time(self):
        shanghai = ZoneInfo('Asia/Shanghai')
        start_utc = datetime(2026, 6, 14, 16, 0, 0, tzinfo=dt_timezone.utc)  # 2026-06-15 00:00:00+08:00
        end_utc = datetime(2026, 6, 15, 15, 59, 59, tzinfo=dt_timezone.utc)  # 2026-06-15 23:59:59+08:00

        with timezone.override(shanghai):
            field, time_range = ES.handler_time_field({
                'datetime__gte': start_utc,
                'datetime__lte': end_utc,
            })

        self.assertEqual(field, 'datetime')
        self.assertEqual(
            time_range,
            {'gte': '2026-06-15 00:00:00', 'lte': '2026-06-15 23:59:59'},
        )

    def test_ts_to_date_uses_current_timezone(self):
        shanghai = ZoneInfo('Asia/Shanghai')
        ts = datetime(2026, 6, 14, 16, 30, 0, tzinfo=dt_timezone.utc).timestamp()

        with timezone.override(shanghai):
            self.assertEqual(ts_to_date(ts), '2026-06-15 00:30:00')
