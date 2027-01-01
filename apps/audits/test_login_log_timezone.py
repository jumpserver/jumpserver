from datetime import datetime, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytz
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from audits.const import LoginStatusChoices, LoginTypeChoices
from audits.models import UserLoginLog
from audits.signal_handlers.login_log import on_user_auth_success


class LoginLogTimezoneTests(SimpleTestCase):
    def test_on_user_auth_success_stores_local_login_time_in_session(self):
        shanghai = ZoneInfo('Asia/Shanghai')
        fixed_utc = datetime(2026, 6, 14, 16, 30, 0, tzinfo=dt_timezone.utc)  # 2026-06-15 00:30:00+08:00
        request = SimpleNamespace(session={}, META={})
        user = SimpleNamespace(id='user-1', name='Alice', username='alice', mfa_enabled=False)
        fake_instance = SimpleNamespace(id='log-1')

        with timezone.override(shanghai), \
                patch('audits.signal_handlers.login_log.check_different_city_login_if_need'), \
                patch('audits.signal_handlers.login_log.generate_data', return_value={'datetime': fixed_utc}), \
                patch('audits.signal_handlers.login_log.write_login_log', return_value=fake_instance), \
                patch('audits.signal_handlers.login_log.create_user_session'):
            on_user_auth_success(sender=None, user=user, request=request)

        self.assertEqual(request.session['login_time'], '2026-06-15 00:30:00')


class UserLoginLogRangeTimezoneTests(TestCase):
    def test_get_login_logs_uses_aware_local_half_open_day_bounds(self):
        shanghai = ZoneInfo('Asia/Shanghai')
        # 2026-06-15 00:30:00+08:00 (previous UTC day) and 23:59:59.500000+08:00 (sub-second end of day).
        early = datetime(2026, 6, 15, 0, 30, 0, tzinfo=shanghai)
        late = datetime(2026, 6, 15, 23, 59, 59, 500000, tzinfo=shanghai)
        next_day = datetime(2026, 6, 16, 0, 0, 0, tzinfo=shanghai)

        with timezone.override(shanghai):
            for dt in (early, late, next_day):
                UserLoginLog.objects.create(
                    username='tz-login-range-user',
                    type=LoginTypeChoices.web,
                    ip='127.0.0.1',
                    datetime=dt,
                    status=LoginStatusChoices.success,
                )

            qs = UserLoginLog.get_login_logs(
                date_from='2026-06-15',
                date_to='2026-06-15',
                user='tz-login-range-user',
            )
            self.assertEqual(qs.count(), 2)

    def test_get_login_logs_includes_early_local_record_with_pytz_timezone(self):
        la = pytz.timezone('America/Los_Angeles')
        login_at = datetime(2026, 6, 15, 7, 30, 0, tzinfo=dt_timezone.utc)  # 00:30 PDT

        with timezone.override(la):
            UserLoginLog.objects.create(
                username='tz-login-pytz-user',
                type=LoginTypeChoices.web,
                ip='127.0.0.1',
                datetime=login_at,
                status=LoginStatusChoices.success,
            )
            qs = UserLoginLog.get_login_logs(
                date_from='2026-06-15',
                date_to='2026-06-15',
                user='tz-login-pytz-user',
            )
            self.assertEqual(qs.count(), 1)
