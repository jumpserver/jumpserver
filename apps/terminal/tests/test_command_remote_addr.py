import json
import uuid
from unittest.mock import patch

from django.conf import settings
from django.db import connection
from django.db.models.signals import post_save
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory

from audits.signal_handlers.other import on_audits_log_create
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
