from unittest.mock import patch
from uuid import uuid4

from django.test import override_settings

from ops.tests.test_workspace_scope import JOB_PERMS, WorkspaceScopeTestCase


@override_settings(SECURITY_COMMAND_EXECUTION=True)
class JobEditPresenceTests(WorkspaceScopeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.job = self.make_job(self.alice, self.team)
        self.url = f'/api/v1/ops/job-templates/{self.job.pk}/edit-presence/'
        self.editor = {'id': str(self.alice.pk), 'name': self.alice.name}
        self.use(self.alice, self.team, JOB_PERMS)

    def presence(self, session: str, **data: object) -> list[dict[str, str]]:
        response = self.client.post(self.url, {'session_id': session, **data}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response.json()['editors']

    def test_tabs_are_independent_and_identity_is_server_side(self) -> None:
        first, second = str(uuid4()), str(uuid4())
        self.assertEqual(self.presence(first, id=str(self.bob.pk), name='fake'), [])
        self.assertEqual(self.presence(first), [])
        self.assertEqual(self.presence(second), [self.editor])

        # Even reusing Alice's session ID cannot remove her tab or duplicate her name.
        self.use(self.bob, self.team, JOB_PERMS)
        self.assertEqual(self.presence(first), [self.editor])
        self.assertEqual(self.presence(first, leaving=True), [self.editor])
        self.use(self.alice, self.team, JOB_PERMS)
        self.assertEqual(self.presence(second, leaving=True), [self.editor])
        self.assertEqual(self.presence(first, leaving=True), [])

    def test_only_stale_tabs_expire_while_another_tab_is_active(self) -> None:
        first, second = str(uuid4()), str(uuid4())
        with patch('ops.job_presence.time', side_effect=[0, 60, 89, 90, 149]):
            self.assertEqual(self.presence(first), [])
            self.assertEqual(self.presence(second), [self.editor])
            self.assertEqual(self.presence(second), [self.editor])
            self.assertEqual(self.presence(second), [])
            self.assertEqual(self.presence(first, leaving=True), [self.editor])
        self.assertEqual(self.presence(second, leaving=True), [])

    def test_permissions_and_validation_precede_redis_access(self) -> None:
        instant = self.make_job(self.alice, self.team, name='quick', instant=True)
        client = self.enterContext(patch('ops.job_presence.get_redis_client'))
        data = {'session_id': str(uuid4())}
        invalid = self.client.post(self.url, {'session_id': 'invalid'}, format='json')
        self.assertEqual(invalid.status_code, 400)
        url = f'/api/v1/ops/job-templates/{instant.pk}/edit-presence/'
        self.assertEqual(self.client.post(url, data, format='json').status_code, 404)
        self.use(self.alice, self.team, ('ops.view_jobtemplate',))
        self.assertEqual(self.client.post(self.url, data, format='json').status_code, 403)
        self.use(self.erin, self.team, JOB_PERMS)
        self.assertEqual(self.client.post(self.url, data, format='json').status_code, 403)
        self.use(self.alice, perms=JOB_PERMS)
        self.assertEqual(self.client.post(self.url, data, format='json').status_code, 404)
        self.client.credentials(HTTP_X_JMS_ORG=str(self.other_org.pk), HTTP_X_JMS_WORKSPACE=str(self.team.pk))
        self.assertEqual(self.client.post(self.url, data, format='json').status_code, 404)
        client.assert_not_called()

    def test_cache_failure_returns_no_editors(self) -> None:
        with patch('ops.job_presence.get_redis_client', side_effect=ConnectionError), \
                self.assertLogs('ops.job_presence', level='WARNING'):
            self.assertEqual(self.presence(str(uuid4())), [])
