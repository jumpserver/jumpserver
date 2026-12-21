from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone
from orgs.models import Organization
from orgs.utils import tmp_to_root_org
from rest_framework.test import APITestCase
from terminal.models import Session, SessionSharing
from users.models import User


@override_settings(SECURITY_SESSION_SHARE=True)
class SessionSharingPatchTests(APITestCase):
    def setUp(self) -> None:
        for target in [
            'terminal.signal_handlers.session_sharing.SessionSharingMessage',
            'terminal.signal_handlers.session_sharing.UserCreateShareLink',
        ]:
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)

        with tmp_to_root_org():
            self.owner = User.objects.create_superuser(
                username='sharing-owner', password='password',
                name='Sharing owner', email='sharing-owner@example.com',
            )
            self.allowed = User.objects.create(
                username='sharing-allowed', name='Sharing allowed',
                email='sharing-allowed@example.com',
            )
            self.outsider = User.objects.create(
                username='sharing-outsider', name='Sharing outsider',
                email='sharing-outsider@example.com',
            )
            self.session = Session.objects.create(
                user=str(self.owner), user_id=str(self.owner.pk),
                date_start=timezone.now(), org_id=Organization.DEFAULT_ID,
            )
            self.sharing = SessionSharing.objects.create(
                session=self.session, creator=self.owner, verify_code='1234',
                expired_time=30, users=str(self.allowed.pk),
                org_id=Organization.DEFAULT_ID,
            )

        self.client.force_authenticate(self.owner)
        self.url = f'/api/v1/terminal/session-sharings/{self.sharing.id}/'

    def test_patch_without_users_keeps_restrictions(self) -> None:
        response = self.client.patch(self.url, {'expired_time': 60}, format='json')

        self.assertEqual(response.status_code, 200, response.content)
        self.sharing.refresh_from_db()
        self.assertEqual(self.sharing.expired_time, 60)
        self.assertEqual(self.sharing.users, str(self.allowed.pk))
        self.assertEqual(response.data['users_display'], [str(self.allowed)])
        self.assertTrue(self.sharing.can_join(self.allowed)[0])
        self.assertFalse(self.sharing.can_join(self.outsider)[0])

    def test_patch_with_null_users_is_rejected(self) -> None:
        response = self.client.patch(self.url, {'users': None}, format='json')

        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn('users', response.data)
        self.sharing.refresh_from_db()
        self.assertEqual(self.sharing.users, str(self.allowed.pk))
        self.assertFalse(self.sharing.can_join(self.outsider)[0])

    def test_patch_with_users_list_replaces_restrictions(self) -> None:
        response = self.client.patch(
            self.url, {'users': [str(self.outsider.pk)]}, format='json'
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.sharing.refresh_from_db()
        self.assertEqual(self.sharing.users, str(self.outsider.pk))
        self.assertFalse(self.sharing.can_join(self.allowed)[0])
        self.assertTrue(self.sharing.can_join(self.outsider)[0])

    def test_patch_with_empty_users_list_removes_restrictions(self) -> None:
        response = self.client.patch(self.url, {'users': []}, format='json')

        self.assertEqual(response.status_code, 200, response.content)
        self.sharing.refresh_from_db()
        self.assertEqual(self.sharing.users, '')
        self.assertTrue(self.sharing.can_join(self.outsider)[0])
