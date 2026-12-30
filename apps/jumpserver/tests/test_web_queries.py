from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth.models import AnonymousUser
from django.db import OperationalError
from django.test import SimpleTestCase, override_settings
from django.urls import resolve

from jumpserver.api.health import HealthCheckView
from orgs.models import Organization
from orgs.utils import get_org_from_request


@override_settings(XPACK_ENABLED=True)
class OrganizationLookupTests(SimpleTestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(Organization, 'orgs_mapping', None))
        self.load = self.enterContext(patch('orgs.models.Organization.objects.all'))
        self.default = Organization(id=Organization.DEFAULT_ID, name='DEFAULT')
        self.load.return_value = [self.default]
        self.request = SimpleNamespace(GET={}, META={}, COOKIES={}, session={}, user=AnonymousUser())

    def test_missing_org_reuses_mapping_until_invalidated(self) -> None:
        self.assertIs(get_org_from_request(self.request), self.default)
        self.assertIs(get_org_from_request(self.request), self.default)
        self.load.assert_called_once_with()

        named = Organization(name='None')
        self.load.return_value = [self.default, named]
        Organization.expire_orgs_mapping()
        self.assertIs(get_org_from_request(self.request), named)
        self.assertIs(Organization.get_instance('None'), named)
        self.assertEqual(self.load.call_count, 2)

    def test_missing_org_preserves_user_fallback(self) -> None:
        user = Mock(is_authenticated=True)
        first = Organization(name='First')
        user.orgs.exclude.return_value.first.return_value = first
        self.request.user = user
        self.assertIs(get_org_from_request(self.request), first)
        user.orgs.exclude.assert_called_once_with(id=Organization.SYSTEM_ID)
        self.load.assert_called_once_with()

    def test_literal_none_is_an_explicit_name(self) -> None:
        self.assertIs(Organization.get_instance(None, default=self.default), self.default)
        named = Organization(name='None')
        self.load.return_value = [self.default, named]
        self.assertIs(Organization.get_instance('None'), named)
        self.assertEqual(self.load.call_count, 2)

    def test_explicit_org_miss_refreshes_before_invalidation_arrives(self) -> None:
        self.assertIsNone(Organization.get_instance(None))
        org_id = uuid4()
        named = Organization(id=str(org_id), name='New')
        self.load.return_value = [self.default, named]
        self.assertIs(Organization.get_instance(org_id), named)
        self.assertIs(Organization.get_instance(str(org_id)), named)
        self.assertIs(Organization.get_instance('New'), named)
        self.assertEqual(self.load.call_count, 2)

    def test_request_without_session_or_user_falls_back_to_default(self) -> None:
        bare_request = SimpleNamespace(GET={}, META={}, COOKIES={})
        self.assertIs(get_org_from_request(bare_request), self.default)


class RequestTransactionTests(SimpleTestCase):
    def test_probes_and_open_settings_skip_request_transactions(self) -> None:
        for path in (
            '/api/health/',
            '/api/v1/health/',
            '/api/v1/settings/public/open/',
            '/api/v1/settings/client/compatibility/',
            '/api/v1/settings/client/versions/',
        ):
            with self.subTest(path=path):
                self.assertEqual(getattr(resolve(path).func, '_non_atomic_requests', set()), {'default'})

    def test_related_views_keep_request_transactions(self) -> None:
        for path in ('/api/v1/settings/public/', '/api/v1/settings/server-info/', '/api/v1/prometheus/metrics/'):
            with self.subTest(path=path):
                self.assertNotIn('default', getattr(resolve(path).func, '_non_atomic_requests', set()))


class HealthQueryTests(SimpleTestCase):
    def test_db_status_uses_existence_check(self) -> None:
        with patch('jumpserver.api.health.User.objects.exists') as query:
            for exists in (True, False):
                query.return_value = exists
                ok, elapsed = HealthCheckView.get_db_status()
                self.assertIs(ok, exists)
                self.assertIsInstance(elapsed, float)
            self.assertEqual(query.call_count, 2)

    def test_db_error_is_unhealthy(self) -> None:
        with patch('jumpserver.api.health.User.objects.exists', side_effect=OperationalError):
            ok, elapsed = HealthCheckView.get_db_status()
        self.assertFalse(ok)
        self.assertIsInstance(elapsed, float)
