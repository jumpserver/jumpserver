import types
import uuid
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings

from jumpserver import urls
from terminal.connect_methods import ConnectMethodUtil
from terminal.models import AppProvider, Applet, AppletHost, VirtualApp
from terminal.signal_handlers.applet import applet_host_change_pub_sub, notify_connect_methods_changed


class MultiNodeConnectMethodsTests(TestCase):
    def setUp(self) -> None:
        ConnectMethodUtil.refresh_methods()
        self.addCleanup(ConnectMethodUtil.refresh_methods)

    def test_applet_select_host_matches_str_cached_uuid(self) -> None:
        applet = Applet(name='demo-affinity')
        host_a = types.SimpleNamespace(id=uuid.uuid4(), name='host-a', tinker_version='v5.0.0', load='normal')
        host_b = types.SimpleNamespace(id=uuid.uuid4(), name='host-b', tinker_version='v5.0.0', load='normal')
        user = types.SimpleNamespace(id=uuid.uuid4())
        asset = types.SimpleNamespace(get_labels=lambda: _EmptyLabels())
        prefer_key = applet.host_prefer_key_tpl.format(user.id)
        cache.set(prefer_key, str(host_b.id), timeout=None)
        self.addCleanup(cache.delete, prefer_key)

        with (
            patch.object(applet, 'filter_available_hosts', return_value=[host_a, host_b]),
            patch('terminal.models.applet.applet.get_tinker_version_status', return_value='compatible'),
            patch.object(applet, '_select_by_load') as by_load,
        ):
            selected = applet.select_host(user, asset)

        self.assertIs(selected, host_b)
        by_load.assert_not_called()

    def test_connect_method_cache_hit_and_mutation_isolation(self) -> None:
        with (
            patch('terminal.connect_methods.AppletMethod.get_methods', return_value={}) as applet_methods,
            patch('terminal.connect_methods.VirtualAppMethod.get_methods', return_value={}),
        ):
            first = ConnectMethodUtil.get_protocols_connect_methods('windows')
            self.assertEqual(applet_methods.call_count, 1)
            # Mutate returned mapping and verify cache stays clean.
            first['ssh'].append({'value': 'mutated'})
            second = ConnectMethodUtil.get_protocols_connect_methods('windows')
            self.assertEqual(applet_methods.call_count, 1)
            self.assertNotIn({'value': 'mutated'}, second['ssh'])

            with override_settings(XPACK_LICENSE_IS_VALID=not settings.XPACK_LICENSE_IS_VALID):
                ConnectMethodUtil.get_protocols_connect_methods('windows')
                self.assertEqual(applet_methods.call_count, 2)

    def test_invalidation_signals_clear_local_and_publish_on_commit(self) -> None:
        with (
            patch.object(ConnectMethodUtil, 'refresh_methods') as refresh_mock,
            patch.object(applet_host_change_pub_sub, 'publish') as publish_mock,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                notify_connect_methods_changed()
                refresh_mock.assert_called_once_with()
                publish_mock.assert_not_called()
            publish_mock.assert_called_once_with(True)

        # Verify save/delete signals on AppletHost, Applet, AppProvider, and VirtualApp trigger notification.
        from django.db.models.signals import post_delete, post_save

        for model in (AppletHost, Applet, AppProvider, VirtualApp):
            with (
                self.subTest(model=model.__name__),
                patch('terminal.signal_handlers.applet.notify_connect_methods_changed') as notify_a,
                patch('terminal.signal_handlers.virtualapp.notify_connect_methods_changed') as notify_v,
            ):
                instance = model()
                post_save.send(sender=model, instance=instance, created=False)
                self.assertGreaterEqual(notify_a.call_count + notify_v.call_count, 1)
                notify_a.reset_mock()
                notify_v.reset_mock()
                post_delete.send(sender=model, instance=instance)
                self.assertGreaterEqual(notify_a.call_count + notify_v.call_count, 1)


class _EmptyLabels:
    def filter(self, **kwargs: object) -> '_EmptyLabels':
        return self

    def values_list(self, *args: object, **kwargs: object) -> list[str]:
        return []


class DeterministicDocVersionTests(SimpleTestCase):
    def test_doc_version_matches_version_and_edition(self) -> None:
        expected = f"{settings.VERSION}-{'ee' if settings.XPACK_ENABLED else 'ce'}"
        self.assertEqual(urls.DOC_VERSION, expected)
        self.assertEqual(urls.cache_kwargs['cache_kwargs']['key_prefix'], f'swagger-cache-{expected}')
