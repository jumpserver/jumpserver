import threading
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.db import close_old_connections, connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from common.utils.connection import get_redis_client
from orgs.caches import DATE_CACHE_TTL, OrgResourceStatisticsCache
from orgs.models import Organization
from rbac.models import Role
from terminal.models import Session
from users.models import User


def _as_int(value) -> int:
    if isinstance(value, bytes):
        value = value.decode()
    if isinstance(value, str):
        return int(value)
    if isinstance(value, int):
        return value
    return 0


SESSION_CACHE_FIELDS = (
    'total_count_online_users',
    'total_count_online_sessions',
    'total_count_today_active_assets',
    'total_count_today_failed_sessions',
)


def _count_sql(queries: list) -> int:
    return sum(1 for query in queries if 'COUNT(' in query['sql'].upper())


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
        # TransactionTestCase flushes rows but not the process-local org mapping.
        Organization.expire_orgs_mapping()
        self.org = Organization.default()
        Organization.system()
        Role.create_builtin_roles()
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
        self.assertEqual(version_after, version_before)
        for key in written:
            self.assertTrue(self.redis.hexists(key, 'assets_amount'))
            for field in SESSION_CACHE_FIELDS:
                self.assertFalse(self.redis.hexists(key, field))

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

    def test_session_end_does_not_recompute_assets_amount(self) -> None:
        admin = User.objects.create_superuser(
            username='redis-count-admin',
            email='redis-count-admin@example.test',
        )
        session = Session.objects.create(
            org_id=self.org.id,
            user='Count User(count-user)',
            user_id='count-user',
            asset='count-asset',
            asset_id='count-asset',
            account='root',
            account_id='count-account',
            date_start=self.now,
        )
        OrgResourceStatisticsCache(self.org).expire()
        OrgResourceStatisticsCache(self.root).expire()

        client = APIClient()
        client.force_authenticate(admin)
        client.credentials(HTTP_X_JMS_ORG=str(self.org.id))
        warm = client.get('/api/v1/index/', {'all': '1'})
        self.assertEqual(warm.status_code, 200, warm.content)

        session.is_finished = True
        session.date_end = self.now
        session.save()

        with CaptureQueriesContext(connection) as captured:
            assets_amount = OrgResourceStatisticsCache(self.org).assets_amount
        self.assertEqual(assets_amount, warm.json().get('total_count_assets'))
        self.assertEqual(_count_sql(captured.captured_queries), 0)
        self.assertEqual(self.redis.get(self.marker), b'keep-me')

    def test_session_end_during_rebuild_returns_200_and_sets_ttl(self) -> None:
        previous_atomic = connections['default'].settings_dict['ATOMIC_REQUESTS']
        connections['default'].settings_dict['ATOMIC_REQUESTS'] = False
        self.addCleanup(
            connections['default'].settings_dict.__setitem__,
            'ATOMIC_REQUESTS',
            previous_atomic,
        )
        admin = User.objects.create_superuser(
            username='redis-race-admin',
            email='redis-race-admin@example.test',
        )
        session = Session.objects.create(
            org_id=self.org.id,
            user='Race User(race-user)',
            user_id='race-user',
            asset='race-asset',
            asset_id='race-asset',
            account='root',
            account_id='race-account',
            date_start=self.now,
        )
        OrgResourceStatisticsCache(self.org).expire()
        OrgResourceStatisticsCache(self.root).expire()

        cache_obj = OrgResourceStatisticsCache(self.org)
        redis = cache_obj.redis
        written_keys: list[str] = []
        fired = {'done': False}
        thread_error: list[BaseException] = []
        original_hset = redis.hset
        original_pipeline = redis.pipeline

        def end_session_in_thread() -> None:
            def worker() -> None:
                try:
                    close_old_connections()
                    live = Session.objects.get(id=session.id)
                    live.is_finished = True
                    live.date_end = self.now
                    live.save()
                except BaseException as exc:  # noqa: BLE001
                    thread_error.append(exc)
                finally:
                    close_old_connections()

            thread = threading.Thread(target=worker)
            thread.start()
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())
            if thread_error:
                raise thread_error[0]

        def maybe_fire(key) -> None:
            decoded = key.decode() if isinstance(key, bytes) else str(key)
            if (
                'OrgResourceStatisticsCache' in decoded
                and str(self.org.id) in decoded
                and not fired['done']
            ):
                fired['done'] = True
                written_keys.append(decoded)
                end_session_in_thread()

        def wrapped_hset(name, *args, **kwargs):
            result = original_hset(name, *args, **kwargs)
            maybe_fire(name)
            return result

        def wrapped_pipeline(*args, **kwargs):
            pipe = original_pipeline(*args, **kwargs)
            original_execute = pipe.execute

            def execute(*execute_args, **execute_kwargs):
                # Pipeline.execute() resets command_stack before returning.
                commands = list(getattr(pipe, 'command_stack', []))
                result = original_execute(*execute_args, **execute_kwargs)
                for command in commands:
                    cmd_args = command[0] if isinstance(command, tuple) else command
                    if not cmd_args:
                        continue
                    cmd_name = cmd_args[0].decode() if isinstance(cmd_args[0], bytes) else str(cmd_args[0])
                    if cmd_name.upper() == 'HSET' and len(cmd_args) > 1:
                        maybe_fire(cmd_args[1])
                return result

            pipe.execute = execute
            return pipe

        redis.hset = wrapped_hset
        redis.pipeline = wrapped_pipeline
        client = APIClient()
        client.raise_request_exception = False
        client.force_authenticate(admin)
        client.credentials(HTTP_X_JMS_ORG=str(self.org.id))
        try:
            response = client.get('/api/v1/index/', {'total_count_online_sessions': '1'})
        finally:
            redis.hset = original_hset
            redis.pipeline = original_pipeline

        self.assertTrue(fired['done'])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(written_keys)
        old_key = written_keys[0]
        self.assertGreater(_as_int(redis.ttl(old_key)), 0)
        self.assertLessEqual(_as_int(redis.ttl(old_key)), DATE_CACHE_TTL)

        next_response = client.get('/api/v1/index/', {'total_count_online_sessions': '1'})
        self.assertEqual(next_response.status_code, 200, next_response.content)
        self.assertEqual(next_response.json().get('total_count_online_sessions'), 0)
        self.assertEqual(self.redis.get(self.marker), b'keep-me')

    def _index_members(self, org) -> list[str]:
        cache_obj = OrgResourceStatisticsCache(org)
        members = cache_obj._read_index()
        return members

    def test_concurrent_timezone_rebuilds_keep_both_index_keys(self) -> None:
        previous_atomic = connections['default'].settings_dict['ATOMIC_REQUESTS']
        connections['default'].settings_dict['ATOMIC_REQUESTS'] = False
        self.addCleanup(
            connections['default'].settings_dict.__setitem__,
            'ATOMIC_REQUESTS',
            previous_atomic,
        )
        admin = User.objects.create_superuser(
            username='redis-index-admin',
            email='redis-index-admin@example.test',
        )
        session = Session.objects.create(
            org_id=self.org.id,
            user='Index User(index-user)',
            user_id='index-user',
            asset='index-asset',
            asset_id='index-asset',
            account='root',
            account_id='index-account',
            date_start=self.now,
        )
        OrgResourceStatisticsCache(self.org).expire()
        OrgResourceStatisticsCache(self.root).expire()
        self.redis.delete(OrgResourceStatisticsCache(self.org)._keys_index())
        self.redis.delete(OrgResourceStatisticsCache(self.root)._keys_index())

        la_paused = threading.Event()
        shanghai_done = threading.Event()
        paused = {'done': False}
        original_save = OrgResourceStatisticsCache.save_data_to_db

        def hooked_save(self, data: dict) -> None:
            tz = timezone.get_current_timezone()
            tzname = getattr(tz, 'key', None) or getattr(tz, 'zone', None) or str(tz)
            if 'Los_Angeles' in str(tzname) and not paused['done']:
                paused['done'] = True
                la_paused.set()
                shanghai_done.wait(timeout=30)
            original_save(self, data)

        def client_for(tzname: str) -> APIClient:
            client = APIClient()
            client.force_authenticate(admin)
            client.credentials(
                HTTP_X_JMS_ORG=str(self.org.id),
                HTTP_X_TZ=tzname,
            )
            return client

        results: dict[str, int] = {}
        errors: list[BaseException] = []

        def run_request(tzname: str) -> None:
            try:
                close_old_connections()
                with patch('django.utils.timezone.now', return_value=self.now):
                    response = client_for(tzname).get(
                        '/api/v1/index/', {'total_count_online_sessions': '1'}
                    )
                results[tzname] = response.status_code
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json().get('total_count_online_sessions'), 1)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                close_old_connections()

        with patch.object(OrgResourceStatisticsCache, 'save_data_to_db', hooked_save):
            try:
                la_thread = threading.Thread(
                    target=run_request, args=('America/Los_Angeles',)
                )
                la_thread.start()
                self.assertTrue(la_paused.wait(timeout=30))
                shanghai_thread = threading.Thread(
                    target=run_request, args=('Asia/Shanghai',)
                )
                shanghai_thread.start()
                shanghai_thread.join(timeout=30)
                shanghai_done.set()
                la_thread.join(timeout=30)
            finally:
                shanghai_done.set()

        self.assertEqual(errors, [])
        self.assertEqual(results.get('America/Los_Angeles'), 200)
        self.assertEqual(results.get('Asia/Shanghai'), 200)

        with timezone.override(ZoneInfo('America/Los_Angeles')), patch(
            'django.utils.timezone.now', return_value=self.now
        ):
            la_key = OrgResourceStatisticsCache(self.org).key
        with timezone.override(ZoneInfo('Asia/Shanghai')), patch(
            'django.utils.timezone.now', return_value=self.now
        ):
            sh_key = OrgResourceStatisticsCache(self.org).key
        members = self._index_members(self.org)
        self.assertTrue(self.redis.exists(la_key))
        self.assertTrue(self.redis.exists(sh_key))
        self.assertIn(la_key, members)
        self.assertIn(sh_key, members)

        with timezone.override(ZoneInfo('America/Los_Angeles')):
            session.is_finished = True
            session.date_end = self.now
            session.save()

        with patch('django.utils.timezone.now', return_value=self.now):
            la_after = client_for('America/Los_Angeles').get(
                '/api/v1/index/', {'total_count_online_sessions': '1'}
            )
            sh_after = client_for('Asia/Shanghai').get(
                '/api/v1/index/', {'total_count_online_sessions': '1'}
            )
        self.assertEqual(la_after.status_code, 200, la_after.content)
        self.assertEqual(sh_after.status_code, 200, sh_after.content)
        self.assertEqual(la_after.json().get('total_count_online_sessions'), 0)
        self.assertEqual(sh_after.json().get('total_count_online_sessions'), 0)
        self.assertEqual(self.redis.get(self.marker), b'keep-me')

    def test_expired_index_members_do_not_accumulate(self) -> None:
        OrgResourceStatisticsCache(self.org).expire()
        OrgResourceStatisticsCache(self.root).expire()
        self.redis.delete(OrgResourceStatisticsCache(self.org)._keys_index())
        self.redis.delete(OrgResourceStatisticsCache(self.root)._keys_index())

        written: list[str] = []
        for day in range(5):
            when = self.now - timedelta(days=day)
            written.append(self._write_stats(when, 'Asia/Shanghai', self.org))
            written.append(self._write_stats(when, 'Asia/Shanghai', self.root))

        live_keys = written[:4]
        for key in written[4:]:
            self.redis.delete(key)

        session = Session(
            org_id=self.org.id,
            user='Index Expire(index-expire)',
            user_id='index-expire',
            asset='index-expire-asset',
            asset_id='index-expire-asset',
            account='root',
            account_id='index-expire-account',
            date_start=self.now,
        )
        counts = _count_commands(self.redis, session.save)
        self.assertEqual(counts['SCAN'], 0)
        self.assertEqual(counts['FLUSHDB'], 0)
        # Two live hashes per organization, plus the current and legacy keys.
        self.assertLessEqual(counts['HDEL'], 8)

        org_members = self._index_members(self.org)
        root_members = self._index_members(self.root)
        self.assertEqual(sorted(org_members), sorted(key for key in live_keys if str(self.org.id) in key))
        self.assertEqual(sorted(root_members), sorted(key for key in live_keys if str(self.root.id) in key))
        for key in written[4:]:
            self.assertNotIn(key, org_members)
            self.assertNotIn(key, root_members)
        self.assertGreater(_as_int(self.redis.ttl(OrgResourceStatisticsCache(self.org)._keys_index())), 0)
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
