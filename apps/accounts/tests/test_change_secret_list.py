from uuid import uuid4

from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.api.automations.change_secret import ChangeSecretAutomationViewSet
from accounts.models import ChangeSecretAutomation, CredentialRotationRecord
from accounts.tests.base import CredentialTestCase


class ChangeSecretListTests(CredentialTestCase):
    def test_rotation_links_are_loaded_once_for_visible_rows(self) -> None:
        tasks = [
            ChangeSecretAutomation.objects.create(
                name=f'Change {index}', accounts=[self.primary.username],
                secret_type=self.primary.secret_type, secret_strategy='random',
            )
            for index in range(4)
        ]
        links = [
            CredentialRotationRecord.objects.create(
                credential=self.credential, source_account=self.primary, target_account=self.backup,
                change_account=self.primary, change_account_version_at_start=self.primary.version,
                change_automation=task,
            )
            for task in tasks[:3]
        ]
        # A link outside the current organization must look like an absent link.
        CredentialRotationRecord.objects.filter(pk=links[2].pk).update(org_id=str(uuid4()))
        view = ChangeSecretAutomationViewSet.as_view({'get': 'list'})
        url = '/api/v1/accounts/change-secret-automations/'
        for extra, expected_queries in (
            ({}, 1), ({'limit': 2, 'offset': 1}, 1), ({'offset': 4}, 0), ({'fields!': 'rotation'}, 0),
        ):
            with self.subTest(params=extra):
                params = {'limit': 10, 'order': 'name', **extra}
                with CaptureQueriesContext(connection) as queries:
                    response = view(self.request('get', url, data=params))
                self.assertEqual(response.status_code, 200, response.data)
                rows = {str(row['id']): row for row in response.data['results']}
                start = params.get('offset', 0)
                page = tasks[start:start + params['limit']]
                self.assertEqual(list(rows), [str(task.pk) for task in page])
                rotation_queries = [
                    query['sql'] for query in queries if CredentialRotationRecord._meta.db_table in query['sql']
                ]
                self.assertEqual(len(rotation_queries), expected_queries)
                if 'fields!' in extra:
                    self.assertTrue(all('rotation' not in row for row in rows.values()))
                    continue
                for task in page:
                    index = tasks.index(task)
                    expected = {
                        'id': str(links[index].pk), 'credential_id': str(self.credential.pk),
                    } if index < 2 else None
                    self.assertEqual(rows[str(task.pk)]['rotation'], expected)
                for task in tasks:
                    if task not in page and rotation_queries:
                        self.assertNotIn(task.pk.hex, rotation_queries[0].replace('-', ''))

        detail = ChangeSecretAutomationViewSet.as_view({'get': 'retrieve'})
        response = detail(self.request('get', f'{url}{tasks[0].pk}/'), pk=str(tasks[0].pk))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['rotation'], {
            'id': str(links[0].pk), 'credential_id': str(self.credential.pk),
        })
