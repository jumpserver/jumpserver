from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.test import TestCase
from rest_framework.test import APIClient

from ops.models import CeleryTask, CeleryTaskExecution
from orgs.utils import tmp_to_root_org
from rbac.models import Permission, Role, SystemRoleBinding
from users.models import User


INVALID_UUIDS = (
    'not-a-uuid',
    'zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz',
    '12345678-1234-1234-1234-123456789012-extra',
)


class CeleryTaskExecutionUUIDParamsTests(TestCase):
    def setUp(self) -> None:
        with tmp_to_root_org():
            self.superuser = User.objects.create_superuser(
                username='celery-uuid-admin',
                password='password',
                name='Celery UUID Admin',
                email='celery-uuid-admin@example.com',
            )
            self.viewer = User.objects.create(
                username='celery-uuid-viewer',
                name='Celery UUID Viewer',
                email='celery-uuid-viewer@example.com',
            )
            self.unprivileged = User.objects.create(
                username='celery-uuid-plain',
                name='Celery UUID Plain',
                email='celery-uuid-plain@example.com',
            )

            role = Role.objects.create(name='Celery Execution Viewer', scope='system')
            view_perm = Permission.objects.get(
                content_type__app_label='ops',
                codename='view_celerytaskexecution',
            )
            role.permissions.add(view_perm)
            SystemRoleBinding.objects.create(
                user=self.viewer,
                role=role,
            )

            self.task = CeleryTask.objects.create(name='ops.tasks.sample_uuid_task')
            self.other_task = CeleryTask.objects.create(name='ops.tasks.other_uuid_task')
            self.admin_execution = CeleryTaskExecution.objects.create(
                name=self.task.name,
                args=[],
                kwargs={'foo': 'bar'},
                state='SUCCESS',
                is_finished=True,
                creator=self.superuser,
            )
            self.viewer_execution = CeleryTaskExecution.objects.create(
                name=self.task.name,
                args=[],
                kwargs={},
                state='SUCCESS',
                is_finished=True,
                creator=self.viewer,
            )
            self.other_execution = CeleryTaskExecution.objects.create(
                name=self.other_task.name,
                args=[],
                kwargs={},
                state='SUCCESS',
                is_finished=True,
                creator=self.superuser,
            )

        self.api_client = APIClient(raise_request_exception=False)
        self.url = '/api/v1/ops/task-executions/'

    def test_list_invalid_or_missing_task_id_returns_404(self) -> None:
        self.api_client.force_authenticate(user=self.superuser)
        for bad_id in (*INVALID_UUIDS, str(uuid4())):
            with self.subTest(task_id=bad_id):
                response = self.api_client.get(self.url, {'task_id': bad_id})
                self.assertEqual(response.status_code, 404, response.content)

    def test_list_valid_task_id_filters_by_task_and_creator(self) -> None:
        self.api_client.force_authenticate(user=self.superuser)
        response = self.api_client.get(self.url, {'task_id': str(self.task.id)})
        self.assertEqual(response.status_code, 200, response.content)
        returned_ids = {item['id'] for item in response.json()}
        self.assertEqual(returned_ids, {str(self.admin_execution.id), str(self.viewer_execution.id)})

        self.api_client.force_authenticate(user=self.viewer)
        viewer_response = self.api_client.get(self.url, {'task_id': str(self.task.id)})
        self.assertEqual(viewer_response.status_code, 200, viewer_response.content)
        self.assertEqual([item['id'] for item in viewer_response.json()], [str(self.viewer_execution.id)])

    def test_create_invalid_or_missing_from_param_returns_404_or_400(self) -> None:
        self.api_client.force_authenticate(user=self.superuser)
        missing_response = self.api_client.post(self.url, {}, format='json')
        self.assertEqual(missing_response.status_code, 400, missing_response.content)

        for bad_id in (*INVALID_UUIDS, str(uuid4())):
            with self.subTest(from_id=bad_id):
                response = self.api_client.post(f'{self.url}?from={bad_id}', {}, format='json')
                self.assertEqual(response.status_code, 404, response.content)

    def test_create_valid_from_param_reruns_task(self) -> None:
        self.api_client.force_authenticate(user=self.superuser)
        fake_task = MagicMock()
        fake_task.delay.return_value = SimpleNamespace(id='rerun-task-id')
        with patch('ops.api.celery.app.tasks.get', return_value=fake_task):
            response = self.api_client.post(
                f'{self.url}?from={self.admin_execution.id}',
                {},
                format='json',
            )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json(), {'task_id': 'rerun-task-id'})
        fake_task.delay.assert_called_once_with(foo='bar')

    def test_unprivileged_user_gets_403_before_uuid_lookup(self) -> None:
        self.api_client.force_authenticate(user=self.unprivileged)
        get_response = self.api_client.get(self.url, {'task_id': 'not-a-uuid'})
        self.assertEqual(get_response.status_code, 403, get_response.content)

        post_response = self.api_client.post(f'{self.url}?from=not-a-uuid', {}, format='json')
        self.assertEqual(post_response.status_code, 403, post_response.content)
