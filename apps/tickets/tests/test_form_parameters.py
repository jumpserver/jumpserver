from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase, override_settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError

from assets.models import Asset
from terminal.models import Session
from tickets.models import TicketForm
from tickets.plugins import get_ticket_plugin
from tickets.plugins.forms import clean_form_data, prefill_form
from tickets.tests import test_file_transfer


class FormParameterTests(TestCase):
    setUpTestData = test_file_transfer.FileTransferTests.__dict__['setUpTestData']
    grant = test_file_transfer.FileTransferTests.grant

    def setUp(self):
        test_file_transfer.FileTransferTests.setUp(self)
        self.request = SimpleNamespace(user=self.applicant, query_params={})

    def form(self, ticket_type, data, kind='draft'):
        plugin = get_ticket_plugin(ticket_type)
        parameters = clean_form_data(plugin, kind, data, self.request, self.org.id)
        return TicketForm(type=ticket_type, org_id=self.org.id, kind=kind, request_data=parameters)

    def test_partial_data_does_not_trigger_submission_or_store_uploads(self):
        for ticket_type in ('apply_asset', 'view_secret', 'change_secret', 'download_replay', 'file_transfer'):
            with self.subTest(ticket_type=ticket_type):
                self.assertEqual(self.form(ticket_type, {}).request_data, {})
                with self.assertRaises(ValidationError):
                    self.form(ticket_type, {'secret': 'not a form parameter'})
        form = self.form('file_transfer', {'accounts': [], 'direction': 'upload', 'files': [str(uuid4())]})
        self.assertEqual(form.request_data, {'accounts': [], 'direction': 'upload'})
        for data in ({'apply_assets': ['not-an-id']}, {'apply_actions': [{'secret': 'unknown'}]},
                     {'apply_actions': ['not-an-action']}, {'apply_users': [str(uuid4()), str(uuid4())]}):
            with self.subTest(data=data), self.assertRaises(ValidationError):
                self.form('apply_asset', data)

    def test_drafts_and_templates_preserve_protocol_selection(self):
        for kind in ('draft', 'template'):
            for protocols in (['ssh'], ['all'], []):
                with self.subTest(kind=kind, protocols=protocols):
                    form = self.form('apply_asset', {
                        'apply_assets': [str(self.asset.pk)], 'apply_protocols': protocols,
                    }, kind)
                    self.assertEqual(prefill_form(form, self.request)['request_data']['apply_protocols'], protocols)

    def test_template_keeps_duration_and_concrete_node_membership(self):
        start = timezone.now() - timedelta(days=30)
        period = timedelta(hours=3, microseconds=123000)
        form = self.form('apply_asset', {
            'apply_nodes': [str(self.node.pk)], 'apply_users': [str(self.applicant.pk)],
            'apply_accounts': ['@SPEC', 'root'], 'apply_actions': ['connect', 'upload'],
            'apply_date_start': start.isoformat(), 'apply_date_expired': (start + period).isoformat(),
        }, 'template')
        self.assertNotIn('apply_date_start', form.request_data)
        self.assertNotIn('apply_date_expired', form.request_data)
        self.assertEqual(form.request_data['duration'], period.total_seconds())
        extra = Asset.objects.create(name='New asset', address='192.0.2.12', platform=self.platform)
        extra.nodes.add(self.node)
        before = timezone.now()
        result = prefill_form(form, self.request)
        data = result['request_data']
        self.assertNotIn('duration', data)
        self.assertFalse(result['warnings'])
        self.assertEqual(data['apply_assets'], [str(self.asset.pk)])
        self.assertEqual(data['apply_nodes'], [])
        self.assertEqual(data['apply_accounts'], ['@SPEC', 'root'])
        self.assertEqual(data['apply_actions'], ['connect', 'upload'])
        self.assertEqual(data['apply_users'], [str(self.applicant.pk)])
        self.assertGreaterEqual(parse_datetime(data['apply_date_start']), before)
        self.assertEqual(parse_datetime(data['apply_date_expired']) - parse_datetime(data['apply_date_start']), period)

    def test_draft_retains_dates_and_warns_instead_of_substituting_resources(self):
        end = timezone.now() - timedelta(days=1)
        with patch.object(self.applicant, 'get_all_permissions', return_value={'tickets.apply_assetforothers'}):
            form = self.form('apply_asset', {
                'apply_assets': [str(self.asset.pk)], 'apply_users': [str(self.alice.pk)],
                'apply_accounts': ['root'], 'apply_date_expired': end.isoformat(),
            })
        with override_settings(TICKET_APPLY_ASSET_SCOPE='permed_valid'):
            self.base.delete()
            result = prefill_form(form, self.request)
        self.assertEqual(parse_datetime(result['request_data']['apply_date_expired']), end)
        for name in ('apply_assets', 'apply_accounts', 'apply_users'):
            self.assertEqual(result['request_data'][name], [])
        self.assertEqual(result['warnings'], {'dates': True, 'beneficiary': True, 'assets': 1, 'accounts': ['root']})
        self.assertEqual(form.request_data['apply_accounts'], ['root'])

    def test_partial_requests_still_check_access_to_selected_resources(self):
        recording = Session.objects.create(user_id=str(self.alice.pk), user='Alice', has_replay=True)
        with override_settings(TICKET_APPLY_ASSET_SCOPE='permed_valid'):
            self.base.delete()
            for name, data in (
                ('download_replay', {'session': str(recording.pk)}),
                ('apply_asset', {'apply_users': [str(self.alice.pk)]}),
                ('apply_asset', {'apply_assets': [str(self.asset.pk)]}),
                ('view_secret', {'asset': str(self.asset.pk)}),
            ):
                with self.subTest(ticket_type=name, data=data), self.assertRaises(ValidationError):
                    self.form(name, data)

    def test_incomplete_asset_form_preserves_selectors_and_expired_notice(self):
        form = self.form('apply_asset', {
            'apply_actions': ['all'], 'apply_accounts': ['@ALL'], 'apply_expire_soon_notice_minutes': 60,
            'apply_date_expired': (timezone.now() + timedelta(minutes=30)).isoformat(),
        })
        result = prefill_form(form, self.request)
        self.assertEqual(result['warnings'], {'dates': True})
        self.assertIn('connect', result['request_data']['apply_actions'])
        self.assertEqual(result['request_data']['apply_accounts'], ['@ALL'])
        self.assertEqual(result['request_data']['apply_expire_soon_notice_minutes'], 60)

    def test_unavailable_sessions_assets_and_accounts_are_rechecked(self):
        session = Session.objects.create(user_id=str(self.applicant.pk), user='Applicant', has_replay=True)
        recording = self.form('download_replay', {'session': str(session.pk)})
        self.assertIn('session', prefill_form(recording, self.request)['resources'])
        session.has_replay = False
        session.save(update_fields=['has_replay'])
        self.assertEqual(prefill_form(recording, self.request)['warnings'], ['session'])
        forms = [self.form(name, {'asset': str(self.asset.pk), 'accounts': ['root']})
                 for name in ('view_secret', 'change_secret', 'file_transfer')]
        self.asset.is_active = False
        self.asset.save(update_fields=['is_active'])
        for form in forms:
            with self.subTest(ticket_type=form.type):
                result = prefill_form(form, self.request)
                self.assertNotIn('asset', result['request_data'])
                self.assertEqual(result['request_data']['accounts'], [])
                self.assertEqual(result['warnings'], ['asset', 'accounts'])

    def test_schema_upgrade_does_not_change_persisted_parameters(self):
        form = self.form('view_secret', {})
        form.request_data = {'seconds': 60, 'old_field': 'ignore'}
        plugin = get_ticket_plugin(form.type)
        with patch.object(plugin, 'upgrade_form_data', side_effect=lambda data, version: {
            **data, 'duration': data.pop('seconds')
        }):
            self.assertEqual(prefill_form(form, self.request)['request_data'], {'duration': 60})
        self.assertIn('seconds', form.request_data)
        form.schema_version = plugin.schema_version + 1
        with self.assertRaises(ValidationError):
            prefill_form(form, self.request)
