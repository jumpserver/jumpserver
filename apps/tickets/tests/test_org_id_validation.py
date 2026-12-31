from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from orgs.models import Organization
from orgs.utils import tmp_to_org, tmp_to_root_org
from rbac.builtin import BuiltinRole
from tickets.models import Workflow
from tickets.tests.test_workflow import approval_definition
from tickets.workflow.publication import publish_workflow
from users.models import User


INVALID_ORG_IDS = (
    'not-a-uuid',
    '',
    'zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz',
    '12345678-1234-1234-1234-123456789012-extra',
)


class TicketOrgIdValidationTests(TestCase):
    def setUp(self) -> None:
        self.org = Organization.objects.create(name='Ticket Org Validation')
        self.other_org = Organization.objects.create(name='Ticket Other Org')
        self.member = User.objects.create(
            username='ticket-org-member',
            name='Ticket Org Member',
            email='ticket-org-member@example.com',
        )
        self.approver = User.objects.create(
            username='ticket-org-approver',
            name='Ticket Org Approver',
            email='ticket-org-approver@example.com',
        )
        self.superuser = User.objects.create_superuser(
            username='ticket-org-admin',
            password='password',
            name='Ticket Org Admin',
            email='ticket-org-admin@example.com',
        )
        org_user_role = BuiltinRole.org_user.get_role()
        self.org.add_member(self.member, role=org_user_role)
        self.org.add_member(self.approver, role=org_user_role)

        with tmp_to_org(self.org):
            self.workflow = Workflow.objects.create(
                org_id=str(self.org.id),
                type='apply_asset',
                name='Org Asset Apply',
                enabled=True,
            )
            publish_workflow(self.workflow, approval_definition([self.approver]))

        with tmp_to_root_org():
            self.global_workflow = Workflow.objects.create(
                org_id=Organization.ROOT_ID,
                type='login_confirm',
                name='Global Login Confirm',
                enabled=True,
            )
            publish_workflow(self.global_workflow, approval_definition([self.approver]))

        self.api_client = APIClient(raise_request_exception=False)
        self.api_client.force_authenticate(user=self.member)

    def test_workflow_options_invalid_org_id_returns_403(self) -> None:
        url = '/api/v1/tickets/workflows/options/'
        for user in (self.member, self.superuser):
            self.api_client.force_authenticate(user=user)
            for bad_org_id in INVALID_ORG_IDS:
                with self.subTest(user=user.username, org_id=bad_org_id):
                    response = self.api_client.get(url, {'org_id': bad_org_id, 'type': 'apply_asset'})
                    self.assertEqual(response.status_code, 403, response.content)

    def test_workflow_options_valid_and_root_org_ids(self) -> None:
        url = '/api/v1/tickets/workflows/options/'
        nonexistent_response = self.api_client.get(url, {'org_id': str(uuid4()), 'type': 'apply_asset'})
        self.assertEqual(nonexistent_response.status_code, 403, nonexistent_response.content)

        org_id_str = str(self.org.id)
        for valid_org_id in (org_id_str, org_id_str.upper(), org_id_str.replace('-', '')):
            with self.subTest(org_id=valid_org_id):
                response = self.api_client.get(url, {'org_id': valid_org_id, 'type': 'apply_asset'})
                self.assertEqual(response.status_code, 200, response.content)
                self.assertIn(str(self.workflow.pk), [row['id'] for row in response.json()])

        for root_id in (Organization.ROOT_ID, Organization.ROOT_ID.replace('-', '')):
            with self.subTest(user=self.member.username, root_id=root_id):
                root_member_response = self.api_client.get(
                    url, {'org_id': root_id, 'type': 'login_confirm'}
                )
                self.assertEqual(root_member_response.status_code, 403, root_member_response.content)

        self.api_client.force_authenticate(user=self.superuser)
        for root_id in (Organization.ROOT_ID, Organization.ROOT_ID.replace('-', '')):
            with self.subTest(user=self.superuser.username, root_id=root_id):
                response = self.api_client.get(url, {'org_id': root_id, 'type': 'login_confirm'})
                self.assertEqual(response.status_code, 200, response.content)
                self.assertIn(str(self.global_workflow.pk), [row['id'] for row in response.json()])

    def test_ticket_type_resource_options_invalid_org_id_returns_400(self) -> None:
        url = '/api/v1/tickets/ticket-types/apply_asset/options/'
        for bad_org_id in (*INVALID_ORG_IDS, str(uuid4()), Organization.ROOT_ID, Organization.ROOT_ID.replace('-', '')):
            with self.subTest(org_id=bad_org_id):
                response = self.api_client.get(url, {'org_id': bad_org_id})
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn('org_id', response.json())

        org_id_str = str(self.org.id)
        for valid_org_id in (org_id_str, org_id_str.upper(), org_id_str.replace('-', '')):
            with self.subTest(org_id=valid_org_id):
                response = self.api_client.get(url, {'org_id': valid_org_id})
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual([row['id'] for row in response.json()], [str(self.member.pk)])

        outsider_response = self.api_client.get(url, {'org_id': str(self.other_org.id)})
        self.assertEqual(outsider_response.status_code, 403, outsider_response.content)

    def test_ticket_type_upload_file_invalid_org_id_returns_400(self) -> None:
        url = '/api/v1/tickets/ticket-types/file_transfer/upload-file/'
        for bad_org_id in (*INVALID_ORG_IDS, None, str(uuid4()), Organization.ROOT_ID, Organization.ROOT_ID.replace('-', '')):
            with self.subTest(org_id=bad_org_id):
                response = self.api_client.post(url, {'org_id': bad_org_id}, format='json')
                self.assertEqual(response.status_code, 400, response.content)

        with TemporaryDirectory() as share_dir, override_settings(SHARE_DIR=share_dir):
            for bad_org_id in ('not-a-uuid', ''):
                with self.subTest(format='multipart', org_id=bad_org_id):
                    invalid_upload = SimpleUploadedFile('invalid.txt', b'hello world')
                    invalid_response = self.api_client.post(
                        url,
                        {'org_id': bad_org_id, 'file': invalid_upload},
                        format='multipart',
                    )
                    self.assertEqual(invalid_response.status_code, 400, invalid_response.content)
            self.assertFalse((Path(share_dir) / 'ticket_transfers').exists())

            upload = SimpleUploadedFile('sample.txt', b'hello world')
            response = self.api_client.post(
                url,
                {'org_id': str(self.org.id), 'file': upload},
                format='multipart',
            )
            self.assertEqual(response.status_code, 201, response.content)
            payload = response.json()
            self.assertEqual(payload['name'], 'sample.txt')
            staged_path = Path(share_dir) / 'ticket_transfers' / str(self.org.id) / payload['id']
            self.assertEqual(staged_path.read_bytes(), b'hello world')
        self.assertFalse(staged_path.exists())
