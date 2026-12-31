from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.sessions.models import Session as DBSession
from django.core.cache import caches
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.test import APIRequestFactory, force_authenticate

from audits.api import UserSessionViewSet
from audits.const import LoginTypeChoices
from audits.models import UserSession
from audits.signal_handlers.login_log import create_user_session
from common.sessions import LOGIN_POLICY_KEY
from common.sessions.cache import SESSION_SCAN_BATCH_SIZE, SessionStore
from common.sessions.db import SessionStore as DBSessionStore
from orgs.utils import tmp_to_root_org
from users.models import User


class OnlineUserSessionTests(TestCase):
    def setUp(self):
        self.user = User(
            username='cas-session-test', name='CAS session test',
            email='cas-session-test@example.invalid',
        )
        User.objects.bulk_create([self.user])
        self.log = SimpleNamespace(
            type=LoginTypeChoices.web, ip='127.0.0.1', city='',
            backend='CAS', user_agent='test-browser', datetime=timezone.now(),
        )

    def request(self, key):
        class Session(dict):
            session_key = key
        return SimpleNamespace(session=Session())

    def test_repeated_cas_callbacks_reuse_one_online_session(self):
        requests = [self.request('same-browser') for _ in range(4)]
        for request in requests:
            create_user_session(request, self.user.id, self.log)

        session = UserSession.objects.get(user=self.user)
        self.assertEqual(session.key, 'same-browser')
        self.assertEqual(
            {request.session['user_session_id'] for request in requests},
            {str(session.id)},
        )

    def test_distinct_browsers_remain_separate(self):
        for key in ('browser-one', 'browser-two'):
            create_user_session(self.request(key), self.user.id, self.log)
        self.assertEqual(UserSession.objects.filter(user=self.user).count(), 2)

    def test_existing_duplicates_reuse_latest_record(self):
        for _ in range(3):
            UserSession.objects.create(
                user=self.user, key='same-browser', ip=self.log.ip,
                type=self.log.type, date_created=timezone.now(),
            )
        latest = UserSession.objects.first()
        request = self.request('same-browser')
        create_user_session(request, self.user.id, self.log)
        self.assertEqual(UserSession.objects.filter(user=self.user).count(), 1)
        self.assertEqual(request.session['user_session_id'], str(latest.id))

    def test_missing_session_key_does_not_create_placeholder(self):
        create_user_session(self.request(None), self.user.id, self.log)
        self.assertFalse(UserSession.objects.exists())

    def test_non_web_login_does_not_create_online_session(self):
        self.log.type = LoginTypeChoices.terminal
        create_user_session(self.request('client-session'), self.user.id, self.log)
        self.assertFalse(UserSession.objects.exists())

    @override_settings(SESSION_ENGINE='common.sessions.db')
    def test_database_session_page_decodes_only_returned_live_keys(self) -> None:
        now = timezone.now()
        keys = [uuid4().hex for _ in range(6)]
        UserSession.objects.bulk_create([
            UserSession(user=self.user, key=key, ip=self.log.ip, type=self.log.type, date_created=now) for key in keys
        ])
        store = DBSessionStore()
        policy = dict(
            duration=600, browser_close=False, renew=True, locked=False, authenticated_at=now.timestamp(),
            renewed_at=now.timestamp(), expires_at=now.timestamp() + 600, state_version=0, lock_password_failures=0,
        )
        payload = store.encode({'_auth_user_id': str(self.user.pk), LOGIN_POLICY_KEY: policy})
        DBSession.objects.bulk_create([
            DBSession(session_key=key, session_data=payload if i != 3 else store.encode({}),
                      expire_date=now + timedelta(seconds=-1 if i == 4 else 600))
            for i, key in enumerate(keys[:-1])
        ])
        route = UserSessionViewSet.as_view({'get': 'list'}, permission_classes=[IsAuthenticated])
        for params, count in (({}, 4), ({'is_active': 'true'}, 3)):
            request = APIRequestFactory().get('/', {'limit': 2, **params})
            request.session = self.request(keys[0]).session
            force_authenticate(request, self.user)
            with (
                self.subTest(params=params), tmp_to_root_org(), CaptureQueriesContext(connection) as queries,
                patch.object(DBSession, 'get_decoded', autospec=True, side_effect=DBSession.get_decoded) as decode,
                patch('audits.models.get_ip_city', return_value=''),
            ):
                response = route(request)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data['count'], count)
                self.assertEqual(decode.call_count, 4 if params else 2)
                if not params:
                    self.assertTrue(any('django_session' in q['sql'] and ' IN (SELECT ' in q['sql'] for q in queries))

    @override_settings(SESSION_ENGINE='common.sessions.cache')
    def test_online_device_page_reuses_policy_batches_for_filters_and_ordering(self) -> None:
        keys = [uuid4().hex for _ in range(6)]
        records = UserSession.objects.bulk_create([
            UserSession(user=self.user, key=key, ip=self.log.ip, type=self.log.type, date_created=self.log.datetime)
            for key in keys
        ])
        now = timezone.now().timestamp()
        policy = dict(
            duration=600, browser_close=False, renew=True, locked=False, authenticated_at=now,
            renewed_at=now, expires_at=now + 600, state_version=0, lock_password_failures=0,
        )
        # Three active sessions, one expired policy, one anonymous session,
        # and one stale database row with no corresponding cache entry.
        payloads = {
            SessionStore(key).cache_key: {'_auth_user_id': str(self.user.pk), LOGIN_POLICY_KEY: policy}
            for key in keys[:3]
        }
        payloads[SessionStore(keys[3]).cache_key] = {
            '_auth_user_id': str(self.user.pk), LOGIN_POLICY_KEY: dict(policy, expires_at=now - 1),
        }
        payloads[SessionStore(keys[4]).cache_key] = {}
        cache = caches[settings.SESSION_CACHE_ALIAS]
        cache.set_many(payloads)
        self.addCleanup(cache.delete_many, list(payloads))
        route = UserSessionViewSet.as_view({'get': 'list'}, permission_classes=[IsAuthenticated])
        for params, count, expected in (
            ({}, 5, None), ({'is_active': 'true'}, 3, True), ({'is_active': 'false'}, 2, False),
            ({'order': 'is_active'}, 5, False), ({'order': '-is_active,ip'}, 5, True),
            ({'filter_or': '[[{"ip":"127.0.0.1"},{"ip":"203.0.113.1"}]]'}, 5, None),
            ({'filter_or': r'[[{"is_\u0061ctive":"true"},{"ip":"203.0.113.1"}]]'}, 3, True),
        ):
            request = APIRequestFactory().get('/', {'limit': 2, **params})
            request.session = self.request(keys[0]).session
            force_authenticate(request, self.user)
            with (
                self.subTest(params=params), tmp_to_root_org(),
                patch('common.sessions.SESSION_POLICY_BATCH_SIZE', 2),
                patch.object(cache, 'iter_keys', create=True, return_value=iter([*payloads, *payloads])) as scan,
                patch.object(cache, 'get_many', wraps=cache.get_many) as read,
                patch('audits.models.get_ip_city', return_value=''),
            ):
                response = route(request)
                self.assertEqual(response.status_code, 200, response.data)
                scan.assert_called_once_with(f'{SessionStore.cache_key_prefix}*', itersize=SESSION_SCAN_BATCH_SIZE)
                batches = [2] if expected is None else [2, 2, 1]
                self.assertEqual([len(c.args[0]) for c in read.call_args_list], batches)
                self.assertEqual(response.data['count'], count)
                rows = response.data['results']
                self.assertEqual(len(rows), 2)
                for row in rows:
                    self.assertNotEqual(str(row['id']), str(records[-1].id))
                    self.assertEqual(row['is_active'], str(row['id']) in {str(r.id) for r in records[:3]})
                    if expected is not None:
                        self.assertEqual(row['is_active'], expected)
