from datetime import datetime, timezone as dt_timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from common.utils.timezone import local_zero_hour
from orgs.caches import OrgResourceStatisticsCache
from orgs.models import Organization
from terminal.models import Session
from users.models import User


@override_settings(TIME_ZONE='America/Los_Angeles', USE_TZ=True)
class DashboardCacheTimezoneTests(TestCase):
    query = {
        'days': '1',
        'dates_login_times_top10_assets': '1',
        'dates_login_times_top10_users': '1',
        'total_count_today_active_assets': '1',
    }
    fixed_now_utc = datetime(2026, 6, 15, 12, 0, 0, tzinfo=dt_timezone.utc)
    session_at = datetime(2026, 6, 15, 2, 0, 0, tzinfo=dt_timezone.utc)

    def setUp(self) -> None:
        self.org = Organization.default()
        self.admin = User.objects.create_superuser(
            username='tz-cache-dashboard-admin',
            email='tz-cache-dashboard-admin@example.test',
        )
        Session.objects.create(
            org_id=self.org.id,
            user='Cache User(cache-user)',
            user_id='cache-user',
            asset='cache-asset',
            asset_id='cache-asset',
            account='root',
            account_id='cache-account',
            date_start=self.session_at,
        )
        self._marker_key = 'pr18611-unrelated-marker'
        self._redis = OrgResourceStatisticsCache(self.org).redis
        self._redis.set(self._marker_key, 'keep-me')
        self.addCleanup(self._redis.delete, self._marker_key)
        self._clear_stats_caches()

    def _top10_keys(self) -> list[str]:
        keys = []
        for tzname in ('Asia/Shanghai', 'America/Los_Angeles'):
            with timezone.override(ZoneInfo(tzname)), patch(
                'django.utils.timezone.now', return_value=self.fixed_now_utc
            ):
                start_ts = int(local_zero_hour().timestamp())
                keys.append(f'stats:top10_assets:{self.org.id}:1:{start_ts}')
                keys.append(f'stats:top10_users:{self.org.id}:1:{start_ts}')
        return keys

    def _clear_stats_caches(self) -> None:
        cache.delete_many(self._top10_keys())
        with self.captureOnCommitCallbacks(execute=True):
            OrgResourceStatisticsCache(self.org).expire()
            OrgResourceStatisticsCache(Organization.root()).expire()
        self.assertEqual(self._redis.get(self._marker_key), b'keep-me')

    def _client(self, tzname: str) -> APIClient:
        client = APIClient()
        client.force_authenticate(self.admin)
        client.credentials(
            HTTP_X_JMS_ORG=str(self.org.id),
            HTTP_X_TZ=tzname,
        )
        return client

    def _metrics(self, payload: dict) -> tuple[int, int, int]:
        return (
            len(payload.get('dates_login_times_top10_assets') or []),
            len(payload.get('dates_login_times_top10_users') or []),
            int(payload.get('total_count_today_active_assets') or 0),
        )

    def _get(self, tzname: str) -> tuple[int, int, int]:
        response = self._client(tzname).get('/api/v1/index/', self.query)
        self.assertEqual(response.status_code, 200, response.content)
        return self._metrics(response.json())

    def _independent(self, tzname: str) -> tuple[int, int, int]:
        self._clear_stats_caches()
        return self._get(tzname)

    def test_shanghai_then_los_angeles_cache_hit_matches_independent_query(self) -> None:
        with patch('django.utils.timezone.now', return_value=self.fixed_now_utc):
            shanghai_first = self._get('Asia/Shanghai')
            los_angeles_cached = self._get('America/Los_Angeles')
            los_angeles_independent = self._independent('America/Los_Angeles')
            shanghai_independent = self._independent('Asia/Shanghai')

        self.assertEqual(shanghai_first, (1, 1, 1))
        self.assertEqual(los_angeles_independent, (0, 0, 0))
        self.assertEqual(shanghai_independent, (1, 1, 1))
        self.assertEqual(los_angeles_cached, los_angeles_independent)
        self.assertEqual(self._redis.get(self._marker_key), b'keep-me')

    def test_los_angeles_then_shanghai_cache_hit_matches_independent_query(self) -> None:
        with patch('django.utils.timezone.now', return_value=self.fixed_now_utc):
            los_angeles_first = self._get('America/Los_Angeles')
            shanghai_cached = self._get('Asia/Shanghai')
            shanghai_independent = self._independent('Asia/Shanghai')
            los_angeles_independent = self._independent('America/Los_Angeles')

        self.assertEqual(los_angeles_first, (0, 0, 0))
        self.assertEqual(shanghai_independent, (1, 1, 1))
        self.assertEqual(los_angeles_independent, (0, 0, 0))
        self.assertEqual(shanghai_cached, shanghai_independent)
        self.assertEqual(self._redis.get(self._marker_key), b'keep-me')
