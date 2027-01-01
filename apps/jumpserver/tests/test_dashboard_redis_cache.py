from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from common.utils.connection import get_redis_client
from orgs.caches import DATE_CACHE_TTL, OrgResourceStatisticsCache
from orgs.models import Organization
from terminal.models import Session


def _as_int(value) -> int:
    if isinstance(value, bytes):
        value = value.decode()
    if isinstance(value, str):
        return int(value)
    if isinstance(value, int):
        return value
    return 0


def _count_commands(redis, fn):
    counts = {'SCAN': 0, 'HDEL': 0, 'FLUSHDB': 0, 'DEL': 0, 'INCR': 0, 'INCRBY': 0}
    original = redis.execute_command

    def wrapped(*args, **kwargs):
        cmd = str(args[0]).upper() if args else ''
        if cmd in counts:
            counts[cmd] += 1
        return original(*args, **kwargs)

    redis.execute_command = wrapped
    try:
        fn()
    finally:
        redis.execute_command = original
    return counts


@override_settings(TIME_ZONE='America/Los_Angeles', USE_TZ=True)
class DashboardRedisCacheTests(TransactionTestCase):
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=dt_timezone.utc)

    def setUp(self) -> None:
        self.redis = get_redis_client()
        self.marker = 'pr18611-unrelated-marker'
        self.redis.set(self.marker, 'keep-me')
        self.addCleanup(self.redis.delete, self.marker)
        self.org = Organization.default()
        self.root = Organization.root()

    def _write_stats(self, when, tzname: str, org) -> str:
        with timezone.override(ZoneInfo(tzname)), patch(
            'django.utils.timezone.now', return_value=when
        ):
            stats = OrgResourceStatisticsCache(org)
            stats.refresh()
            return stats.key

    def test_session_create_and_end_do_not_scan_redis(self) -> None:
        written = []
        for day in range(3):
            when = self.now - timedelta(days=day)
            for tzname in ('Asia/Shanghai', 'America/Los_Angeles'):
                written.append(self._write_stats(when, tzname, self.org))
                written.append(self._write_stats(when, tzname, self.root))

        self.assertTrue(all(0 < _as_int(self.redis.ttl(key)) <= DATE_CACHE_TTL for key in written))

        session = Session(
            org_id=self.org.id,
            user='Redis User(redis-user)',
            user_id='redis-user',
            asset='redis-asset',
            asset_id='redis-asset',
            account='root',
            account_id='redis-account',
            date_start=self.now,
        )
        version_before = _as_int(self.redis.get(OrgResourceStatisticsCache(self.org)._version_key()))
        create_counts = _count_commands(self.redis, session.save)
        self.assertEqual(create_counts['SCAN'], 0)
        self.assertEqual(create_counts['FLUSHDB'], 0)
        version_after = _as_int(self.redis.get(OrgResourceStatisticsCache(self.org)._version_key()))
        self.assertGreater(version_after, version_before)

        def end_session():
            session.is_finished = True
            session.date_end = self.now
            session.save()

        end_counts = _count_commands(self.redis, end_session)
        self.assertEqual(end_counts['SCAN'], 0)
        self.assertEqual(end_counts['FLUSHDB'], 0)
        self.assertEqual(self.redis.get(self.marker), b'keep-me')

    def test_old_date_keys_are_reclaimable_across_day_boundary(self) -> None:
        first_key = self._write_stats(self.now, 'Asia/Shanghai', self.org)
        first_ttl = _as_int(self.redis.ttl(first_key))
        self.assertGreater(first_ttl, 0)
        self.assertLessEqual(first_ttl, DATE_CACHE_TTL)

        next_day = self.now + timedelta(days=1)
        second_key = self._write_stats(next_day, 'Asia/Shanghai', self.org)
        self.assertNotEqual(first_key, second_key)
        self.assertTrue(self.redis.exists(first_key))
        self.assertGreater(_as_int(self.redis.ttl(first_key)), 0)
        self.assertGreater(_as_int(self.redis.ttl(second_key)), 0)

        OrgResourceStatisticsCache(self.org).expire()
        with timezone.override(ZoneInfo('Asia/Shanghai')), patch(
            'django.utils.timezone.now', return_value=next_day
        ):
            current = OrgResourceStatisticsCache(self.org)
            self.assertNotEqual(current.key, second_key)
            current.refresh()
            self.assertGreater(_as_int(self.redis.ttl(current.key)), 0)
        self.assertGreater(_as_int(self.redis.ttl(first_key)), 0)
        self.assertEqual(self.redis.get(self.marker), b'keep-me')


class DashboardCacheCleanupTests(TestCase):
    def test_cleanup_does_not_flush_unrelated_keys(self) -> None:
        redis = get_redis_client()
        marker = 'pr18611-unrelated-marker'
        redis.set(marker, 'keep-me')
        self.addCleanup(redis.delete, marker)

        counts = _count_commands(redis, lambda: None)
        self.assertEqual(counts['FLUSHDB'], 0)

        org = Organization.default()
        cache_obj = OrgResourceStatisticsCache(org)
        cache_obj.refresh()
        written_key = cache_obj.key
        with self.captureOnCommitCallbacks(execute=True):
            cache_obj.expire()

        self.assertEqual(redis.get(marker), b'keep-me')
        self.assertGreater(_as_int(redis.ttl(written_key)), 0)
        self.assertNotEqual(OrgResourceStatisticsCache(org).key, written_key)
