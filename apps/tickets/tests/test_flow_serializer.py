from unittest.mock import Mock, patch

from django.db.models import Prefetch
from django.test import SimpleTestCase, TestCase

from orgs.models import Organization
from orgs.utils import tmp_to_org, tmp_to_root_org
from tickets.const import TicketType
from tickets.models import ApprovalRule, TicketFlow
from tickets.serializers.flow import (
    TicketFlowApproveSerializer, TicketFlowOptionSerializer, TicketFlowSerializer,
)
from users.models import User


class TicketFlowApproveSerializerTestCase(SimpleTestCase):
    def setUp(self):
        self.users = {
            'type': 'attrs',
            'attrs': [
                {
                    'name': 'username',
                    'match': 'exact',
                    'value': 'no-matching-approver',
                }
            ],
        }

    @patch('tickets.serializers.flow.get_current_org_id')
    @patch('tickets.serializers.flow.ApprovalRule.get_assignees')
    def test_rejects_rule_without_matching_approvers(
            self, get_assignees, get_current_org_id
    ):
        queryset = Mock()
        queryset.exists.return_value = False
        get_assignees.return_value = queryset

        serializer = TicketFlowApproveSerializer(data={'users': self.users})

        self.assertFalse(serializer.is_valid())
        self.assertIn('users', serializer.errors)
        self.assertIn('No approvers matched', str(serializer.errors['users']))
        get_assignees.assert_called_once_with(org_id=get_current_org_id.return_value)

    @patch('tickets.serializers.flow.get_current_org_id')
    @patch('tickets.serializers.flow.ApprovalRule.get_assignees')
    def test_accepts_rule_with_matching_approvers(
            self, get_assignees, get_current_org_id
    ):
        queryset = Mock()
        queryset.exists.return_value = True
        get_assignees.return_value = queryset

        serializer = TicketFlowApproveSerializer(data={'users': self.users})

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data['users'], self.users)
        get_assignees.assert_called_once_with(org_id=get_current_org_id.return_value)


class TicketFlowOrganizationTestCase(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.user, = User.objects.bulk_create([
            User(username='flow-reviewer', name='Reviewer', email='reviewer@example.com'),
        ])
        cls.org = Organization.default()
        cls.org.add_member(cls.user)

    def test_local_flows_replace_all_global_flows_of_the_same_type(self) -> None:
        with tmp_to_root_org():
            inherited = TicketFlow.objects.create(org_id=Organization.ROOT_ID, type=TicketType.general)
            named = TicketFlow.objects.create(org_id=Organization.ROOT_ID, type=TicketType.general, name='Global')
            other = TicketFlow.objects.create(org_id=Organization.ROOT_ID, type=TicketType.login_confirm)

        with tmp_to_org(Organization.DEFAULT_ID):
            first = TicketFlow.objects.create(type=TicketType.general, name='Finance')
            second = TicketFlow.objects.create(type=TicketType.general, name='Operations')
            visible = TicketFlow.get_org_related_flows()
            self.assertCountEqual(visible.filter(type=TicketType.general), [first, second])
            self.assertIn(other, visible)
            self.assertEqual(TicketFlowSerializer(first).data['name'], first.name)

        with tmp_to_root_org():
            local = TicketFlow.get_org_related_flows(Organization.DEFAULT_ID)
            self.assertCountEqual(local.filter(type=TicketType.general), [first, second])
            fallback = TicketFlow.get_org_related_flows(Organization.SYSTEM_ID)
            self.assertCountEqual(fallback.filter(type=TicketType.general), [inherited, named])
            self.assertCountEqual(
                TicketFlow.get_org_related_flows().filter(type=TicketType.general),
                [inherited, named, first, second],
            )

    def test_editing_unnamed_global_flow_creates_one_local_flow(self) -> None:
        with tmp_to_root_org():
            flow = TicketFlow.objects.create(
                org_id=Organization.ROOT_ID, type=TicketType.apply_asset, approval_level=2,
            )
            first = ApprovalRule.objects.create(level=1, users={'type': 'all'})
            second = ApprovalRule.objects.create(level=2, users={'type': 'ids', 'ids': [str(self.user.pk)]})
            flow.rules.add(first, second)
            flow.cc_users.add(self.user)

        with tmp_to_org(self.org):
            inherited = TicketFlow.get_org_related_flows().prefetch_related(
                Prefetch('rules', queryset=ApprovalRule.objects.order_by('-level'))
            ).get(pk=flow.pk)
            data = TicketFlowSerializer(inherited).data
            self.assertEqual(data['name'], TicketType.apply_asset.label)
            self.assertEqual(TicketFlowOptionSerializer(inherited).data['name'], data['name'])
            self.assertEqual([rule['level'] for rule in data['rules']], [1, 2])
            serializer = TicketFlowSerializer(inherited, data=data)
            self.assertTrue(serializer.is_valid(), serializer.errors)
            local = serializer.save()
            self.assertNotEqual(local.pk, flow.pk)
            self.assertEqual(str(local.org_id), Organization.DEFAULT_ID)
            self.assertEqual(TicketFlowSerializer(local).data['rules'], data['rules'])
            self.assertEqual(local.cc_users.get(), self.user)

            visible = TicketFlow.get_org_related_flows().get(type=TicketType.apply_asset)
            self.assertEqual(visible, local)
            data['name'] = 'Renamed'
            serializer = TicketFlowSerializer(visible, data=data)
            self.assertTrue(serializer.is_valid(), serializer.errors)
            self.assertEqual(serializer.save().pk, local.pk)
            self.assertEqual(TicketFlow.get_org_related_flows().get(type=TicketType.apply_asset).name, 'Renamed')

        with tmp_to_root_org():
            flow.refresh_from_db()
            self.assertEqual(flow.name, '')
            self.assertCountEqual(flow.rules.all(), [first, second])

    def test_partial_edits_preserve_flow_type_and_omitted_approval_settings(self) -> None:
        with tmp_to_root_org():
            flow = TicketFlow.objects.create(org_id=Organization.ROOT_ID, type=TicketType.general)
            flow.rules.add(ApprovalRule.objects.create(users={'type': 'all'}))
            flow.cc_users.add(self.user)

        with tmp_to_org(self.org):
            serializer = TicketFlowSerializer(flow, data={'name': 'Custom'}, partial=True)
            self.assertTrue(serializer.is_valid(), serializer.errors)
            serializer.save()
            local = TicketFlow.get_org_related_flows().get(type=TicketType.general)
            self.assertNotEqual(local.pk, flow.pk)
            self.assertEqual(local.cc_users.get(), self.user)
            rule = local.rules.get()
            self.assertEqual(rule.users.value, {'type': 'all'})

            serializer = TicketFlowSerializer(local, data={'cc_users': []}, partial=True)
            self.assertTrue(serializer.is_valid(), serializer.errors)
            updated = serializer.save()
            self.assertEqual(updated.pk, local.pk)
            self.assertFalse(updated.cc_users.exists())
            self.assertEqual(updated.rules.get(), rule)

            serializer = TicketFlowSerializer(local, data={'approval_level': 2}, partial=True)
            self.assertFalse(serializer.is_valid())
            self.assertIn('rules', serializer.errors)
