import json
from copy import deepcopy
from datetime import timedelta
from unittest.mock import MagicMock, call, patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone, translation
from django.utils.dateparse import parse_datetime
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory, force_authenticate

from audits.api import TicketAuditViewSet
from audits.backends.db import OperateLogStore
from audits.backends.es import OperateLogStore as ESOperateLogStore
from audits.const import ActorTypeChoices
from audits.filters import (
    FTPLogFilterSet, JobLogFilterSet, OperateLogFilterSet, PasswordChangeLogFilterSet,
)
from audits.handler import OperatorLogHandler
from audits.models import JobLog, OperateLog
from audits.serializers import (
    JobLogSerializer, OperateLogActionDetailSerializer, OperateLogFullSerializer,
    OperateLogSerializer, OperateLogSyslogSerializer,
)
from audits.signal_handlers.operate_log import (
    MODELS_NEED_RECORD, on_django_start_set_operate_log_monitor_models,
    on_m2m_changed, signal_of_operate_log_whether_continue,
)
from audits.tasks import batch_delete, clean_celery_tasks_period, delete_expired_commands_by_day
from common.plugins.es import ESClientV7, NotFoundError7
from ops.api.job import JobExecutionViewSet
from ops.models import CeleryTaskExecution, Job
from orgs.models import Organization
from orgs.utils import tmp_to_org
from tickets.models import Ticket
from users.models import User


class JobLogCreatorTestCase(TestCase):
    @override_settings(SECURITY_COMMAND_EXECUTION=True)
    def test_create_execution_api_records_the_authenticated_user(self) -> None:
        with tmp_to_org(Organization.default()):
            runner = User.objects.create(username='api-runner', name='API runner')
            job = Job.objects.create(name='API job', creator=runner)
            request = APIRequestFactory().post('/', {'job': str(job.pk)}, format='json')
            force_authenticate(request, user=runner)
            view = JobExecutionViewSet.as_view({'post': 'create'}, permission_classes=[], throttle_classes=[])
            response = view(request)
            self.assertEqual(response.status_code, 201)
            execution = JobLog.objects.get(pk=response.data['task_id'])
            self.assertEqual(execution.creator_display, str(runner))
            self.assertEqual(execution.creator, runner)

    def test_execution_keeps_the_creator_display_used_at_run_time(self) -> None:
        with tmp_to_org(Organization.default()):
            owner = User.objects.create(username='job-owner', name='Job owner')
            runner = User.objects.create(username='job-runner', name='Job runner')
            job = Job.objects.create(name='Audit job', creator=owner)
            scheduled = job.create_execution()
            self.assertEqual(scheduled.creator_display, str(owner))
            execution = job.create_execution(creator=runner)
            data = JobLogSerializer(JobLog.objects.get(pk=execution.pk)).data
            original_display = str(runner)
            self.assertEqual(data['creator_name'], 'Job runner(job-runner)')
            self.assertEqual(data['creator_id'], str(runner.pk))

            runner.username = 'renamed-runner'
            runner.name = 'Renamed runner'
            runner.save()
            execution.refresh_from_db()
            execution.save()
            self.assertEqual(JobLog.objects.get(pk=execution.pk).creator_name, original_display)
            runner.delete()
            User.objects.create(username='job-runner', name='New user')
            matching = JobLogFilterSet({'creator__name': 'job-runner'}, queryset=JobLog.objects.all()).qs
            data = JobLogSerializer(matching.get()).data
            self.assertEqual(data['id'], str(execution.pk))
            self.assertEqual(data['creator_name'], original_display)
            self.assertIsNone(data['creator_id'])
            self.assertEqual(JobLogFilterSet({'creator__name': 'Job runner'}).qs.get().pk, execution.pk)

    def test_long_creator_display_preserves_both_name_and_username(self) -> None:
        with tmp_to_org(Organization.default()):
            runner = User.objects.create(username='u' * 128, name='n' * 128)
            job = Job.objects.create(name='Long creator', creator=runner)
            execution = job.create_execution()
            self.assertEqual(JobLog.objects.get(pk=execution.pk).creator_display, str(runner))


class OperateLogRedactionTestCase(SimpleTestCase):
    def setUp(self):
        self.handler = object.__new__(OperatorLogHandler)

    def test_historical_cloud_credentials_are_masked_in_detail_and_exports(self):
        before = "{'region': 'shanghai', 'password': 'example-before'}"
        after = '{"enabled": true, "profiles": [{"client_secret": "example-after"}]}'
        for resource, field, sep in (
            ('Cloud account', 'Attrs', OperateLogStore.OLD_SEP),
            ('Cloud Account', 'Properties', OperateLogStore.SEP),
        ):
            with self.subTest(resource=resource):
                raw = {field: before + sep + after, 'Name': 'cloud' + sep + 'demo'}
                log = OperateLog(resource_type=resource, diff=raw.copy())
                detail = OperateLogActionDetailSerializer(log).data['diff']
                self.assertEqual(OperateLogSyslogSerializer.get_diff(log), detail)
                export_field = OperateLogFullSerializer().fields['diff']
                exported = export_field.to_representation(export_field.get_attribute(log))
                export_field._row = {'resource_type': resource}
                self.assertEqual(export_field.to_file_representation(exported), detail)
                for output in (str(detail), str(exported)):
                    self.assertNotIn('example-', output)
                    self.assertIn('shanghai', output)
                    self.assertEqual(output.count('******'), 2)
                self.assertEqual(log.diff, raw)

    def test_unreadable_cloud_attributes_are_hidden(self):
        log = OperateLog(resource_type='Cloud Account', diff={'Properties': "\0{'password': 'truncated"})
        self.assertEqual(OperateLogStore.get_display_diff(log), {'Properties': OperateLogStore.SEP + '******'})

    def test_masks_nested_dicts_without_changing_source_data(self):
        before = {'Attrs': {'name': 'attrs', 'value': {
            'access_key_secret': 'old-cloud-secret',
            'credentials': {'Client_Secret': 'old-client-secret'},
            'region': 'ap-shanghai',
            'enabled': False,
            'secret_type': 'password',
            'secret_strategy': 'custom',
            'password_rules': {'length': 16},
        }}}
        after = deepcopy(before)
        after['Attrs']['value']['access_key_secret'] = 'new-cloud-secret'
        after['Attrs']['value']['credentials']['Client_Secret'] = 'new-client-secret'
        original = deepcopy((before, after))

        masked_before, masked_after = self.handler.data_processing(before, after)

        expected = {'Attrs': {
            'access_key_secret': '******',
            'credentials': {'Client_Secret': '******'},
            'region': 'ap-shanghai',
            'enabled': False,
            'secret_type': 'password',
            'secret_strategy': 'custom',
            'password_rules': {'length': 16},
        }}
        self.assertEqual(masked_before, expected)
        self.assertEqual(masked_after, expected)
        self.assertEqual((before, after), original)

    def test_masks_nested_lists_before_serialization(self):
        values = [
            {'password': 'list-password', 'ports': [22, 443]},
            [{'token': 'nested-token', 'enabled': True}],
        ]
        expected = [
            {'password': '******', 'ports': [22, 443]},
            [{'token': '******', 'enabled': True}],
        ]
        for container in (list, tuple):
            for prefix in ([], ['primary']):
                with self.subTest(container=container, prefix=prefix):
                    data = {'Attrs': {'name': 'attrs', 'value': container(prefix + values)}}
                    original = deepcopy(data)

                    before, after = self.handler.data_processing(data, data)

                    self.assertEqual(json.loads(before['Attrs']), prefix + expected)
                    self.assertEqual(json.loads(after['Attrs']), prefix + expected)
                    self.assertEqual(data, original)

    def test_masks_lists_inside_dicts(self):
        data = {'Attrs': {'name': 'attrs', 'value': {
            'regions': ['ap-shanghai'],
            'accounts': [{'credentials': [{'private_key': 'nested-private-key'}]}],
        }}}
        original = deepcopy(data)

        before, after = self.handler.data_processing(None, data)

        self.assertIsNone(before)
        self.assertEqual(after, {'Attrs': {
            'regions': ['ap-shanghai'],
            'accounts': [{'credentials': [{'private_key': '******'}]}],
        }})
        self.assertEqual(data, original)

    @translation.override('en')
    def test_preserves_top_level_redaction_and_display(self):
        data = {
            'Secret': {'name': 'password', 'value': 'top-level-password'},
            'Enabled': {'name': 'enabled', 'value': True},
            'Disabled': {'name': 'disabled', 'value': False},
            'Names': {'name': 'names', 'value': ['alice', 'bob']},
            'Ports': {'name': 'ports', 'value': [22, 443]},
            'Empty': {'name': 'empty', 'value': []},
            'Type': {'name': 'secret_type', 'value': 'password'},
        }
        before, after = self.handler.data_processing(data, None)

        self.assertIsNone(after)
        self.assertEqual(before, {
            'Secret': '******', 'Enabled': 'Yes', 'Disabled': 'No',
            'Names': 'alice,bob', 'Ports': '[22, 443]', 'Empty': '',
            'Type': 'password',
        })

    @patch('audits.handler.transaction.atomic')
    def test_records_secret_only_changes_with_masked_values(self, atomic):
        self.handler.log_client = MagicMock()
        before = {'Attrs': {'name': 'attrs', 'value': {'access_key_secret': 'old-secret'}}}
        after = {'Attrs': {'name': 'attrs', 'value': {'access_key_secret': 'new-secret'}}}

        self.handler.create_or_update_operate_log(
            'update', 'Cloud account', before=before, after=after,
            user=MagicMock(is_authenticated=True), org_id='test-org',
            remote_addr='127.0.0.1', resource_display='test-account', resource_id='test-id',
        )

        self.handler.log_client.save.assert_called_once()
        saved = self.handler.log_client.save.call_args.kwargs
        self.assertEqual(saved['before'], {'Attrs': {'access_key_secret': '******'}})
        self.assertEqual(saved['after'], {'Attrs': {'access_key_secret': '******'}})

    def test_skips_unchanged_values(self):
        self.handler.log_client = MagicMock()
        data = {'Attrs': {'name': 'attrs', 'value': {'access_key_secret': 'same-secret'}}}

        self.handler.create_or_update_operate_log(
            'update', 'Cloud account', before=data, after=deepcopy(data),
            user=MagicMock(is_authenticated=True), org_id='test-org',
            remote_addr='127.0.0.1', resource_display='test-account', resource_id='test-id',
        )

        self.handler.log_client.save.assert_not_called()


class CeleryAuditRetentionTests(TestCase):
    @override_settings(TASK_LOG_KEEP_DAYS=30)
    def test_cleanup_uses_publication_time_only_when_the_execution_has_not_started(self) -> None:
        now = timezone.now()
        cutoff = now - timedelta(days=30)
        old = cutoff - timedelta(days=1)
        for name, published, started, state in [
            ('queued', now, None, 'PENDING'),
            ('boundary', cutoff, None, 'PENDING'),
            ('orphan', old, None, 'PENDING'),
            ('started-recently', old, now, 'RUNNING'),
            ('finished', old, old, 'SUCCESS'),
            ('revoked', old, None, 'REVOKED'),
        ]:
            with patch('django.utils.timezone.now', return_value=published):
                CeleryTaskExecution.objects.create(
                    name=name, args=[], kwargs={}, state=state, date_start=started,
                    is_finished=state in {'SUCCESS', 'REVOKED'},
                )

        with (
            patch('django.utils.timezone.now', return_value=now),
            patch('audits.tasks.find_and_delete_files'),
            patch('audits.tasks.truncate_file'),
        ):
            clean_celery_tasks_period()

        self.assertSetEqual(
            set(CeleryTaskExecution.objects.values_list('name', flat=True)),
            {'queued', 'boundary', 'started-recently'},
        )


class AuditTaskTestCase(SimpleTestCase):
    @patch('audits.tasks.transaction.atomic')
    def test_batch_delete_always_reads_first_page(self, atomic):
        queryset = MagicMock()
        queryset.count.return_value = 7
        queryset.__getitem__.return_value.values_list.side_effect = [
            [1, 2, 3], [4, 5, 6], [7],
        ]

        batch_delete(queryset, batch_size=3)

        self.assertEqual(
            queryset.__getitem__.call_args_list,
            [call(slice(None, 3))] * 3,
        )
        self.assertEqual(
            queryset.model.objects.filter.call_args_list,
            [
                call(id__in=[1, 2, 3]),
                call(id__in=[4, 5, 6]),
                call(id__in=[7]),
            ],
        )
        atomic.assert_called_once_with()

    @patch('audits.tasks.Command')
    def test_delete_expired_commands_with_empty_queryset(self, command):
        queryset = command.objects.order_by.return_value.filter.return_value
        queryset.aggregate.return_value = {'min_ts': None}

        delete_expired_commands_by_day(keep_days=30)


class TicketAuditDateFilterTestCase(SimpleTestCase):
    @patch('audits.api.current_org', new_callable=MagicMock)
    def test_list_and_exports_filter_created_dates_with_existing_filters(self, current_org):
        current_org.is_root.return_value = False
        current_org.id = '00000000-0000-0000-0000-000000000002'
        dates = {
            'date_from': '2026-09-01T00:00:00+08:00',
            'date_to': '2026-09-30T23:59:59.999+08:00',
        }
        date_field = Ticket._meta.get_field('date_created')
        for format_ in ('json', 'csv', 'xlsx'):
            for keys in ((), ('date_from',), ('date_to',), tuple(dates)):
                with self.subTest(format=format_, dates=keys):
                    params = {
                        'format': format_, 'limit': 20,
                        'type': 'login_asset_confirm', 'state': 'approved',
                        **{key: dates[key] for key in keys},
                    }
                    request = APIRequestFactory().get('/api/v1/audits/tickets/', params)
                    view = TicketAuditViewSet(
                        request=Request(request), action='list', format_kwarg=format_,
                    )
                    queryset = view.filter_queryset(view.get_queryset())
                    lookups = {
                        lookup.lookup_name: lookup.rhs
                        for lookup in queryset.query.where.children
                        if getattr(getattr(lookup, 'lhs', None), 'target', None) == date_field
                    }
                    self.assertEqual(lookups, {
                        lookup: parse_datetime(dates[key])
                        for key, lookup in (('date_from', 'gte'), ('date_to', 'lte'))
                        if key in keys
                    })
                    _, sql_params = queryset.query.sql_with_params()
                    for value in (str(current_org.id), 'login_asset_confirm', 'approved'):
                        self.assertIn(value, sql_params)


class OperateLogActorAuditTests(SimpleTestCase):
    def setUp(self):
        self.handler = object.__new__(OperatorLogHandler)
        self.handler.log_client = MagicMock()

    @patch('audits.handler.transaction.atomic')
    def test_records_actor_type_for_users_and_service_accounts(self, atomic):
        cases = (
            (MagicMock(is_authenticated=True, is_service_account=False), ActorTypeChoices.user),
            (MagicMock(is_authenticated=True, is_service_account=True), ActorTypeChoices.service_account),
            (MagicMock(is_authenticated=True), ActorTypeChoices.user),
        )
        for user, expected in cases:
            with self.subTest(expected=expected):
                self.handler.log_client.reset_mock()
                self.handler.create_or_update_operate_log(
                    'update', 'Account', before={'Name': {'value': 'a'}},
                    after={'Name': {'value': 'b'}}, user=user, org_id='test-org',
                    remote_addr='127.0.0.1', resource_display='acc', resource_id='acc-id',
                )
                self.handler.log_client.save.assert_called_once()
                self.assertEqual(self.handler.log_client.save.call_args.kwargs['actor_type'], expected)

    def test_es_make_data_includes_actor_type(self):
        payload = ESOperateLogStore.make_data({
            'id': 'log-1', 'user': 'koko', 'actor_type': ActorTypeChoices.service_account,
            'action': 'update', 'resource_type': 'Account', 'resource': 'acc',
            'remote_addr': '127.0.0.1', 'before': {}, 'after': {}, 'org_id': 'org-1',
        })
        self.assertEqual(payload['actor_type'], ActorTypeChoices.service_account)
        fallback = ESOperateLogStore.make_data({
            'id': 'log-2', 'user': 'admin',
            'action': 'update', 'resource_type': 'Account', 'resource': 'acc',
            'remote_addr': '127.0.0.1', 'before': {}, 'after': {}, 'org_id': 'org-1',
        })
        self.assertEqual(fallback['actor_type'], ActorTypeChoices.user)

    @patch('audits.signal_handlers.operate_log.MODELS_NEED_RECORD', {'Account', 'Session', 'Terminal'})
    def test_signal_filter_audits_service_accounts_and_dedups_sessions(self):
        def make_instance(app_label, object_name, *, adding=False, skip=False):
            meta = MagicMock(app_label=app_label, object_name=object_name)
            meta.model = MagicMock(_meta=meta)
            state = MagicMock(adding=adding)
            inst = MagicMock(_meta=meta, _state=state, operate_log_skip_signal=skip)
            return inst

        service_req = MagicMock(user=MagicMock(is_authenticated=True, is_service_account=True))
        admin_req = MagicMock(user=MagicMock(is_authenticated=True, is_service_account=False))
        anon_req = MagicMock(user=MagicMock(is_authenticated=False, is_service_account=False))

        account = make_instance('accounts', 'Account')
        session_new = make_instance('terminal', 'Session', adding=True)
        session_existing = make_instance('terminal', 'Session', adding=False)

        with patch('audits.signal_handlers.operate_log.current_request', service_req):
            self.assertTrue(signal_of_operate_log_whether_continue(account._meta.model, account, False))
            self.assertFalse(signal_of_operate_log_whether_continue(session_new._meta.model, session_new, True))
            self.assertFalse(signal_of_operate_log_whether_continue(session_new._meta.model, session_new, False))
            self.assertFalse(signal_of_operate_log_whether_continue(session_existing._meta.model, session_existing, False))
            self.assertTrue(signal_of_operate_log_whether_continue(
                session_existing._meta.model, session_existing, False, is_delete=True,
            ))

        with patch('audits.signal_handlers.operate_log.current_request', admin_req):
            self.assertFalse(signal_of_operate_log_whether_continue(session_new._meta.model, session_new, True))
            self.assertTrue(signal_of_operate_log_whether_continue(session_existing._meta.model, session_existing, False))
            self.assertTrue(signal_of_operate_log_whether_continue(
                session_existing._meta.model, session_existing, False, is_delete=True,
            ))

        with patch('audits.signal_handlers.operate_log.current_request', anon_req):
            self.assertFalse(signal_of_operate_log_whether_continue(account._meta.model, account, False))

    @patch('audits.signal_handlers.operate_log.model_to_dict')
    @patch('audits.signal_handlers.operate_log.signal_of_operate_log_whether_continue', return_value=False)
    def test_m2m_signal_uses_shared_continue_check(self, should_continue, mock_to_dict):
        instance = MagicMock()
        on_m2m_changed(sender=MagicMock(), action='post_add', instance=instance, reverse=False, model=MagicMock(), pk_set={1})
        should_continue.assert_called_once_with(instance._meta.model, instance, False)
        mock_to_dict.assert_not_called()

    def test_es_get_query_body_handles_actor_type_mappings_and_history(self):
        def make_store(props):
            store = object.__new__(ESOperateLogStore)
            store.index = 'jumpserver_operate_log'
            store.keyword_fields = {'id', 'user', 'actor_type', 'action', 'resource_type', 'org_id'}
            store.exact_fields = set(store.keyword_fields)
            store.match_fields = set(store.keyword_fields) | {'resource', 'remote_addr'}
            store.fuzzy_fields = set()
            store.es = MagicMock()
            store.es.indices.get_mapping.return_value = {
                store.index: {'mappings': {'properties': props}},
            }
            return store

        new_store = make_store({'actor_type': {'type': 'keyword'}})
        sa_body = new_store.get_query_body(actor_type=ActorTypeChoices.service_account)
        self.assertIn({'term': {'actor_type': 'service_account'}}, sa_body['query']['bool']['filter'])
        self.assertNotIn('actor_type.keyword', str(sa_body))

        user_body = new_store.get_query_body(actor_type=ActorTypeChoices.user)
        self.assertIn({
            'bool': {
                'should': [
                    {'term': {'actor_type': 'user'}},
                    {'bool': {'must_not': [{'exists': {'field': 'actor_type'}}]}},
                ],
                'minimum_should_match': 1,
            }
        }, user_body['query']['bool']['filter'])

        legacy_store = make_store({'actor_type': {'type': 'text', 'fields': {'keyword': {'type': 'keyword'}}}})
        legacy_body = legacy_store.get_query_body(actor_type=ActorTypeChoices.service_account)
        self.assertIn({'term': {'actor_type.keyword': 'service_account'}}, legacy_body['query']['bool']['filter'])

        unmapped_store = make_store({})
        unmapped_user_body = unmapped_store.get_query_body(actor_type=ActorTypeChoices.user)
        self.assertIn({
            'bool': {
                'should': [
                    {'term': {'actor_type': 'user'}},
                    {'bool': {'must_not': [{'exists': {'field': 'actor_type'}}]}},
                ],
                'minimum_should_match': 1,
            }
        }, unmapped_user_body['query']['bool']['filter'])

    def test_es_actor_type_query_reads_older_daily_indices_when_todays_is_missing(self) -> None:
        keyword = {'type': 'keyword'}
        text = {'type': 'text', 'fields': {'keyword': {'type': 'keyword'}}}

        def get_mapping(index: str) -> dict:
            if index != 'operate-alias':
                raise NotFoundError7(404, 'index_not_found_exception')
            return {
                f'operate-2026-01-0{day}': ESClientV7.get_mapping({'actor_type': field_type})
                for day, field_type in enumerate((text, keyword), start=1)
            } | {'operate-2026-01-03': {'mappings': {}}}

        client = ESClientV7.__new__(ESClientV7)
        client.es = MagicMock()
        with patch('common.plugins.es.ESClient', return_value=client):
            store = object.__new__(ESOperateLogStore)
            store.__init__({'INDEX': 'operate', 'INDEX_BY_DATE': True})
            client.es.indices.get_mapping.side_effect = get_mapping
            body = store.get_query_body(actor_type=ActorTypeChoices.service_account)
        self.assertIn({'bool': {'should': [
            {'term': {'actor_type': 'service_account'}}, {'term': {'actor_type.keyword': 'service_account'}},
        ], 'minimum_should_match': 1}}, body['query']['bool']['filter'])

    def test_chat_ai_runtime_and_audit_models_are_excluded(self):
        MODELS_NEED_RECORD.clear()
        on_django_start_set_operate_log_monitor_models(sender=None)
        for model_name in ('RuntimeStore', 'RuntimeStoreRecord', 'AuditConversation', 'AuditMessage'):
            self.assertNotIn(model_name, MODELS_NEED_RECORD)

    def test_serializer_and_filter_expose_actor_type(self):
        self.assertIn('actor_type', OperateLogSerializer.Meta.fields)
        self.assertIn('actor_type', OperateLogFilterSet.Meta.fields)
        self.assertNotIn('actor_type', FTPLogFilterSet.base_filters)
        self.assertNotIn('actor_type', PasswordChangeLogFilterSet.base_filters)


class OperateLogActorFilterDBTests(TestCase):
    def test_session_deletion_records_long_service_account_name(self) -> None:
        from terminal.models import Session

        name = 'k' * 64
        request = APIRequestFactory().delete('/')
        request.user = User(name=name, username=name, is_service_account=True)
        with (
            tmp_to_org(Organization.default()),
            patch('audits.signal_handlers.operate_log.current_request', request),
            patch('audits.handler.current_request', request),
        ):
            session = Session.objects.create(user='alice', asset='server')
            session.has_replay = True
            session.save(update_fields=['has_replay'])
            logs = OperateLog.objects.filter(resource_id=str(session.pk))
            self.assertFalse(logs.exists())
            session.delete()
            log = logs.get()
            self.assertEqual(log.action, 'delete')
            self.assertEqual(log.actor_type, ActorTypeChoices.service_account)
            self.assertEqual(log.user, name)

    def test_filter_and_serialize_actor_type(self):
        org = Organization.default()
        with tmp_to_org(org):
            user_log = OperateLog.objects.create(
                user='alice', actor_type=ActorTypeChoices.user,
                action='update', resource_type='Account', resource='acc-1',
            )
            sa_log = OperateLog.objects.create(
                user='koko', actor_type=ActorTypeChoices.service_account,
                action='update', resource_type='Account', resource='acc-2',
            )
            self.assertEqual(
                list(OperateLogFilterSet({'actor_type': 'service_account'}, queryset=OperateLog.objects.all()).qs),
                [sa_log],
            )
            self.assertEqual(
                list(OperateLogFilterSet({'actor_type': 'user'}, queryset=OperateLog.objects.all()).qs),
                [user_log],
            )
            self.assertEqual(
                OperateLogSerializer(sa_log).data['actor_type']['value'],
                ActorTypeChoices.service_account,
            )
