import json
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.conf import settings
from django.db import connection
from django.db.models import QuerySet
from django.db.models.signals import post_save
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory

from audits.signal_handlers.other import on_audits_log_create
from common.plugins.es import ES, ESClientV7, ESClientV8, QuerySet as ESQuerySet
from orgs.models import Organization
from orgs.utils import tmp_to_root_org
from terminal.api.session.command import CommandViewSet
from terminal.models import Command, CommandStorage, Session

SESSION_TABLE = 'terminal_session'


def count_session_queries(captured):
    return len([query['sql'] for query in captured if SESSION_TABLE in query['sql']])


class MergeCommandListRemoteAddrTests(TestCase):
    def setUp(self):
        self.org_id = Organization.DEFAULT_ID
        CommandStorage.objects.exclude(name='lil42-server').delete()
        CommandStorage.objects.create(name='lil42-server', type='server', is_default=True)
        self.session = Session.objects.create(
            user='tester', asset='test-asset', account='test-account',
            org_id=self.org_id, remote_addr='10.0.0.9',
        )

    def create_commands(self, count, session_id=None):
        session_id = session_id or str(self.session.id)
        commands = [
            Command(
                user='tester', asset='test-asset', account='test-account',
                input='command-%d' % index, output='', session=session_id,
                timestamp=1793865600 + index, org_id=self.org_id,
            )
            for index in range(count)
        ]
        Command.objects.bulk_create(commands)

    def list_commands(self, session_id=None, **params):
        view = CommandViewSet()
        view.action_map = {'get': 'list'}
        view.format_kwarg = None
        query = {'session_id': session_id or str(self.session.id)}
        query.update(params)
        request = APIRequestFactory().get('/', query)
        view.request = view.initialize_request(request)
        view.args, view.kwargs = (), {}
        return view.list(view.request)

    @staticmethod
    def results_of(response):
        data = response.data
        if isinstance(data, dict):
            return data['results']
        return data

    def test_bulk_command_syslog_loads_session_addresses_once(self) -> None:
        sid = str(self.session.id)
        commands = [
            Command(session=session, timestamp=1793865600, org_id=self.org_id)
            for session in (sid, sid, 'invalid', str(uuid.uuid4()), sid)
        ]
        commands[-1].org_id = Organization.SYSTEM_ID
        # The receiver is normally connected at startup, before override_settings.
        if not settings.SYSLOG_ENABLE:
            post_save.connect(on_audits_log_create, sender=Command)
            self.addCleanup(post_save.disconnect, on_audits_log_create, sender=Command)
        with (
            tmp_to_root_org(), self.settings(SYSLOG_ENABLE=True),
            patch('audits.signal_handlers.other.sys_logger.info') as log,
            CaptureQueriesContext(connection) as captured,
        ):
            Command.objects.bulk_create(commands)
        self.assertEqual(count_session_queries(captured.captured_queries), 1)
        addresses = [json.loads(call.args[0].split(' - ', 1)[1])['remote_addr'] for call in log.call_args_list]
        self.assertEqual(addresses, ['10.0.0.9', '10.0.0.9', '', '', ''])

    def test_paginated_merge_list_preloads_remote_addr(self):
        self.create_commands(20)
        with CaptureQueriesContext(connection) as captured:
            response = self.list_commands(limit=50)
        results = self.results_of(response)
        self.assertEqual(len(results), 20)
        self.assertEqual({item['remote_addr'] for item in results}, {'10.0.0.9'})
        self.assertEqual(count_session_queries(captured.captured_queries), 1)

    def test_single_store_reads_only_requested_rows_in_both_directions(self) -> None:
        self.create_commands(123)
        CommandStorage.objects.create(name='empty', type='null')
        for order in ('timestamp', '-timestamp'):
            expected = list(Command.objects.order_by(order, 'pk').values_list('input', flat=True))
            for offset in (0, 51, 120, 123, 200):
                with self.subTest(order=order, offset=offset), patch.object(Command, 'from_db', wraps=Command.from_db) as load:
                    response = self.list_commands(limit=10, offset=offset, order=order)
                    self.assertEqual(response.data['count'], len(expected))
                    rows = self.results_of(response)
                    self.assertEqual([row['input'] for row in rows], expected[offset:offset + 10])
                    self.assertEqual(load.call_count, len(rows))

    def test_stable_timestamp_ties_across_stores_and_invalid_storage(self) -> None:
        self.create_commands(30)
        Command.objects.update(timestamp=1793865600)
        CommandStorage.objects.create(name='second', type='null')
        CommandStorage.objects.create(name='invalid', type='null')
        ordered = list(Command.objects.order_by('pk').values_list('pk', flat=True))
        stores = [ordered[::2], ordered[1::2]]
        names = list(CommandStorage.objects.exclude(name='invalid').order_by('pk').values_list('name', flat=True))

        def source(storage: CommandStorage) -> QuerySet[Command]:
            return Command.objects.filter(pk__in=stores[names.index(storage.name)])

        with (
            patch.object(CommandStorage, 'is_valid', autospec=True, side_effect=lambda s: s.name != 'invalid'),
            patch.object(CommandStorage, 'get_command_queryset', autospec=True, side_effect=source),
        ):
            for order in ('timestamp', '-timestamp'):
                ids = []
                for offset in range(0, 30, 7):
                    response = self.list_commands(limit=7, offset=offset, order=order)
                    self.assertEqual(response.data['count'], 30)
                    ids.extend(str(row['id']) for row in self.results_of(response))
                self.assertEqual(ids, [str(pk) for group in stores for pk in group])

    def test_es_session_pages_keep_the_same_replica_preference(self) -> None:
        store = Mock(spec=ES)
        store.query_index = 'test-commands'
        store.es = Mock()
        store.es.search.return_value = {'hits': {'hits': []}}
        sid = str(self.session.pk)
        for offset in (0, 50):
            ES._filter(store, {'session': sid}, from_=offset, size=50, sort='timestamp:desc,_doc:asc')
            self.assertEqual(store.es.search.call_args.kwargs['preference'], f'jms-session-{sid}')
        ES._filter(store, {}, size=50)
        self.assertNotIn('preference', store.es.search.call_args.kwargs)

    def test_merge_respects_es_window_and_uses_time_before_relevance(self) -> None:
        self.create_commands(12)
        CommandStorage.objects.create(name='es', type='null')
        sid = str(self.session.id)
        docs = [
            dict(session=sid, timestamp=1793865600 + n, input=f'es-{n}', org_id=self.org_id)
            for n in (13, 12, -1, -2)
        ]
        for client, sort in (
            (ESClientV7, 'timestamp:desc,_doc:asc'),
            (ESClientV8, [{'timestamp': {'order': 'desc'}}, {'_doc': {'order': 'asc'}}]),
        ):
            store = SimpleNamespace(
                client=client, count=Mock(return_value=len(docs)),
                filter=Mock(side_effect=lambda query, from_, size, sort: docs[from_:from_ + size]),
            )
            es = ESQuerySet(store)
            es.model = Command
            with (
                self.subTest(client=client), patch.object(ESQuerySet, 'max_result_window', 3),
                patch.object(CommandStorage, 'get_command_queryset', side_effect=[Command.objects.all(), es] * 2),
                patch.object(Command, 'from_db', wraps=Command.from_db) as load,
            ):
                first = self.list_commands(limit=2)
                self.assertEqual(first.data['count'], 15)
                self.assertEqual([row['input'] for row in self.results_of(first)], ['es-13', 'es-12'])
                self.assertEqual(load.call_count, 2)
                self.assertEqual(store.filter.call_args.kwargs, {'from_': 0, 'size': 2, 'sort': sort})
                self.assertEqual(store.count.call_args.kwargs['session'], sid)
                load.reset_mock()
                last = self.list_commands(limit=5, offset=13)
                self.assertEqual([row['input'] for row in self.results_of(last)], ['command-0', 'es--1'])
                self.assertEqual(load.call_count, 2)
                self.assertEqual(store.filter.call_args.kwargs, {'from_': 1, 'size': 2, 'sort': sort})
                self.assertEqual(store.count.call_count, 2)

    def test_unpaginated_merge_list_preloads_remote_addr(self):
        self.create_commands(20)
        with CaptureQueriesContext(connection) as captured:
            response = self.list_commands()
        results = self.results_of(response)
        self.assertEqual(len(results), 20)
        self.assertEqual({item['remote_addr'] for item in results}, {'10.0.0.9'})
        self.assertEqual(count_session_queries(captured.captured_queries), 1)

    def test_session_queries_do_not_grow_with_command_count(self):
        counts = []
        for total in (5, 20, 60):
            Command.objects.all().delete()
            self.create_commands(total)
            with CaptureQueriesContext(connection) as captured:
                response = self.list_commands(limit=100)
            self.assertEqual(len(self.results_of(response)), total)
            counts.append(count_session_queries(captured.captured_queries))
        self.assertEqual(counts, [1, 1, 1])

    def test_commands_of_unknown_session_get_empty_remote_addr(self):
        orphan_session_id = str(uuid.uuid4())
        self.create_commands(3, session_id=orphan_session_id)
        with CaptureQueriesContext(connection) as captured:
            response = self.list_commands(session_id=orphan_session_id, limit=50)
        results = self.results_of(response)
        self.assertEqual(len(results), 3)
        self.assertEqual({item['remote_addr'] for item in results}, {''})
        self.assertEqual(count_session_queries(captured.captured_queries), 1)
