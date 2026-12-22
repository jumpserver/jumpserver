import json
import time
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch
from uuid import uuid4

from django.test import Client, override_settings
from django.utils.translation import gettext, override

from common.sdk.im.mixin import BaseRequest
from notifications.backends import BACKEND
from notifications.models import UserMsgSubscription
from notifications.notifications import Message
from orgs.utils import tmp_to_org
from tickets.chat import cards, channels, delivery, protocol
from tickets.models import ApprovalTask, Ticket, TicketChatCard, Workflow
from tickets.notifications import TicketAppliedToAssigneeMessage
from tickets.plugins import get_ticket_plugin
from tickets.tests import test_workflow as wf
from tickets.workflow.business import submit_ticket
from tickets.workflow.engine import WorkflowEngine
from tickets.workflow.publication import publish_workflow
from users.models import User

CHANNELS = ('wecom', 'feishu', 'lark', 'dingtalk', 'slack')


@override_settings(
    XPACK_LICENSE_IS_VALID=True,
    AUTH_WECOM=True, WECOM_CORPID='corp', WECOM_BOT_ID='bot', WECOM_BOT_SECRET='bot-key',
    AUTH_FEISHU=True, FEISHU_APP_ID='feishu', FEISHU_APP_SECRET='feishu-key',
    AUTH_LARK=True, LARK_APP_ID='lark', LARK_APP_SECRET='lark-key',
    AUTH_DINGTALK=True, DINGTALK_APPKEY='ding', DINGTALK_APPSECRET='ding-key', DINGTALK_CARD_TEMPLATE_ID='template',
    AUTH_SLACK=True, SLACK_CLIENT_ID='slack', SLACK_APP_TOKEN='app', SLACK_BOT_TOKEN='bot',
    **{channel.upper() + '_TICKET_APPROVAL': True for channel in CHANNELS},
)
class ChatApprovalTests(wf.WorkflowFixture):
    def setUp(self) -> None:
        self.license_check = self.enterContext(patch.object(channels, 'check_license', return_value=True))
        for channel in CHANNELS:
            key = 'ticket-chat:status:' + channels.fingerprint(channel)
            channels.cache.set(key, 'connected', 120)
            self.addCleanup(channels.cache.delete, key)
        self.client = Client(enforce_csrf_checks=True)
        self.enterContext(tmp_to_org(self.org))
        User.objects.filter(pk=self.alice.pk).update(**{channel + '_id': 'employee' for channel in CHANNELS})
        self.alice.refresh_from_db()

    def task(self, levels: int = 1, context: dict | None = None) -> ApprovalTask:
        flow = Workflow.objects.create(name=str(uuid4()), type='general')
        publish_workflow(flow, wf.approval_definition([self.alice], levels=levels))
        flow.refresh_from_db()
        flow.enabled = True
        flow.save(update_fields=['enabled'])
        ticket = Ticket.objects.create(title='Ticket', applicant=self.applicant, org_id=self.org.id, workflow=flow)
        instance = WorkflowEngine().start(ticket, flow, context) if context else submit_ticket(ticket)
        return ApprovalTask.objects.get(node_instance__instance=instance)

    def click(self, card: TicketChatCard, decision: str, actor: str = 'employee') -> protocol.Click:
        channel = card.channel
        if channel == 'wecom':
            click = protocol.wecom({'msgtype': 'event', 'aibotid': 'bot', 'from': {'userid': actor, 'corpid': 'corp'},
                'event': {'eventtype': 'template_card_event',
                          'template_card_event': {'task_id': str(card.pk), 'event_key': decision}}})
        elif channel == 'slack':
            click = protocol.slack({'type': 'block_actions', 'user': {'id': actor},
                'container': {'message_ts': card.message_id, 'channel_id': card.conversation},
                'actions': [{'action_id': decision, 'value': str(card.pk)}]})
        elif channel == 'dingtalk':
            params = {'decision': cards.ding_params(card, '', '', '', 'pending')[decision]}
            click = protocol.dingtalk({'type': 'actionCallback', 'userId': actor, 'outTrackId': str(card.pk),
                    'content': json.dumps({'cardPrivateData': {'params': params}})})
        else:
            data = {'header': {'event_type': 'card.action.trigger', 'app_id': channel, 'tenant_key': 'tenant',
                               'create_time': str(time.time_ns() // 1000)},
                    'event': {'operator': {'user_id': actor, 'tenant_key': 'tenant'},
                              'action': {'value': {'card': str(card.pk), 'decision': decision}},
                              'context': {'open_message_id': card.message_id}}}
            click = protocol.lark(data, channel)
        assert click is not None
        return click

    def submit(self, card: TicketChatCard, decision: str) -> None:
        channel = card.channel
        card_id = delivery.record_click(channel, self.click(card, decision), channels.fingerprint(channel))
        if channel == 'wecom':
            result = delivery.bot_result(card_id)
            assert result
            body, state = result
            self.assertEqual(body['template_card']['card_type'], 'text_notice')
            delivery.bot_updated(card_id, state)
        else:
            delivery.process_click.run(card_id)

    def test_five_channels_only_the_recipient_can_apply_the_decision_once(self) -> None:
        for channel in CHANNELS:
            with self.subTest(channel=channel), tmp_to_org(self.org):
                task = self.task()
                decision = 'reject' if channel in ('feishu', 'dingtalk') else 'approve'
                expected = 'rejected' if decision == 'reject' else 'approved'
                result = {'message_id': 'message', 'conversation': 'dm'}
                with patch.object(cards, 'publish', return_value=result) as send:
                    self.assertTrue(delivery.deliver(str(task.pk), channel, [self.alice.pk]))
                    self.assertTrue(delivery.deliver(str(task.pk), channel, [self.alice.pk]))
                    if channel == 'wecom':
                        send.assert_not_called()
                        pending = delivery.claim_bot_card()
                        assert pending
                        delivery.bot_sent(pending[0], True)
                    else:
                        send.assert_called_once()
                card = TicketChatCard.objects.get(task=task, channel=channel)
                with patch.object(delivery.process_click, 'delay', side_effect=delivery.process_click.run), \
                     patch.object(delivery.sync_task_cards, 'delay', side_effect=delivery.sync_task_cards.run), \
                     patch('tickets.workflow.business.deliver_event'), patch.object(cards, 'publish') as edit:
                    with self.assertRaises(ValueError):
                        delivery.record_click(channel, self.click(card, decision), 'stale-credentials')
                    with self.assertRaises(ValueError):
                        delivery.record_click(channel, self.click(card, decision, 'someone-else'), channels.fingerprint(channel))
                    with self.captureOnCommitCallbacks(execute=True):
                        self.submit(card, decision)
                    self.submit(card, decision)
                    task.refresh_from_db()
                    card.refresh_from_db()
                    self.assertEqual(task.state, expected)
                    self.assertEqual(card.updated_state, expected)
                    self.assertEqual(edit.call_count, 0 if channel == 'wecom' else 1)
                    instance = task.node_instance.instance
                    self.assertEqual(instance.events.filter(type='approval.' + expected, actor=self.alice).count(), 1)

    def test_login_alone_does_not_start_listener_or_register_http_callback(self) -> None:
        with override_settings(FEISHU_TICKET_APPROVAL=False):
            self.assertFalse(channels.fingerprint('feishu'))
            self.assertEqual(channels.status('feishu'), 'disabled')
        with override_settings(WECOM_BOT_SECRET=''):
            self.assertEqual(channels.status('wecom'), 'unconfigured')
        self.assertEqual(self.client.get('/api/v1/tickets/callbacks/feishu/').status_code, 404)

    def test_invalid_license_disables_all_cards_even_with_cached_connections(self) -> None:
        signatures = {channel: channels.fingerprint(channel) for channel in CHANNELS}
        with override_settings(XPACK_LICENSE_IS_VALID=False):
            for channel, signature in signatures.items():
                with self.subTest(channel=channel):
                    self.assertTrue(signature)
                    self.assertFalse(channels.fingerprint(channel))
                    self.assertEqual(channels.status(channel), 'disabled')
                    self.assertFalse(delivery.deliver(str(uuid4()), channel, [self.alice.pk]))
                    with self.assertRaises(ValueError):
                        delivery.record_click(channel, protocol.Click(uuid4(), 'employee', 'approve'), signature)

    def test_queued_vote_is_discarded_on_expiry_even_with_a_stale_license_flag(self) -> None:
        task = self.task()
        card = TicketChatCard.objects.create(task=task, channel='slack', application=channels.application('slack'),
                                            recipient='employee', message_id='ts', conversation='dm')
        delivery.record_click('slack', self.click(card, 'approve'), channels.fingerprint('slack'))
        self.license_check.return_value = False
        delivery.process_click.run(str(card.pk))
        card.refresh_from_db()
        self.assertIsNone(card.pending_click)
        self.license_check.return_value = True
        delivery.process_click.run(str(card.pk))
        task.refresh_from_db()
        self.assertEqual(task.state, 'pending')

    def test_pending_click_survives_broker_failure_and_rechecks_credentials(self) -> None:
        task = self.task()
        card = TicketChatCard.objects.create(task=task, channel='slack', application=channels.application('slack'),
                                            recipient='employee', message_id='ts', conversation='dm')
        for action in ('approve', 'reject'):
            delivery.record_click('slack', self.click(card, action), channels.fingerprint('slack'))
        card.refresh_from_db()
        self.assertEqual(card.pending_click['action'], 'approve')
        with override_settings(SLACK_APP_TOKEN='rotated'), patch.object(
                delivery.process_click, 'delay', side_effect=delivery.process_click.run):
            delivery.recover('slack')
        card.refresh_from_db()
        task.refresh_from_db()
        self.assertIsNone(card.pending_click)
        self.assertEqual(task.state, 'pending')

    def test_reconcile_updates_original_after_missed_web_decision(self) -> None:
        task = self.task()
        card = TicketChatCard.objects.create(task=task, channel='slack', application=channels.application('slack'),
                                            recipient='employee', message_id='ts', conversation='dm', updated_state='pending')
        WorkflowEngine().approve(task, self.alice)
        with patch.object(delivery.sync_task_cards, 'delay', side_effect=delivery.sync_task_cards.run), \
             patch.object(cards, 'publish') as publish:
            delivery.recover('slack')
            delivery.recover('slack')
            publish.assert_called_once()
            self.assertTrue(publish.call_args.kwargs['update'])
        card.refresh_from_db()
        self.assertEqual(card.updated_state, 'approved')

    def test_web_approval_refreshes_cards_without_voting_on_next_step(self) -> None:
        task = self.task(levels=2)
        with patch.object(cards, 'publish', return_value={'message_id': 'ts', 'conversation': 'dm'}):
            self.assertTrue(delivery.deliver(str(task.pk), 'slack', [self.alice.pk]))
        card = TicketChatCard.objects.get(task=task)
        with patch.object(delivery.sync_task_cards, 'delay', side_effect=delivery.sync_task_cards.run), \
             patch('tickets.workflow.business.deliver_event'), patch.object(cards, 'publish') as edit:
            with self.captureOnCommitCallbacks(execute=True):
                WorkflowEngine().approve(task, self.alice)
            edit.assert_called_once()
            delivery.apply_decision(str(card.pk), str(self.alice.pk), 'approve', channels.fingerprint('slack'))
        self.assertEqual(ApprovalTask.objects.filter(node_instance__instance=task.node_instance.instance,
                                                   state='pending').count(), 1)

    def test_fallback_for_unverified_channel_and_changed_resources(self) -> None:
        task = self.task()
        with patch.object(cards, 'publish') as publish, override_settings(WECOM_TICKET_APPROVAL=False):
            self.assertFalse(delivery.deliver(str(task.pk), 'wecom', [self.alice.pk]))
            task = self.task(context={'resource_revision': 1})
            self.assertFalse(delivery.deliver(str(task.pk), 'slack', [self.alice.pk]))
            publish.assert_not_called()

    def test_outbound_cards_and_edits_use_original_provider_identifiers(self) -> None:
        task = self.task()
        self.enterContext(patch.object(BaseRequest, 'init_access_token', lambda client: setattr(client, 'access_token', 'test')))
        for channel in set(CHANNELS) - {'wecom'}:
            with self.subTest(channel=channel):
                card = TicketChatCard.objects.create(task=task, channel=channel, application=channels.application(channel),
                                                    recipient='employee', message_id='message', conversation='dm')
                returns = {'slack': {'ok': True, 'channel': 'dm', 'ts': 'message'},
                           'dingtalk': {'success': True, 'result': {'deliverResults': [{'success': True}]}},
                           'feishu': {'code': 0, 'data': {'message_id': 'message'}},
                           'lark': {'code': 0, 'data': {'message_id': 'message'}}}
                response = Mock(status_code=200, content=b'{}')
                response.json.return_value = returns[channel]
                send_method = 'request' if channel == 'dingtalk' else 'post'
                with patch('requests.' + send_method, return_value=response) as send, \
                     patch('requests.patch', return_value=response) as edit:
                    args = (card, 'Ticket 42', 'Review details', 'https://example.test/ticket/')
                    result = cards.publish(*args, 'pending', update=False)
                    self.assertEqual(result['message_id'], str(card.pk) if channel == 'dingtalk' else 'message')
                    payload = (json.loads(send.call_args.kwargs['data']) if channel in ('feishu', 'lark')
                               else send.call_args.kwargs['json'])
                    if channel == 'slack':
                        self.assertEqual(payload['blocks'][-1]['elements'][0]['value'], str(card.pk))
                    elif channel == 'dingtalk':
                        self.assertEqual(payload['openSpaceId'], 'dtv1.card//IM_ROBOT.employee')
                        self.assertEqual(payload['callbackType'], 'STREAM')
                        self.assertNotIn('callbackRouteKey', payload)
                    else:
                        self.assertEqual(json.loads(payload['content'])['elements'][-1]['actions'][0]['value']['card'],
                                         str(card.pk))
                        self.assertEqual(payload['receive_id'], 'employee')
                    cards.publish(*args, 'approved', update=True)
                    if channel in ('feishu', 'lark'):
                        self.assertTrue(edit.call_args.args[0].endswith('/message'))
                        edited = json.loads(edit.call_args.kwargs['data'])
                        self.assertEqual(len(json.loads(edited['content'])['elements'][-1]['actions']), 1)
                    else:
                        updated = send.call_args.kwargs['json']
                        if channel == 'slack':
                            self.assertEqual((updated['channel'], updated['ts']), ('dm', 'message'))
                            self.assertEqual(len(updated['blocks'][-1]['elements']), 1)
                        else:
                            self.assertEqual(updated['outTrackId'], str(card.pk))
                            self.assertEqual(updated['cardData']['cardParamMap']['state'], 'approved')

    def test_wecom_send_failure_after_click_does_not_send_a_link(self) -> None:
        task = self.task()
        self.assertTrue(delivery.deliver(str(task.pk), 'wecom', [self.alice.pk]))
        self.assertIsNotNone(delivery.claim_bot_card())
        card = TicketChatCard.objects.get(task=task)
        card_id = delivery.record_click('wecom', self.click(card, 'approve'), channels.fingerprint('wecom'))
        with patch('notifications.backends.wecom.Client') as client:
            delivery.bot_sent(card_id, False)
            client.assert_not_called()
        card.refresh_from_db()
        self.assertEqual(card.message_id, card_id)
        self.assertEqual(card.updated_state, 'pending')

    def test_wecom_repeated_send_failure_sends_one_link(self) -> None:
        task = self.task()
        self.assertTrue(delivery.deliver(str(task.pk), 'wecom', [self.alice.pk]))
        pending = delivery.claim_bot_card()
        assert pending
        with patch('notifications.backends.wecom.Client') as client:
            delivery.bot_sent(pending[0], False)
            delivery.bot_sent(pending[0], False)
            client.return_value.send_text.assert_called_once()
        self.assertEqual(TicketChatCard.objects.get(task=task).updated_state, 'failed')

    def test_wecom_review_receipt_cannot_overwrite_a_final_decision(self) -> None:
        task = self.task()
        card = TicketChatCard.objects.create(task=task, channel='wecom', recipient='employee',
                                             message_id='sent', updated_state='pending')
        card_id = str(card.pk)
        delivery.bot_updated(card_id, 'review_required')
        card.refresh_from_db()
        self.assertEqual(card.updated_state, 'review_required')
        WorkflowEngine().approve(task, self.alice)
        delivery.bot_updated(card_id, 'approved')
        delivery.bot_updated(card_id, 'review_required')
        card.refresh_from_db()
        self.assertEqual(card.updated_state, 'approved')

    def test_wecom_click_after_missing_receipt_gets_latest_web_result(self) -> None:
        task = self.task()
        self.assertTrue(delivery.deliver(str(task.pk), 'wecom', [self.alice.pk]))
        pending = delivery.claim_bot_card()
        self.assertIsNotNone(pending)
        self.assertIsNone(delivery.claim_bot_card())
        card = TicketChatCard.objects.get(task=task)
        WorkflowEngine().reject(task, self.alice)
        self.submit(card, 'approve')
        delivery.bot_sent(str(card.pk), True)
        card.refresh_from_db()
        self.assertEqual(card.updated_state, 'rejected')
        self.assertEqual(card.task.state, 'rejected')

    def test_notification_worker_falls_back_to_original_payload(self) -> None:
        payload = {'slack': {'subject': 'Ticket', 'message': 'Details link', 'approval_task_id': str(uuid4())}}
        with patch.object(delivery, 'deliver', return_value=False), patch.object(BACKEND.SLACK.client, 'send_msg') as send:
            Message.send_msg([self.alice.pk], payload)
            send.assert_called_once()
            self.assertEqual(send.call_args.kwargs, {'subject': 'Ticket', 'message': 'Details link'})
        self.assertIn('approval_task_id', payload['slack'])

    def test_feishu_retries_only_the_same_interactive_card(self) -> None:
        task = self.task()
        payload = {'feishu': {'subject': 'Ticket', 'message': 'Details', 'approval_task_id': str(task.pk)}}
        with patch.object(cards, 'publish', side_effect=[TimeoutError(), {'message_id': 'sent'}]) as publish, \
             patch.object(BACKEND.FEISHU.client, 'send_msg') as regular, patch.object(delivery.retry_delivery, 'apply_async') as retry:
            for _ in range(3):
                Message.send_msg([self.alice.pk], payload)
            regular.assert_not_called()
            retry.assert_called_once()
            self.assertEqual(publish.call_count, 2)
            self.assertEqual(publish.call_args_list[0].args[0].pk, publish.call_args_list[1].args[0].pk)
            self.assertEqual(TicketChatCard.objects.get(task=task).message_id, 'sent')

    def test_card_field_budgets_preserve_later_fields_and_mark_only_clipped_values(self) -> None:
        fields = [('资产', '长' * 121), ('账号', 'audit_ro'), ('命令', '查' * 120), ('说明', '原文…')]
        text = cards.field_summary(fields, 2900)
        self.assertEqual(text.splitlines(), ['资产: ' + '长' * 119 + '…', '账号: audit_ro', '命令: ' + '查' * 120, '说明: 原文…'])
        text = cards.field_summary(fields, 160)
        self.assertLessEqual(len(text), 160)
        self.assertIn('账号: audit_ro', text)
        self.assertTrue(text.endswith('说明: 原文…'))
        for budget in (160, 2900):
            text = cards.field_summary([('非常长的标签' * 25, '😀' * 800)] * 600, budget)
            self.assertLessEqual(len(text), budget)
            self.assertTrue(text.endswith('…'))

    def test_truncated_ticket_fields_stay_on_one_card_for_each_channel(self) -> None:
        self.enterContext(patch.object(BaseRequest, 'init_access_token', lambda client: setattr(client, 'access_token', 'test')))
        items = [{'title': 'Targets', 'value': '😀' * 3000}, {'title': 'Account', 'value': 'audit_ro'}]
        self.enterContext(patch.object(TicketAppliedToAssigneeMessage, 'spec_items', new_callable=PropertyMock, return_value=items))
        for channel in CHANNELS:
            with self.subTest(channel=channel), tmp_to_org(self.org):
                task = self.task()
                ticket = task.node_instance.instance.ticket
                Ticket.objects.filter(pk=ticket.pk).update(comment='多' * 4000)
                response = Mock(status_code=200, content=b'{}')
                response.json.return_value = {
                    'code': 0, 'ok': True, 'errcode': 0, 'msgid': 'one-card', 'response_code': 'response',
                    'channel': 'dm', 'ts': 'one-card', 'data': {'message_id': 'one-card'},
                    'result': {'deliverResults': [{'success': True}]},
                }
                method = 'request' if channel == 'dingtalk' else 'post'
                with patch('requests.' + method, return_value=response) as send:
                    for _ in range(2):
                        self.assertTrue(delivery.deliver(str(task.pk), channel, [self.alice.pk]))
                if channel == 'wecom':
                    send.assert_not_called()
                    pending = delivery.claim_bot_card()
                    assert pending
                    template = pending[1]['template_card']
                    delivery.bot_sent(pending[0], True)
                else:
                    send.assert_called_once()
                card = TicketChatCard.objects.get(task=task, channel=channel)
                self.assertEqual(card.updated_state, 'pending')
                url = TicketAppliedToAssigneeMessage(self.alice, ticket, task.pk).get_ticket_detail_url()
                if channel in ('lark', 'feishu'):
                    body = send.call_args.kwargs['data']
                    self.assertLess(len(body), 30 * 1024)
                    content = json.loads(json.loads(body)['content'])
                    details = content['elements'][0]['text']['content']
                    buttons = content['elements'][-1]['actions']
                    self.assertEqual([b['value']['decision'] for b in buttons[:-1]], ['approve', 'reject'])
                    self.assertEqual(buttons[-1]['url'], url)
                elif channel == 'wecom':
                    self.assertEqual(template['quote_area']['quote_text'], '多' * 55 + '…')
                    rows = template['horizontal_content_list']
                    self.assertEqual(rows[0]['value'], '😀' * 29 + '…')
                    self.assertEqual(rows[1], {'keyname': 'Account', 'value': 'audit_ro'})
                    buttons = template['button_list']
                    self.assertEqual([b['key'] for b in buttons[:-1]], ['approve', 'reject'])
                    self.assertEqual(buttons[-1], {'text': gettext('Detail'), 'type': 1, 'url': url, 'style': 2})
                    continue
                elif channel == 'slack':
                    blocks = send.call_args.kwargs['json']['blocks']
                    details = blocks[1]['text']['text']
                    buttons = blocks[-1]['elements']
                    self.assertEqual([b['action_id'] for b in buttons], ['approve', 'reject', 'ticket_details'])
                    self.assertEqual(buttons[-1]['url'], url)
                else:
                    params = send.call_args.kwargs['json']['cardData']['cardParamMap']
                    details = params['details']
                    self.assertEqual((params['state'], params['url']), ('pending', url))
                self.assertIn('…', details)
                self.assertTrue(details.endswith('Account: audit_ro'))
                self.assertLessEqual(len(details), 2900)
                if channel in ('lark', 'feishu'):
                    decision, expected = ('approve', 'approved') if channel == 'feishu' else ('reject', 'rejected')
                    with patch('tickets.workflow.business.deliver_event'), \
                         patch.object(delivery.process_click, 'delay', side_effect=delivery.process_click.run), \
                         patch.object(delivery.sync_task_cards, 'delay', side_effect=delivery.sync_task_cards.run), \
                         patch('requests.patch', return_value=response) as edit, self.captureOnCommitCallbacks(execute=True):
                        self.submit(card, decision)
                    task.refresh_from_db()
                    self.assertEqual(task.state, expected)
                    edit.assert_called_once()
                    updated = json.loads(json.loads(edit.call_args.kwargs['data'])['content'])
                    self.assertTrue(edit.call_args.args[0].endswith('/one-card'))
                    self.assertEqual(updated['elements'][0]['text']['content'], details)
                    self.assertEqual([b['url'] for b in updated['elements'][-1]['actions']], [url])
                    self.assertEqual(updated['header']['template'], 'green' if decision == 'approve' else 'red')

    def test_asset_login_summary_keeps_each_account_paired_with_its_asset(self) -> None:
        context = {'assets': [{'id': 'b', 'name': 'database', 'address': '192.0.2.2'},
                              {'id': 'a', 'name': 'web', 'address': '192.0.2.1'}],
                   'accounts': [{'asset_id': 'a', 'username': 'web_ro'},
                                {'asset_id': 'b', 'username': 'db_ro'}]}
        ticket = Ticket(type='login_asset_confirm', applicant=self.applicant, request_data={}, rel_snapshot={})
        with patch.object(Ticket, 'workflow_instance', SimpleNamespace(context=context)):
            items = get_ticket_plugin('login_asset_confirm').request_items(ticket)
            pairs = cards._wecom_fields(ticket, [])
            self.assertEqual([v for _, v in pairs], ['web (192.0.2.1)', 'web_ro', 'database (192.0.2.2)', 'db_ro'])
            context['accounts'] *= 2
            more = cards._wecom_fields(ticket, [])
            self.assertEqual(more[:4], pairs)
            self.assertEqual(more[-1][1], '… (+2)')
        targets = items[0]['value'].splitlines()
        self.assertEqual(len(targets), 2)
        self.assertIn('web (192.0.2.1)', targets[0])
        self.assertIn('web_ro', targets[0])
        self.assertIn('database (192.0.2.2)', targets[1])
        self.assertIn('db_ro', targets[1])

    def test_wecom_command_rows_survive_the_decision(self) -> None:
        ticket = self.task().node_instance.instance.ticket
        ticket.comment = 'Check server health'
        card = TicketChatCard(channel='wecom')
        items = [{'name': key, 'title': key, 'value': value} for key, value in [
            ('apply_run_user', str(ticket.applicant)), ('apply_run_asset', 'web (192.0.2.1)'),
            ('apply_run_account', 'audit_ro'), ('apply_run_command', 'uptime'), ('apply_from_session', str(uuid4())),
        ]]
        url = 'https://example.org/details'
        pending = cards.wecom_card(card, ticket, items, url, 'pending')
        result = cards.wecom_card(card, ticket, items, url, 'rejected')
        self.assertEqual([v['value'] for v in pending['horizontal_content_list']], ['web (192.0.2.1)', 'audit_ro', 'uptime'])
        self.assertEqual(pending['horizontal_content_list'], result['horizontal_content_list'])
        self.assertEqual(result['card_action']['url'], url)
        self.assertNotIn('button_list', result)

    def test_wecom_asset_with_optional_fields_keeps_expiry_and_actions(self) -> None:
        ticket = Ticket(type='apply_asset', applicant=self.applicant)
        names = ['apply_users', 'apply_nodes', 'apply_assets', 'apply_accounts', 'apply_protocols',
                 'apply_actions', 'apply_date_start', 'apply_date_expired']
        rows = cards._wecom_fields(ticket, [{'name': k, 'title': k, 'value': k} for k in names])
        self.assertEqual(len(rows), 6)
        self.assertEqual([v for _, v in rows[:5]], ['apply_users', 'apply_assets', 'apply_accounts',
                                                   'apply_actions', 'apply_date_expired'])
        self.assertEqual(rows[-1][1], '… (+3)')

    def test_card_result_labels_are_not_button_actions(self) -> None:
        with override('zh-hans'):
            self.assertEqual([cards.state_label(s) for s in ('pending', 'approved', 'rejected', 'expired')],
                             ['审批中', '已通过', '已拒绝', '已过期'])
            self.assertEqual(gettext('Reject'), '拒绝')

    def test_adjusted_or_already_completed_task_never_uses_an_old_decision(self) -> None:
        task = self.task(context={'resource_revision': 2})
        card = TicketChatCard.objects.create(task=task, channel='slack', application=channels.application('slack'),
                                            recipient='employee', message_id='ts', conversation='dm')
        with patch.object(delivery.sync_task_cards, 'delay', side_effect=delivery.sync_task_cards.run), \
             patch.object(cards, 'publish') as edit, self.captureOnCommitCallbacks(execute=True):
            delivery.apply_decision(str(card.pk), str(self.alice.pk), 'reject', channels.fingerprint('slack'))
        card.refresh_from_db()
        task.refresh_from_db()
        self.assertEqual(task.state, 'pending')
        self.assertEqual(card.updated_state, 'review_required')
        self.assertEqual(edit.call_args.args[-1], 'review_required')
        with patch.object(delivery.process_click, 'delay') as queue:
            with self.assertRaises(ValueError):
                self.submit(card, 'approve')
            queue.assert_not_called()

    def test_pending_notification_uses_only_the_subscribed_chat_channel(self) -> None:
        task = self.task()
        notice = TicketAppliedToAssigneeMessage(self.alice, task.node_instance.instance.ticket, task.pk)
        sub, _ = UserMsgSubscription.objects.update_or_create(user=self.alice, defaults={'receive_backends': ['slack']})
        with patch.object(cards, 'publish', return_value={'message_id': 'sent', 'conversation': 'dm'}) as send, \
             patch.object(BACKEND.SITE_MSG.client, 'send_msg') as site:
            notice.publish()
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0].channel, 'slack')
            self.assertTrue(TicketChatCard.objects.filter(task=task, message_id='sent').exists())
            sub.receive_backends = []
            sub.save(update_fields=['receive_backends'])
            notice.publish()
            self.assertEqual(send.call_count, 1)
            self.assertEqual(site.call_count, 2)
