from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class ReadOnlyMetadataTests(SimpleTestCase):
    def test_options_for_views_that_build_their_own_responses(self) -> None:
        factory = APIRequestFactory()
        user = Mock(
            pk='admin', is_authenticated=True, is_anonymous=False, is_valid=True,
            is_superuser=True, is_service_account=False,
        )
        user.has_perms.return_value = True
        with (
            patch('notifications.api.notifications.CustomMsgTemplateBase._registry', []),
            patch('terminal.api.component.status.TypedComponentsStatusMetricsUtil') as metrics,
        ):
            metrics.return_value.get_metrics.return_value = [{'type': 'core', 'total': 1}]
            for url in ('/api/v1/notifications/templates/', '/api/v1/terminal/components/metrics/'):
                with self.subTest(url=url):
                    view = resolve(url).func
                    request = factory.get(url, HTTP_ACCEPT='application/json')
                    force_authenticate(request, user=user)
                    self.assertEqual(view(request).status_code, 200)

                    request = factory.options(url, HTTP_ACCEPT='application/json')
                    force_authenticate(request, user=user)
                    response = view(request)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response['Allow'], 'GET, HEAD, OPTIONS')
                    self.assertIn('application/json', response.data['renders'])
                    self.assertNotIn('actions', response.data)
            metrics.assert_called_once()
