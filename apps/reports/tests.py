import datetime
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.db.models import Count
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import NoReverseMatch, Resolver404, resolve, reverse
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from assets.models import Asset, Platform
from audits.const import LoginStatusChoices
from audits.models import PasswordChangeLog, UserLoginLog
from orgs.models import Organization
from orgs.utils import tmp_to_org
from reports import views as report_views
from reports.api.assets.asset import AssetStatisticApi
from reports.api.report import get_report_chart_info
from reports.mixins import (
    aggregate_by_date,
    build_asset_activity_report,
    build_asset_statistics_report,
    build_user_change_password_report,
    build_user_login_report,
)
from terminal.models import Session
from users.models import User


class RetiredReportPdfRoutesTests(SimpleTestCase):
    def test_legacy_report_pdf_and_mail_routes_are_removed(self):
        for path in ('/core/reports/export-pdf/', '/core/reports/send-mail/'):
            with self.subTest(path=path):
                with self.assertRaises(Resolver404):
                    resolve(path)

    def test_legacy_report_url_names_cannot_be_reversed(self):
        for name in ('reports:export-pdf', 'reports:send-mail'):
            with self.subTest(name=name):
                with self.assertRaises(NoReverseMatch):
                    reverse(name)

    def test_charts_map_preserved_for_report_api(self):
        info = get_report_chart_info('UserLoginReport')
        self.assertEqual(info['path'], '/ui/#/reports/users/user-activity')
        self.assertTrue(info['title'])

        for retired_symbol in ('ExportPdfView', 'SendMailView', 'export_chart_to_pdf'):
            with self.subTest(symbol=retired_symbol):
                self.assertFalse(hasattr(report_views, retired_symbol))


@override_settings(TIME_ZONE='Asia/Shanghai', USE_TZ=True)
class ReportTimezoneAggregationTests(TestCase):
    SHANGHAI_TZ = ZoneInfo('Asia/Shanghai')
    FIXED_LOCAL_NOW = datetime.datetime(2026, 12, 24, 12, 0, 0, tzinfo=SHANGHAI_TZ)
    TODAY_EARLY = datetime.datetime(2026, 12, 24, 0, 30, 0, tzinfo=SHANGHAI_TZ)
    TWO_DAYS_AGO_EARLY = datetime.datetime(2026, 12, 22, 1, 0, 0, tzinfo=SHANGHAI_TZ)

    def setUp(self) -> None:
        super().setUp()
        self.org = Organization.default()
        self.factory = APIRequestFactory()

    @contextmanager
    def _shanghai_context(self) -> Iterator[None]:
        with (
            patch('django.utils.timezone.now', return_value=self.FIXED_LOCAL_NOW),
            timezone.override(self.SHANGHAI_TZ),
            tmp_to_org(self.org),
        ):
            yield

    def test_aggregate_by_date_defaults_to_current_timezone(self) -> None:
        with timezone.override(self.SHANGHAI_TZ), tmp_to_org(self.org):
            UserLoginLog.objects.create(
                username='tz-default-alice',
                type='W',
                ip='10.0.0.1',
                status=LoginStatusChoices.success,
                datetime=self.TODAY_EARLY,
                backend='password',
            )
            dates = [datetime.date(2026, 12, 23), datetime.date(2026, 12, 24)]
            qs = UserLoginLog.objects.filter(username='tz-default-alice')

            default_counts = aggregate_by_date(qs, 'datetime', dates, total=Count('id'))
            self.assertEqual(default_counts[datetime.date(2026, 12, 23)]['total'], 0)
            self.assertEqual(default_counts[datetime.date(2026, 12, 24)]['total'], 1)

            utc_counts = aggregate_by_date(qs, 'datetime', dates, localtime=False, total=Count('id'))
            self.assertEqual(utc_counts[datetime.date(2026, 12, 23)]['total'], 1)
            self.assertEqual(utc_counts[datetime.date(2026, 12, 24)]['total'], 0)

    def test_user_login_report_local_midnight_alignment(self) -> None:
        with self._shanghai_context():
            UserLoginLog.objects.create(
                username='alice',
                type='W',
                ip='10.0.0.1',
                status=LoginStatusChoices.success,
                datetime=self.TODAY_EARLY,
                backend='password',
            )
            UserLoginLog.objects.create(
                username='bob',
                type='W',
                ip='10.0.0.2',
                status=LoginStatusChoices.failed,
                datetime=self.TODAY_EARLY,
                backend='password',
            )
            UserLoginLog.objects.create(
                username='charlie',
                type='W',
                ip='10.0.0.3',
                status=LoginStatusChoices.success,
                datetime=self.TWO_DAYS_AGO_EARLY,
                backend='password',
            )
            UserLoginLog.objects.create(
                username='dave',
                type='W',
                ip='10.0.0.4',
                status=LoginStatusChoices.failed,
                datetime=self.TWO_DAYS_AGO_EARLY,
                backend='password',
            )

            payload_1d, _, _ = build_user_login_report(days=1)
            self.assertEqual(payload_1d['user_login_log_metrics']['dates_metrics_date'], ['12-24'])
            self.assertEqual(payload_1d['user_login_log_metrics']['dates_metrics_success_total'], [1])
            self.assertEqual(payload_1d['user_login_log_metrics']['dates_metrics_failure_total'], [1])
            self.assertEqual(payload_1d['user_login_time_metrics']['00:00-06:00'], 1)
            method_totals_1d = list(payload_1d['user_login_method_metrics']['dates_metrics_total'].values())
            self.assertEqual(method_totals_1d, [[1]])

            payload_7d, _, _ = build_user_login_report(days=7)
            labels = payload_7d['user_login_log_metrics']['dates_metrics_date']
            success_by_label = dict(zip(labels, payload_7d['user_login_log_metrics']['dates_metrics_success_total']))
            failed_by_label = dict(zip(labels, payload_7d['user_login_log_metrics']['dates_metrics_failure_total']))
            self.assertEqual(
                success_by_label,
                {'12-18': 0, '12-19': 0, '12-20': 0, '12-21': 0, '12-22': 1, '12-23': 0, '12-24': 1},
            )
            self.assertEqual(
                failed_by_label,
                {'12-18': 0, '12-19': 0, '12-20': 0, '12-21': 0, '12-22': 1, '12-23': 0, '12-24': 1},
            )

    def test_user_change_password_report_local_midnight_alignment(self) -> None:
        with self._shanghai_context():
            user = User.objects.create(username='pw_alice', name='PW Alice', email='pw_alice@example.com')
            self.org.add_member(user)
            user_display = f'{user.name}({user.username})'

            log_today = PasswordChangeLog.objects.create(user=user_display, change_by='Admin(admin)')
            PasswordChangeLog.objects.filter(pk=log_today.pk).update(datetime=self.TODAY_EARLY)

            log_prev = PasswordChangeLog.objects.create(user=user_display, change_by='Admin(admin)')
            PasswordChangeLog.objects.filter(pk=log_prev.pk).update(datetime=self.TWO_DAYS_AGO_EARLY)

            payload_1d, _, _ = build_user_change_password_report(days=1)
            self.assertEqual(payload_1d['total_count_change_password']['total'], 1)
            self.assertEqual(payload_1d['user_change_password_metrics']['dates_metrics_date'], ['12-24'])
            self.assertEqual(payload_1d['user_change_password_metrics']['dates_metrics_total'], [1])

            payload_7d, _, _ = build_user_change_password_report(days=7)
            counts_by_label = dict(zip(
                payload_7d['user_change_password_metrics']['dates_metrics_date'],
                payload_7d['user_change_password_metrics']['dates_metrics_total'],
            ))
            self.assertEqual(
                counts_by_label,
                {'12-18': 0, '12-19': 0, '12-20': 0, '12-21': 0, '12-22': 1, '12-23': 0, '12-24': 1},
            )

    def test_asset_activity_report_local_midnight_alignment(self) -> None:
        with self._shanghai_context():
            Session.objects.create(
                user='Alice(alice)',
                user_id='user-1',
                asset='web-01',
                asset_id='asset-1',
                account='root',
                account_id='acc-1',
                date_start=self.TODAY_EARLY,
            )
            Session.objects.create(
                user='Bob(bob)',
                user_id='user-2',
                asset='web-02',
                asset_id='asset-2',
                account='root',
                account_id='acc-2',
                date_start=self.TWO_DAYS_AGO_EARLY,
            )

            payload_1d, _, _ = build_asset_activity_report(days=1)
            self.assertEqual(payload_1d['session_stats']['total'], 1)
            self.assertEqual(payload_1d['asset_login_log_metrics']['dates_metrics_date'], ['12-24'])
            self.assertEqual(payload_1d['asset_login_log_metrics']['dates_metrics_total'], [1])
            self.assertEqual(payload_1d['user_asset_activity_metrics']['dates_metrics_total_count_active_users'], [1])
            self.assertEqual(payload_1d['user_asset_activity_metrics']['dates_metrics_total_count_active_assets'], [1])

            payload_7d, _, _ = build_asset_activity_report(days=7)
            counts_by_label = dict(zip(
                payload_7d['asset_login_log_metrics']['dates_metrics_date'],
                payload_7d['asset_login_log_metrics']['dates_metrics_total'],
            ))
            self.assertEqual(
                counts_by_label,
                {'12-18': 0, '12-19': 0, '12-20': 0, '12-21': 0, '12-22': 1, '12-23': 0, '12-24': 1},
            )

    def test_asset_statistics_report_and_legacy_api_local_midnight_alignment(self) -> None:
        with self._shanghai_context():
            platform = Platform.objects.first()
            if platform is None:
                platform = Platform.objects.create(name='Linux-Test', category='host', type='linux')
            asset_today = Asset.objects.create(
                name='tz-asset-today',
                address='10.10.0.1',
                platform=platform,
            )
            Asset.objects.filter(pk=asset_today.pk).update(date_created=self.TODAY_EARLY)

            asset_prev = Asset.objects.create(
                name='tz-asset-prev',
                address='10.10.0.2',
                platform=platform,
            )
            Asset.objects.filter(pk=asset_prev.pk).update(date_created=self.TWO_DAYS_AGO_EARLY)

            payload_1d, _, _ = build_asset_statistics_report(days=1)
            self.assertEqual(payload_1d['added_asset_metrics']['dates_metrics_date'], ['12-24'])
            self.assertEqual(payload_1d['added_asset_metrics']['dates_metrics_total'], [1])

            payload_7d, _, _ = build_asset_statistics_report(days=7)
            counts_by_label = dict(zip(
                payload_7d['added_asset_metrics']['dates_metrics_date'],
                payload_7d['added_asset_metrics']['dates_metrics_total'],
            ))
            self.assertEqual(
                counts_by_label,
                {'12-18': 0, '12-19': 0, '12-20': 0, '12-21': 0, '12-22': 1, '12-23': 0, '12-24': 1},
            )

            for days, expected in (
                (1, [1]),
                (7, [0, 0, 0, 0, 1, 0, 1]),
            ):
                with self.subTest(days=days):
                    view = AssetStatisticApi()
                    view.request = view.initialize_request(
                        self.factory.get('/api/v1/reports/asset-statistic/', {'days': str(days)}),
                    )
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter('always', RuntimeWarning)
                        metrics = view.get_added_asset_metrics()
                    naive_warnings = [w for w in caught if 'naive datetime' in str(w.message)]
                    self.assertEqual(naive_warnings, [])
                    self.assertEqual(metrics, expected)

    def test_date_range_mixin_uses_active_timezone(self) -> None:
        ny_tz = ZoneInfo('America/New_York')
        # 2026-12-24 00:30 EST = 2026-12-24 05:30 UTC = 2026-12-24 13:30 Asia/Shanghai
        # 2026-12-23 23:30 EST = 2026-12-24 04:30 UTC = 2026-12-24 12:30 Asia/Shanghai
        ny_now = datetime.datetime(2026, 12, 24, 12, 0, 0, tzinfo=ny_tz)
        ny_today_early = datetime.datetime(2026, 12, 24, 0, 30, 0, tzinfo=ny_tz)
        ny_yesterday_late = datetime.datetime(2026, 12, 23, 23, 30, 0, tzinfo=ny_tz)

        with patch('django.utils.timezone.now', return_value=ny_now), timezone.override(ny_tz), tmp_to_org(self.org):
            platform = Platform.objects.first()
            if platform is None:
                platform = Platform.objects.create(name='Linux-NY', category='host', type='linux')
            a_today = Asset.objects.create(name='ny-today', address='10.20.0.1', platform=platform)
            Asset.objects.filter(pk=a_today.pk).update(date_created=ny_today_early)
            a_yesterday = Asset.objects.create(name='ny-yesterday', address='10.20.0.2', platform=platform)
            Asset.objects.filter(pk=a_yesterday.pk).update(date_created=ny_yesterday_late)

            view = AssetStatisticApi()
            view.request = view.initialize_request(
                self.factory.get('/api/v1/reports/asset-statistic/', {'days': '1'}),
            )
            filtered = list(view.filter_by_date_range(Asset.objects.filter(pk__in=[a_today.pk, a_yesterday.pk]), 'date_created'))
            self.assertEqual([asset.pk for asset in filtered], [a_today.pk])
            self.assertEqual(view.get_added_asset_metrics(), [1])
