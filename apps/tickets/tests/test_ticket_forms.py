from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.db import transaction
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import resolve
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from assets.models import Protocol
from audits.const import MODELS_NEED_RECORD
from orgs.utils import tmp_to_root_org
from rbac.models import Permission, Role, RoleBinding
from tickets.api.ticket import TicketViewSet
from tickets.api.ticket_form import TicketFormViewSet
from tickets.models import Ticket, TicketForm, WorkflowInstance
from tickets.tests import test_plugins, test_workflow_concurrency
from tickets.workflow.errors import WorkflowConfigurationError
from users.models import User


class FormRequests:
    workflow = test_plugins.TicketPluginTests.workflow

    def setUp(self):
        test_plugins.TicketPluginTests.setUp(self)
        role = Role.objects.create(name='Form applicants', scope='system')
        role.permissions.add(Permission.objects.get(content_type__app_label='tickets', codename='view_ticket'))
        for user in (self.applicant, self.alice, self.outsider):
            RoleBinding.objects_raw.create(user=user, role=role, scope='system')
            user.expire_rbac_perms_cache()
        self.data = {'kind': 'draft', 'org_id': self.org.id, 'type': 'apply_asset'}

    def call(self, action: str, data: dict | None = None, pk: str | None = None, user: User | None = None) -> Response:
        method = {'create': 'post', 'update': 'put', 'destroy': 'delete', 'open': 'post'}.get(action, 'get')
        factory = APIRequestFactory()
        request = getattr(factory, method)('/', data or {}, format='json')
        force_authenticate(request, user or self.applicant)
        if action == 'open':
            view = TicketViewSet.as_view({'post': 'open'}, **TicketViewSet.open.kwargs)
        else:
            view = TicketFormViewSet.as_view({method: action})
        # Match ATOMIC_REQUESTS so an expected 4xx only rolls back its own request.
        with transaction.atomic():
            return view(request, **({'pk': str(pk)} if pk else {}))

    def create_form(self, **kwargs):
        response = self.call('create', {**self.data, **kwargs})
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def bulk_delete(self, data: dict) -> Response:
        path = '/api/v1/tickets/ticket-forms/'
        request = APIRequestFactory().delete(path, data, format='json')
        force_authenticate(request, self.applicant)
        with transaction.atomic():
            return resolve(path).func(request)

    def submission(self, draft):
        test_plugins.TicketPluginTests.create_account(self)
        now = timezone.now()
        return {
            'type': 'apply_asset', 'title': 'Submitted title', 'org_id': self.org.id,
            'workflow_id': str(self.workflow().id), 'draft_id': draft['id'], 'draft_updated_at': draft['date_updated'],
            'request_data': {'apply_assets': [str(self.asset.pk)], 'apply_accounts': ['root'],
                             'apply_actions': ['connect'], 'apply_date_start': now.isoformat(),
                             'apply_date_expired': (now + timedelta(hours=1)).isoformat()},
        }


class TicketFormTests(FormRequests, TestCase):
    setUpTestData = test_plugins.TicketPluginTests.__dict__['setUpTestData']

    def test_partial_draft_crud_and_list_without_ticket_side_effects(self) -> None:
        self.assertNotIn(TicketForm._meta.object_name, MODELS_NEED_RECORD)
        draft = self.create_form(owner=str(self.alice.pk))
        pk = draft['id']
        self.assertEqual(TicketForm.objects.get(pk=pk).owner, self.applicant)
        response = self.call('update', {**self.data, 'title': 'Edited', 'date_updated': draft['date_updated']}, pk)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.call('update', draft, pk).status_code, 409)
        self.assertEqual(self.call('update', {**self.data, 'kind': 'template', 'name': 'No'}, pk).status_code, 400)
        self.create_form(kind='template', name='Saved')
        with tmp_to_root_org():
            result = self.call('list', {'kind': 'draft', 'search': 'Edit'})
        self.assertEqual(result.data['count'], 1)
        self.assertEqual(result.data['results'][0]['org_name'], self.org.name)
        self.assertNotIn('request_data', result.data['results'][0])
        self.assertEqual(self.call('retrieve', pk=pk).data['title'], 'Edited')
        self.assertEqual(result['Cache-Control'], 'no-store')
        self.assertEqual(self.call('destroy', {'date_updated': response.data['date_updated']}, pk).status_code, 204)
        self.assertFalse(Ticket.objects.exists())
        self.assertFalse(WorkflowInstance.objects.exists())

    def test_delete_requires_the_current_form_version(self) -> None:
        for kind in ('draft', 'template'):
            form = self.create_form(kind=kind, name='Saved')
            pk = form['id']
            updated = self.call('update', {**form, 'title': 'Edited'}, pk)
            self.assertEqual(updated.status_code, 200, updated.data)
            self.assertEqual(self.call('destroy', pk=pk).status_code, 400)
            self.assertEqual(self.call('destroy', {'date_updated': form['date_updated']}, pk).status_code, 409)
            self.assertEqual(TicketForm.objects.get(pk=pk).title, 'Edited')
            self.assertEqual(self.call('destroy', {'date_updated': updated.data['date_updated']}, pk).status_code, 204)
            self.assertFalse(TicketForm.objects.filter(pk=pk).exists())

    def test_bulk_delete_requires_current_versions_for_all_selected_forms(self) -> None:
        for kind in ('draft', 'template'):
            forms = [self.create_form(kind=kind, name='Saved') for _ in range(3)]
            selected = [{'id': f['id'], 'date_updated': f['date_updated']} for f in forms[:2]]
            updated = self.call('update', {**forms[1], 'title': 'Edited'}, forms[1]['id'])
            self.assertEqual(updated.status_code, 200, updated.data)
            self.assertEqual(self.bulk_delete({'kind': kind, 'forms': selected}).status_code, 409)
            self.assertEqual(TicketForm.objects.filter(kind=kind).count(), 3)
            self.assertEqual(TicketForm.objects.get(pk=forms[1]['id']).title, 'Edited')
            selected[1]['date_updated'] = updated.data['date_updated']
            response = self.bulk_delete({'kind': kind, 'forms': selected})
            self.assertEqual(response.status_code, 204, response.data)
            self.assertEqual(str(TicketForm.objects.get(kind=kind).pk), forms[2]['id'])

    def test_bulk_delete_requires_an_explicit_bounded_selection(self) -> None:
        draft = self.create_form()
        pk = draft['id']
        item = {'id': pk, 'date_updated': draft['date_updated']}
        for data in (
            {}, {'forms': [item]}, {'kind': 'all', 'forms': [item]}, {'kind': 'draft'},
            {'kind': 'draft', 'ids': [pk]}, {'kind': 'draft', 'forms': []},
            {'kind': 'draft', 'forms': [{'id': pk}]},
            {'kind': 'draft', 'forms': [item, {**item, 'id': 'invalid'}]},
            {'kind': 'draft', 'forms': [item] * 101},
        ):
            with self.subTest(data=data):
                self.assertEqual(self.bulk_delete(data).status_code, 400)
                self.assertTrue(TicketForm.objects.filter(pk=pk).exists())

    def test_bulk_delete_rejects_the_entire_selection_if_any_form_is_unavailable(self) -> None:
        draft = self.create_form()
        item = {'id': draft['id'], 'date_updated': draft['date_updated']}
        template = self.create_form(kind='template', name='Saved')['id']
        other_user = TicketForm.objects.create(owner=self.alice, **self.data)
        other_org = TicketForm.objects.create(owner=self.applicant, **{**self.data, 'org_id': self.other_org.id})
        for invalid in (template, other_user.pk, other_org.pk, uuid4(), draft['id']):
            with self.subTest(invalid=invalid):
                response = self.bulk_delete({'kind': 'draft', 'forms': [item, {**item, 'id': str(invalid)}]})
                self.assertEqual(response.status_code, 404)
                self.assertEqual(TicketForm.objects.count(), 4)

    def test_table_search_combines_keywords_within_each_kind(self):
        draft = self.create_form(title='巡检会话录屏复核')
        self.create_form(title='巡检账号核对')
        template = self.create_form(kind='template', name='巡检录屏下载', title='会话下载')
        for kind, expected in (('draft', draft), ('template', template)):
            result = self.call('list', {'kind': kind, 'search': '巡检,录屏'})
            self.assertEqual([row['id'] for row in result.data['results']], [expected['id']])
        result = self.call('list', {'kind': 'draft', 'search': '录屏|账号'})
        self.assertEqual(result.data['count'], 2)

    def test_table_filters_by_visible_name_or_title_and_ticket_type(self):
        request = APIRequestFactory().options('/')
        force_authenticate(request, self.applicant)
        metadata = TicketFormViewSet.as_view({'get': 'list', 'post': 'create'})(request)
        fields = metadata.data['filters']
        for field in ('name', 'title'):
            self.assertIn('icontains', fields[field]['operators'])
        self.assertIn('change_secret', {choice['value'] for choice in fields['type']['choices']})

        self.create_form(kind='template', name='日常巡检', type='apply_asset')
        self.create_form(kind='template', name='定期改密', title='巡检', type='change_secret')
        template = self.create_form(kind='template', name='巡检改密', type='change_secret')
        draft = self.create_form(title='巡检改密', type='change_secret')
        self.create_form(title='其他任务', type='change_secret')
        for kind, field, expected in [('draft', 'title', draft), ('template', 'name', template)]:
            result = self.call('list', {'kind': kind, f'{field}__icontains': '巡检', 'type': 'change_secret'})
            self.assertEqual([row['id'] for row in result.data['results']], [expected['id']])

    def test_private_to_owner_with_live_membership_and_permissions(self):
        draft = self.create_form()
        pk = draft['id']
        for action in ('retrieve', 'update', 'destroy'):
            self.assertEqual(self.call(action, self.data, pk, self.alice).status_code, 404)
        self.assertEqual(self.call('list', user=self.alice).data['count'], 0)
        self.assertEqual(self.call('create', self.data, user=self.outsider).status_code, 403)
        self.assertEqual(self.call('create', self.data, user=self.bob).status_code, 403)
        self.assertEqual(self.call('create', {**self.data, 'org_id': self.other_org.id}).status_code, 403)
        RoleBinding.objects_raw.filter(org=self.org, user=self.applicant).delete()
        self.assertEqual(self.call('retrieve', pk=pk).status_code, 404)
        self.assertEqual(self.call('list').data['count'], 0)

    def test_invalid_template_automatic_type_and_unknown_parameters(self):
        for params in ({'kind': 'template', 'name': ' '}, {'type': 'command_confirm'},
                       {'workflow_id': str(uuid4())}, {'request_data': {'password': 'never stored'}}):
            self.assertEqual(self.call('create', {**self.data, **params}).status_code, 400)
        self.assertFalse(TicketForm.objects.exists())

    def test_all_manual_types_support_partial_drafts_and_private_templates(self):
        for ticket_type in ('apply_asset', 'view_secret', 'change_secret', 'file_transfer', 'download_replay'):
            for kind in TicketForm.Kind.values:
                form = self.create_form(kind=kind, type=ticket_type, name='Example')
                response = self.call('retrieve', pk=form['id'])
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data['type'], ticket_type)
                self.assertIn('request_data', response.data)
        self.assertEqual(self.call('list', {'kind': 'template', 'type': 'file_transfer'}).data['count'], 1)

    def test_disabled_and_deleted_workflow_leave_editable_form(self):
        flow = self.workflow()
        pk = self.create_form(workflow_id=str(flow.pk))['id']
        flow.enabled = False
        flow.save(update_fields=['enabled'])
        result = self.call('retrieve', pk=pk)
        self.assertIsNone(result.data['workflow_id'])
        self.assertTrue(result.data['warnings']['workflow'])
        flow.active_version = None
        flow.save(update_fields=['active_version'])
        flow.delete()
        self.assertIsNone(TicketForm.objects.get(pk=pk).workflow_id)

    def test_success_consumes_only_own_draft_once_and_preserves_template(self):
        template = self.create_form(kind='template', name='Maintenance')
        draft = self.create_form(title='Original')
        payload = self.submission(draft)
        self.assertEqual(self.call('open', {**payload, 'draft_id': template['id']}).status_code, 400)
        self.assertEqual(self.call('open', payload, user=self.alice).status_code, 400)
        response = self.call('open', payload)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.call('open', payload).status_code, 400)
        self.assertEqual(Ticket.objects.get().title, 'Submitted title')
        self.assertEqual(WorkflowInstance.objects.count(), 1)
        self.assertEqual(TicketForm.objects.get().name, 'Maintenance')

    def test_failure_or_concurrent_edit_keeps_draft(self):
        draft = self.create_form()
        payload = self.submission(draft)
        self.assertEqual(self.call('open', {**payload, 'request_data': {}}).status_code, 400)
        with patch.object(Ticket, 'open', side_effect=WorkflowConfigurationError('failure')):
            self.assertEqual(self.call('open', payload).status_code, 400)
        self.assertEqual(self.call('update', {**self.data, 'title': 'New edit'}, draft['id']).status_code, 200)
        self.assertEqual(self.call('open', payload).status_code, 409)
        self.assertEqual(TicketForm.objects.get().title, 'New edit')
        self.assertFalse(Ticket.objects.exists())

    def test_expired_or_deactivated_assets_cannot_be_submitted(self):
        draft = self.create_form()
        payload = self.submission(draft)
        past = timezone.now() - timedelta(days=1)
        expired = {**payload['request_data'], 'apply_date_start': (past - timedelta(hours=1)).isoformat(),
                   'apply_date_expired': past.isoformat()}
        self.assertEqual(self.call('open', {**payload, 'request_data': expired}).status_code, 400)
        self.asset.is_active = False
        self.asset.save(update_fields=['is_active'])
        self.assertEqual(self.call('open', payload).status_code, 400)
        self.assertTrue(TicketForm.objects.exists())
        self.assertFalse(Ticket.objects.exists())

    def test_draft_submission_rechecks_the_selected_protocol(self):
        draft = self.create_form(request_data={'apply_assets': [str(self.asset.pk)], 'apply_protocols': ['svnc']})
        payload = self.submission(draft)
        saved = self.call('retrieve', pk=draft['id']).data['request_data']
        payload['request_data']['apply_protocols'] = saved['apply_protocols']
        self.assertEqual(self.call('open', payload).status_code, 400)
        self.assertTrue(TicketForm.objects.filter(pk=draft['id']).exists())
        Protocol.objects.create(asset=self.asset, name='svnc', port=5922)
        response = self.call('open', payload)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Ticket.objects.get().request_data['apply_protocols'], ['svnc'])

    def test_reapply_source_only_survives_in_draft(self):
        source = test_plugins.TicketPluginTests.ticket(self)
        draft = self.create_form(source_ticket_id=str(source.id))
        template = self.create_form(kind='template', name='Repeat', source_ticket_id=str(source.id))
        self.assertNotIn('source_ticket', self.call('retrieve', pk=template['id']).data)
        self.assertEqual(self.call('retrieve', pk=draft['id']).data['source_ticket']['id'], str(source.id))
        payload = self.submission(draft)
        self.assertEqual(self.call('open', payload).status_code, 400)
        response = self.call('open', {**payload, 'source_ticket_id': str(source.id)})
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Ticket.objects.get(pk=response.data['id']).meta['source_ticket']['id'], str(source.id))

    def test_cross_org_reapplication_needs_access_to_both_organizations(self):
        source = test_plugins.TicketPluginTests.ticket(self)
        RoleBinding.objects_raw.create(user=self.applicant, org=self.other_org, role=self.role, scope='org')
        draft = self.create_form(org_id=self.other_org.id, source_ticket_id=str(source.pk))
        result = self.call('retrieve', pk=draft['id'])
        self.assertEqual(result.data['org_id'], self.other_org.id)
        self.assertEqual(result.data['source_ticket']['org_id'], self.org.id)
        RoleBinding.objects_raw.filter(user=self.applicant, org=self.org).delete()
        self.assertEqual(self.call('retrieve', pk=draft['id']).status_code, 403)


@skipUnlessDBFeature('has_select_for_update')
class TicketFormConcurrencyTests(FormRequests, TransactionTestCase):
    race = test_workflow_concurrency.WorkflowConcurrencyTests.race

    def setUp(self):
        test_plugins.TicketPluginTests.setUpTestData.__func__(type(self))
        super().setUp()

    @patch('tickets.workflow.business.deliver_event')
    def test_two_tabs_create_only_one_ticket(self, _delivery):
        payload = self.submission(self.create_form())
        results = self.race([lambda: self.call('open', payload).status_code for _ in range(2)])
        self.assertCountEqual(results, [201, 400])
        self.assertEqual(Ticket.objects.count(), 1)
        self.assertFalse(TicketForm.objects.exists())
