from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from tickets.api.ticket import TicketViewSet
from tickets.plugins.actions import TicketAction
from tickets.plugins.download_replay.actions import DownloadReplay


class PluginActionTransactionTests(SimpleTestCase):
    def test_plugin_action_route_controls_its_own_transaction(self):
        view = TicketViewSet.as_view({'get': 'perform_action', 'post': 'perform_action'})
        self.assertEqual(getattr(view, '_non_atomic_requests', set()), {'default'})

        other = TicketViewSet.as_view({'get': 'list'})
        self.assertFalse(getattr(other, '_non_atomic_requests', set()))

    def test_actions_run_in_transaction_unless_disabled(self):
        self.assertTrue(TicketAction.atomic)
        self.assertFalse(DownloadReplay.atomic)

        for atomic in (True, False):
            handler = Mock(atomic=atomic)
            handler.execute.return_value = {}
            viewset = TicketViewSet()
            viewset._action_ticket = Mock(org_id='org')
            viewset.get_plugin_action = Mock(return_value=handler)
            viewset.check_object_permissions = Mock()
            with patch('tickets.api.ticket.transaction.atomic') as transaction_atomic, \
                    patch('tickets.api.ticket.tmp_to_org'):
                response = viewset.perform_action(Mock())
            self.assertEqual(transaction_atomic.called, atomic)
            handler.execute.assert_called_once()
            self.assertEqual(response['Cache-Control'], 'no-store')
