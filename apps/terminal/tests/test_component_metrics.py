from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.permissions import IsAuthenticated
from rest_framework.test import APIRequestFactory, force_authenticate

from orgs.models import Organization
from orgs.utils import get_current_org, tmp_to_org, tmp_to_root_org
from terminal.api.component.terminal import TerminalViewSet
from terminal.const import TerminalType
from terminal.models import Session, Status, Terminal
from terminal.utils import ComponentsPrometheusMetricsUtil, TypedComponentsStatusMetricsUtil
from users.models import User


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class ComponentMetricsTests(TestCase):
    def setUp(self) -> None:
        self.enterContext(tmp_to_root_org())
        Terminal.objects.update(is_deleted=True)

    def test_component_page_and_filters_keep_heartbeat_separate_from_load(self) -> None:
        reader = User.objects.create(username='component-reader')
        active, stale, missing = Terminal.objects.bulk_create([
            Terminal(name='active', user=reader), Terminal(name='stale'), Terminal(name='missing'),
        ])
        Session.objects.bulk_create([
            Session(terminal=active, org_id=Organization.DEFAULT_ID),
            Session(terminal=active, org_id=str(uuid4())),
            Session(terminal=active, org_id=Organization.DEFAULT_ID, is_finished=True),
        ])
        Status(terminal=active, cpu_load=5, memory_used=20, session_online=7).save()
        Status(terminal=stale, cpu_load=10, memory_used=40).save_to_cache()
        missing.set_alive()
        route = TerminalViewSet.as_view({'get': 'list'}, permission_classes=[IsAuthenticated])

        def page(**params: str | int) -> dict[str, dict]:
            request = APIRequestFactory().get('/', params)
            force_authenticate(request, reader)
            response = route(request)
            self.assertEqual(response.status_code, 200, response.data)
            rows = response.data['results'] if 'limit' in params else response.data
            return {row['name']: row for row in rows}

        with CaptureQueriesContext(connection) as queries, patch.object(cache, 'get_many', wraps=cache.get_many) as lookup:
            rows = page(limit=10)
        self.assertEqual(len(queries), 3)
        lookup.assert_called_once()
        self.assertEqual(len(lookup.call_args.args[0]), 6)
        self.assertEqual(rows['active']['session_online'], 2)
        self.assertEqual(rows['active']['stat']['session_online'], 7)
        self.assertTrue(rows['active']['is_active'])
        self.assertTrue(rows['missing']['is_alive'])
        self.assertIsNone(rows['missing']['stat'])
        self.assertFalse(rows['stale']['is_alive'])
        self.assertEqual(set(page(load='offline', is_alive='true')), {'missing'})
        self.assertEqual(set(page(load='high', is_alive='false', limit=1)), {'stale'})
        self.assertEqual(set(page(load='normal', limit=1)), {'active'})

    def test_session_totals_span_orgs_but_node_metrics_use_reported_counts(self) -> None:
        active, stale, missing, deleted = Terminal.objects.bulk_create([
            Terminal(name='active'), Terminal(name='stale'), Terminal(name='missing'),
            Terminal(name='deleted', is_deleted=True),
        ])
        org = Organization.default()
        Session.objects.bulk_create([
            Session(terminal=active, org_id=org.id),
            Session(terminal=active, org_id=str(uuid4())),
            Session(terminal=active, org_id=org.id, is_finished=True),
            Session(terminal=deleted, org_id=org.id),
            Session(terminal=None, org_id=org.id),
        ])
        Status(terminal=active, cpu_load=5, memory_used=85, disk_used=80, session_online=9).save()
        Status(terminal=stale, cpu_load=7.62, memory_used=50).save_to_cache()
        missing.set_alive()
        with tmp_to_org(org):
            get_current_org()
            with (
                self.assertNumQueries(2),
                patch.object(cache, 'get_many', wraps=cache.get_many) as lookup,
            ):
                util = ComponentsPrometheusMetricsUtil()
                text = util.get_prometheus_metrics_text()
            self.assertEqual(get_current_org(), org)
        lookup.assert_called_once()
        self.assertEqual(len(lookup.call_args.args[0]), 6)
        self.assertEqual(util.metrics, [{
            'type': 'koko', 'total': 3, 'session_active': 2,
            'normal': ['active'], 'high': ['stale'], 'critical': [], 'offline': ['missing'],
        }])
        self.assertIn('jumpserver_components_session_active_total{component_type="koko"} 2', text)
        for key in ('session_online', 'session_active_count'):
            self.assertIn(f'jumpserver_components_{key}{{component_type="koko", component="active"}} 9', text)
        for name in ('stale', 'missing', 'deleted'):
            self.assertNotIn(f'component="{name}"', text)

    def test_missing_status_and_batched_snapshots(self) -> None:
        core, celery, node = Terminal.objects.bulk_create([
            Terminal(name='core', type=TerminalType.core),
            Terminal(name='celery', type=TerminalType.celery),
            Terminal(name='node'),
        ])
        Status(terminal=node, cpu_load=20.16, memory_used=30).save()
        with (
            patch('terminal.models.component.status.STATUS_BATCH_SIZE', 2),
            patch.object(cache, 'get_many', wraps=cache.get_many) as lookup,
            self.assertNumQueries(2),
        ):
            rows = TypedComponentsStatusMetricsUtil().get_metrics()
        self.assertEqual([len(call.args[0]) for call in lookup.call_args_list], [4, 2])
        self.assertEqual([row['type'] for row in rows], ['celery', 'core', 'koko'])
        self.assertEqual(rows[0]['normal'], [celery.name])
        self.assertEqual(rows[1]['normal'], [core.name])
        self.assertEqual(rows[2]['critical'], [node.name])
        snapshot = Status.get_terminal_latest_stats([node])[node.pk]
        self.assertEqual(snapshot.cpu_load, 20.2)
        self.assertTrue(snapshot.is_alive)
        self.assertIs(snapshot.terminal, node)
        single = node.last_stat
        if single is None:
            self.fail('Single status lookup returned no data')
        self.assertEqual(snapshot.cpu_load, single.cpu_load)

    def test_no_components_needs_no_session_or_status_lookup(self) -> None:
        with self.assertNumQueries(1), patch.object(cache, 'get_many') as lookup:
            self.assertEqual(TypedComponentsStatusMetricsUtil().get_metrics(), [])
        lookup.assert_not_called()
