from django.core.cache import cache
from rest_framework.test import APITestCase

from common.const import KEY_CACHE_RESOURCE_IDS
from orgs.models import Organization
from orgs.utils import tmp_to_org, tmp_to_root_org
from rbac.const import Scope
from rbac.models import Permission, Role
from tickets.const import TicketType
from tickets.models import ApprovalRule, Ticket, TicketFlow, TicketStep
from users.models import User


class TicketFlowDeleteTestCase(APITestCase):
    url = '/api/v1/tickets/flows/'

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create(username='flow-admin')
        role = Role.objects.create(name='Flow manager', scope=Scope.system)
        role.permissions.add(Permission.get_permissions(Scope.system).get(
            content_type__app_label='tickets', codename='delete_ticketflow',
        ))
        cls.user.system_roles.add(role)

    def setUp(self):
        self.enterContext(tmp_to_org(Organization.default()))
        self.client.force_authenticate(self.user)
        self.client.credentials(HTTP_X_JMS_ORG=Organization.DEFAULT_ID)
        self.local = TicketFlow.objects.create(name='Local', type=TicketType.general)
        with tmp_to_root_org():
            self.global_flow = TicketFlow.objects.create(
                name='Global', type=TicketType.login_confirm, org_id=Organization.ROOT_ID,
            )

    def test_delete_permission_is_required(self):
        self.client.force_authenticate(User.objects.create(username='flow-viewer'))
        self.assertEqual(self.client.delete(f'{self.url}{self.local.pk}/').status_code, 403)
        self.assertEqual(self.client.delete(f'{self.url}?id__in={self.local.pk}').status_code, 403)
        self.assertTrue(TicketFlow.objects.filter(pk=self.local.pk).exists())

    def test_single_delete_preserves_ticket_and_restores_global_fallback(self):
        with tmp_to_root_org():
            fallback = TicketFlow.objects.create(
                org_id=Organization.ROOT_ID, type=self.local.type, name='Fallback',
            )
        ticket = Ticket.objects.create(flow=self.local, title='Existing ticket')
        step = TicketStep.objects.create(ticket=ticket)
        rule = ApprovalRule.objects.create()
        self.local.rules.add(rule)

        self.assertEqual(self.client.delete(f'{self.url}{self.local.pk}/').status_code, 204)
        self.assertFalse(ApprovalRule.objects.filter(pk=rule.pk).exists())
        ticket.refresh_from_db()
        self.assertIsNone(ticket.flow_id)
        self.assertEqual(ticket.ticket_steps.get(), step)
        self.assertIn(fallback, TicketFlow.get_org_related_flows())

    def test_bulk_delete_selected_flows_only_and_keep_shared_rules(self):
        second = TicketFlow.objects.create(name='Second')
        keep = TicketFlow.objects.create(name='Keep')
        unused, shared = ApprovalRule.objects.bulk_create([ApprovalRule(), ApprovalRule()])
        self.local.rules.add(unused, shared)
        second.rules.add(unused)
        keep.rules.add(shared)
        selected = {'resources': [str(self.local.pk), str(second.pk)]}
        response = self.client.post('/api/v1/common/resources/cache/', selected, format='json')
        self.assertEqual(response.status_code, 200)
        spm = response.data['spm']
        self.addCleanup(cache.delete, KEY_CACHE_RESOURCE_IDS.format(spm))

        self.assertEqual(self.client.delete(f'{self.url}?spm={spm}').status_code, 204)
        self.assertFalse(TicketFlow.objects.filter(pk__in=[self.local.pk, second.pk]).exists())
        self.assertFalse(ApprovalRule.objects.filter(pk=unused.pk).exists())
        self.assertEqual(keep.rules.get(), shared)

    def test_inherited_flow_blocks_single_and_entire_mixed_batch(self):
        self.assertEqual(self.client.delete(f'{self.url}{self.global_flow.pk}/').status_code, 403)
        batch = f'{self.url}?id__in={self.local.pk},{self.global_flow.pk}'
        self.assertEqual(self.client.delete(batch).status_code, 403)
        visible = TicketFlow.get_org_related_flows()
        self.assertIn(self.local, visible)
        self.assertIn(self.global_flow, visible)

    def test_bulk_delete_requires_explicit_selection(self):
        for suffix in ('', '?type=general', '?id__in=,', '?spm='):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.client.delete(self.url + suffix).status_code, 400)
        self.assertTrue(TicketFlow.objects.filter(pk=self.local.pk).exists())

    def test_root_can_delete_global_and_local_flows_together(self):
        self.client.credentials(HTTP_X_JMS_ORG=Organization.ROOT_ID)
        batch = f'{self.url}?id__in={self.global_flow.pk},{self.local.pk}'
        self.assertEqual(self.client.delete(batch).status_code, 204)
        with tmp_to_root_org():
            self.assertFalse(TicketFlow.objects.filter(pk__in=[self.global_flow.pk, self.local.pk]).exists())
