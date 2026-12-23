import base64
import hashlib
import hmac
import json
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.db import connection, transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIRequestFactory, force_authenticate

from audits.const import MODELS_NEED_RECORD
from audits.handler import OperatorLogHandler
from audits.utils import model_to_dict_for_operate_log
from notifications.api.notifications import SystemMsgSubscriptionViewSet
from notifications.api.webhook import WebhookDeliveryViewSet, WebhookViewSet
from notifications.models import Webhook, WebhookAttempt, WebhookDelivery
from notifications.tasks import clean_webhook_deliveries_period, recover_webhook_deliveries
from notifications.webhooks.client import WebhookRequestError, WebhookResponse
from notifications.webhooks.const import (
    AUTO_DISABLE_FAILURES, MAX_ATTEMPTS, DeliveryStatus, WebhookFormat,
)
from notifications.webhooks.delivery import (
    claim_delivery, deliver, enqueue_delivery, matching_webhooks, redeliver, send_test,
)
from notifications.webhooks.emit import emit_event
from notifications.webhooks.events import (
    PING, WebhookEventType, build_envelope, get_event_type,
    register_event_type,
)
from notifications.webhooks.formats import check_response, jumpserver_signature, prepare_request
from notifications.webhooks.security import (
    WebhookValidationError, mask_webhook_url, render_body_template, validate_body_template,
    validate_webhook_headers, validate_webhook_url,
)
from ops.celery.decorator import get_register_period_tasks
from orgs.models import Organization
from orgs.utils import set_current_org
from rbac.builtin import BuiltinRole
from settings.api.search import search_fields
from settings.serializers import CleaningSerializer, SettingsSerializer
from users.models import User

DETAIL_EVENT = get_event_type('test.command') or register_event_type(WebhookEventType(
    code='test.command', label=_('Test command'), category='test', category_label=_('Test'),
    detail_fields=('input',), summary_fields=(('asset', _('Asset')), ('input', _('Command'))),
))
SEND = 'notifications.webhooks.delivery.send_request'


def ok_response(status=200, body=b'{}'):
    return WebhookResponse(status=status, body=body, duration_ms=12)


def Target(**kwargs) -> Webhook:
    """An unsaved webhook for building requests."""
    values = {'format': WebhookFormat.JUMPSERVER, 'url': 'https://8.8.8.8/hook?token=abc'}
    values.update(kwargs)
    return Webhook(**values)


def command_envelope():
    return build_envelope(
        DETAIL_EVENT, org_id='org-1', org_name='Default',
        actor={'type': 'user', 'id': 'u1', 'username': 'alice', 'name': 'Alice'},
        resource={'type': 'session', 'id': 's1', 'name': 'web-01'},
        data={'asset': 'web-01', 'input': 'systemctl restart nginx'},
        detail_url='https://jms.example/ui/#/audit/sessions/s1',
    )


class WebhookSecurityTests(SimpleTestCase):
    def test_url_rules(self):
        self.assertEqual(validate_webhook_url('https://10.0.0.8/hook'), 'https://10.0.0.8/hook')
        for url in (
            'http://127.0.0.1/hook', 'http://169.254.169.254/latest', 'http://100.100.100.200/',
            'http://[::1]/hook', 'ftp://8.8.8.8/hook', 'https://user:pass@8.8.8.8/hook',
            'https://8.8.8.8/hook#frag', 'https://8.8.8.8:0/hook', 'not a url',
        ):
            with self.subTest(url=url), self.assertRaises(WebhookValidationError):
                validate_webhook_url(url)

    def test_masked_url_hides_tokens(self):
        self.assertEqual(
            mask_webhook_url('https://open.feishu.cn/open-apis/bot/v2/hook/secret-token'),
            'https://open.feishu.cn/***',
        )
        self.assertEqual(mask_webhook_url('http://10.0.0.8:8080/a?key=1'), 'http://10.0.0.8:8080/***')

    def test_reserved_and_unsafe_headers_are_rejected(self):
        self.assertEqual(validate_webhook_headers({'Authorization': 'Bearer x'}), {'Authorization': 'Bearer x'})
        for headers in (
            {'Host': 'evil'}, {'X-JMS-Signature': 'forged'}, {'X-Forwarded-For': '1.1.1.1'},
            {'X-Test': 'a\r\nInjected: 1'}, {'X-Test': '中文'}, {'bad name': 'x'}, [],
        ):
            with self.subTest(headers=headers), self.assertRaises(WebhookValidationError):
                validate_webhook_headers(headers)

    def test_body_template_only_reads_envelope_values(self):
        roots = ('type', 'data', 'org')
        template = {'kind': '{{ type }}', 'text': 'cmd={{ data.input }}', 'org': '{{ org }}'}
        validate_body_template(template, roots)
        rendered = render_body_template(template, {
            'type': 'test.command', 'data': {'input': 'ls'}, 'org': {'id': '1'},
        })
        self.assertEqual(rendered, {'kind': 'test.command', 'text': 'cmd=ls', 'org': {'id': '1'}})
        for invalid in (
            {'x': '{{ settings.SECRET_KEY }}'}, {'x': '{{ type|upper }}'},
            {'x': '{% if type %}y{% endif %}'}, {'{{ type }}': 'dynamic key'}, ['not', 'object'],
        ):
            with self.subTest(template=invalid), self.assertRaises(WebhookValidationError):
                validate_body_template(invalid, roots)


class WebhookFormatTests(SimpleTestCase):
    def test_jumpserver_format_sends_envelope_with_signature(self):
        envelope = command_envelope()
        request = prepare_request(Target(secret='s3cret', headers={'Authorization': 'Bearer x'}), envelope, 'd1')
        self.assertEqual(json.loads(request.content), envelope)
        headers = request.headers
        self.assertEqual(headers['X-JMS-Event'], 'test.command')
        self.assertEqual(headers['X-JMS-Event-ID'], envelope['id'])
        self.assertEqual(headers['X-JMS-Delivery-ID'], 'd1')
        self.assertEqual(headers['Authorization'], 'Bearer x')
        self.assertEqual(
            headers['X-JMS-Signature'],
            jumpserver_signature('s3cret', headers['X-JMS-Timestamp'], request.content),
        )
        unsigned = prepare_request(Target(), envelope)
        self.assertNotIn('X-JMS-Signature', unsigned.headers)

    def test_custom_format_renders_template(self):
        target = Target(format=WebhookFormat.CUSTOM, method='PUT', body_template={
            'event': '{{ type }}', 'title': '{{ type_label }}', 'who': '{{ actor.username }}',
        })
        request = prepare_request(target, command_envelope())
        self.assertEqual(request.method, 'PUT')
        self.assertEqual(json.loads(request.content), {
            'event': 'test.command', 'title': 'Test command', 'who': 'alice',
        })

    @override_settings(LANGUAGE_CODE='en')
    def test_feishu_bot_message_and_signature(self):
        target = Target(format=WebhookFormat.FEISHU, method='PUT', secret='bot-secret')
        request = prepare_request(target, command_envelope())
        self.assertEqual(request.method, 'POST')
        body = json.loads(request.content)
        self.assertEqual(body['msg_type'], 'post')
        post = body['content']['post']['en_us']
        self.assertIn('Test command', post['title'])
        text = json.dumps(post['content'], ensure_ascii=False)
        self.assertIn('alice', text)
        self.assertIn('systemctl restart nginx', text)
        self.assertIn('https://jms.example/ui/#/audit/sessions/s1', text)
        key = f"{body['timestamp']}\nbot-secret".encode()
        expected = base64.b64encode(hmac.new(key, b'', hashlib.sha256).digest()).decode()
        self.assertEqual(body['sign'], expected)

    def test_dingtalk_signature_is_added_to_the_url(self):
        target = Target(format=WebhookFormat.DINGTALK, url='https://8.8.8.8/robot/send?access_token=t', secret='ding')
        request = prepare_request(target, command_envelope())
        query = parse_qs(urlsplit(request.url).query)
        self.assertEqual(query['access_token'], ['t'])
        timestamp = query['timestamp'][0]
        digest = hmac.new(b'ding', f'{timestamp}\nding'.encode(), hashlib.sha256).digest()
        self.assertEqual(query['sign'][0], base64.b64encode(digest).decode())
        self.assertEqual(json.loads(request.content)['msgtype'], 'markdown')

    def test_wecom_and_slack_bodies(self):
        wecom = json.loads(prepare_request(Target(format=WebhookFormat.WECOM), command_envelope()).content)
        self.assertEqual(wecom['msgtype'], 'markdown')
        self.assertIn('alice', wecom['markdown']['content'])
        envelope = command_envelope()
        envelope['actor']['name'] = '<!channel>'
        slack = json.loads(prepare_request(Target(format=WebhookFormat.SLACK), envelope).content)
        self.assertIn('&lt;!channel&gt;', slack['text'])
        self.assertNotIn('<!channel>', slack['text'])

    def test_bot_error_codes_fail_despite_http_200(self):
        self.assertEqual(check_response(WebhookFormat.FEISHU, ok_response(body=b'{"code":0}')), (True, ''))
        ok, reason = check_response(WebhookFormat.FEISHU, ok_response(body=b'{"code":19021,"msg":"sign match fail"}'))
        self.assertFalse(ok)
        self.assertIn('19021', reason)
        self.assertFalse(check_response(WebhookFormat.DINGTALK, ok_response(body=b'{"errcode":310000}'))[0])
        self.assertFalse(check_response(WebhookFormat.WECOM, ok_response(body=b'not json'))[0])
        self.assertTrue(check_response(WebhookFormat.SLACK, ok_response(body=b'ok'))[0])
        self.assertFalse(check_response(WebhookFormat.JUMPSERVER, ok_response(status=500))[0])


@override_settings(XPACK_LICENSE_IS_VALID=True)
class WebhookTestCase(TestCase):
    def setUp(self):
        Organization.expire_orgs_mapping()
        self.org = Organization.default()
        set_current_org(self.org)
        self.factory = APIRequestFactory()
        self.admin = User.objects.create_superuser(
            username='webhook-admin', password='password', name='Webhook admin',
            email='webhook-admin@example.com',
        )
        self.admin.system_roles.add_role_system_admin()
        self.webhook = Webhook.objects.create(
            name='SOC', url='https://8.8.8.8/hook', events=[DETAIL_EVENT.code, PING.code],
        )

    def request(self, method, path, data=None, user=None, org=None):
        request = getattr(self.factory, method)(
            path, data=data or {}, format='json', HTTP_X_JMS_ORG=str((org or self.org).id),
        )
        force_authenticate(request, user=user or self.admin)
        return request

    def enqueue(self, webhook: Webhook | None = None, envelope: dict | None = None) -> WebhookDelivery:
        with self.captureOnCommitCallbacks(execute=False):
            delivery = enqueue_delivery(webhook or self.webhook, envelope or command_envelope())
        self.assertIsNotNone(delivery)
        assert delivery is not None
        return delivery


class WebhookDeliveryTests(WebhookTestCase):
    def test_success_records_attempt_and_resets_failures(self):
        Webhook.objects.filter(id=self.webhook.id).update(consecutive_failures=3)
        delivery = self.enqueue()
        with patch(SEND, return_value=ok_response(204)) as sender:
            deliver(delivery.id)
        sender.assert_called_once()
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, DeliveryStatus.SUCCESS)
        self.assertEqual(delivery.last_status_code, 204)
        self.assertIsNotNone(delivery.date_finished)
        attempt = delivery.attempts.get()
        self.assertEqual((attempt.number, attempt.result, attempt.duration), (1, 'success', 12))
        self.webhook.refresh_from_db()
        self.assertEqual(self.webhook.consecutive_failures, 0)
        self.assertIsNotNone(self.webhook.date_last_delivered)

    def test_details_are_removed_unless_enabled(self):
        delivery = self.enqueue()
        self.assertNotIn('input', delivery.payload['data'])
        self.assertEqual(delivery.payload['data']['asset'], 'web-01')
        self.webhook.include_details = True
        envelope = command_envelope()
        delivery = self.enqueue(envelope=envelope)
        self.assertEqual(delivery.payload['data']['input'], 'systemctl restart nginx')

    def test_same_event_is_queued_once_per_webhook(self):
        envelope = command_envelope()
        self.enqueue(envelope=envelope)
        with self.captureOnCommitCallbacks(execute=False):
            self.assertIsNone(enqueue_delivery(self.webhook, envelope))
        self.assertEqual(WebhookDelivery.objects.count(), 1)

    def test_enqueue_dispatches_after_commit(self):
        with patch('notifications.tasks.deliver_webhook.apply_async') as apply_async, \
                self.captureOnCommitCallbacks(execute=True):
            delivery = enqueue_delivery(self.webhook, command_envelope())
        assert delivery is not None
        apply_async.assert_called_once_with(args=(str(delivery.id),), countdown=0)

    def test_retryable_failure_schedules_next_attempt(self):
        delivery = self.enqueue()
        with patch(SEND, return_value=ok_response(503)), \
                patch('notifications.webhooks.delivery.dispatch_delivery') as dispatch, \
                self.captureOnCommitCallbacks(execute=True):
            deliver(delivery.id)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, DeliveryStatus.PENDING)
        self.assertEqual(delivery.attempt_count, 1)
        self.assertGreater(delivery.available_at, timezone.now() + timedelta(seconds=5))
        dispatch.assert_called_once_with(delivery.id, countdown=10)
        # Not due yet: a duplicate task does nothing.
        with patch(SEND) as sender:
            deliver(delivery.id)
        sender.assert_not_called()

    def test_client_errors_and_forbidden_targets_are_not_retried(self):
        for response, error in (
            (ok_response(404), None),
            (None, WebhookRequestError('forbidden', retryable=False)),
        ):
            delivery = self.enqueue()
            with self.subTest(response=response), patch(SEND, return_value=response, side_effect=error):
                deliver(delivery.id)
            delivery.refresh_from_db()
            self.assertEqual(delivery.status, DeliveryStatus.FAILED)
            self.assertEqual(delivery.attempt_count, 1)

    def test_attempt_limit_fails_delivery_and_counts_webhook_failure(self):
        delivery = self.enqueue()
        for _ in range(MAX_ATTEMPTS):
            WebhookDelivery.objects.filter(id=delivery.id).update(available_at=timezone.now())
            with patch(SEND, side_effect=WebhookRequestError('timeout')), \
                    patch('notifications.webhooks.delivery.dispatch_delivery'):
                deliver(delivery.id)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, DeliveryStatus.FAILED)
        self.assertEqual(delivery.attempts.count(), MAX_ATTEMPTS)
        self.assertEqual(delivery.last_reason, 'timeout')
        self.webhook.refresh_from_db()
        self.assertEqual(self.webhook.consecutive_failures, 1)

    def test_repeated_failures_disable_webhook_and_notify(self):
        Webhook.objects.filter(id=self.webhook.id).update(consecutive_failures=AUTO_DISABLE_FAILURES - 1)
        delivery = self.enqueue()
        with patch(SEND, return_value=ok_response(400)), \
                patch('notifications.notifications.WebhookDisabledMessage.publish_async') as publish, \
                self.captureOnCommitCallbacks(execute=True):
            deliver(delivery.id)
        self.webhook.refresh_from_db()
        self.assertFalse(self.webhook.is_active)
        self.assertIn(str(AUTO_DISABLE_FAILURES), self.webhook.disabled_reason)
        publish.assert_called_once()
        # Pending deliveries of a disabled webhook are not sent.
        delivery = self.enqueue()
        with patch(SEND) as sender:
            deliver(delivery.id)
        sender.assert_not_called()
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, DeliveryStatus.FAILED)

    def test_expired_delivery_and_invalid_license_are_not_sent(self) -> None:
        delivery = self.enqueue()
        WebhookDelivery.objects.filter(id=delivery.id).update(expires_at=timezone.now())
        with patch(SEND) as sender:
            deliver(delivery.id)
        sender.assert_not_called()
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, DeliveryStatus.FAILED)
        self.assertEqual(delivery.last_reason, 'Delivery deadline reached.')

        delivery = self.enqueue()
        WebhookDelivery.objects.filter(pk=delivery.pk).update(attempt_count=1)
        with override_settings(XPACK_LICENSE_IS_VALID=False), patch(SEND) as sender:
            deliver(delivery.id)
        sender.assert_not_called()
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, DeliveryStatus.FAILED)
        self.assertFalse(delivery.attempts.exists())
        self.webhook.refresh_from_db()
        self.assertEqual(self.webhook.consecutive_failures, 0)

    @override_settings(WEBHOOK_DELIVERY_KEEP_DAYS=1)
    def test_background_tasks_follow_license_changes(self) -> None:
        pending = self.enqueue()
        finished = self.enqueue()
        WebhookDelivery.objects.filter(pk=finished.pk).update(
            status=DeliveryStatus.SUCCESS, date_finished=timezone.now() - timedelta(days=2),
        )
        with patch('notifications.tasks.deliver_webhook.apply_async') as dispatch:
            with override_settings(XPACK_LICENSE_IS_VALID=False), self.assertNumQueries(0), patch(SEND) as sender:
                recover_webhook_deliveries()
                clean_webhook_deliveries_period()
                self.assertEqual(emit_event(DETAIL_EVENT), 0)
                self.assertFalse(send_test(self.webhook, command_envelope())['success'])
            sender.assert_not_called()
            dispatch.assert_not_called()
            recover_webhook_deliveries()
            dispatch.assert_called_once_with(args=(str(pending.id),), countdown=0)
            clean_webhook_deliveries_period()
        self.assertFalse(WebhookDelivery.objects.filter(pk=finished.pk).exists())

    def test_license_change_does_not_cancel_a_claim_held_by_another_worker(self) -> None:
        delivery = self.enqueue()
        self.assertIsNotNone(claim_delivery(delivery.id))
        with override_settings(XPACK_LICENSE_IS_VALID=False):
            self.assertIsNone(claim_delivery(delivery.id))
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, DeliveryStatus.PENDING)
        self.assertEqual(delivery.attempts.get().result, 'pending')

    def test_interrupted_attempt_is_marked_failed_on_reclaim(self):
        delivery = self.enqueue()
        WebhookAttempt.objects.create(delivery=delivery, number=1)
        WebhookDelivery.objects.filter(id=delivery.id).update(attempt_count=1)
        with patch(SEND, return_value=ok_response()):
            deliver(delivery.id)
        results = list(delivery.attempts.values_list('number', 'result', 'reason'))
        self.assertEqual(results[0], (1, 'failed', 'Webhook worker interrupted.'))
        self.assertEqual(results[1][:2], (2, 'success'))

    def test_redeliver_starts_a_new_round(self):
        delivery = self.enqueue()
        with patch(SEND, return_value=ok_response(400)):
            deliver(delivery.id)
        with patch('notifications.webhooks.delivery.dispatch_delivery') as dispatch, \
                self.captureOnCommitCallbacks(execute=True):
            redeliver(delivery)
        dispatch.assert_called_once_with(delivery.id)
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, delivery.attempt_count), (DeliveryStatus.PENDING, 0))
        with patch(SEND, return_value=ok_response()):
            deliver(delivery.id)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, DeliveryStatus.SUCCESS)
        self.assertEqual(list(delivery.attempts.values_list('number', flat=True)), [1, 2])


class WebhookAPITests(WebhookTestCase):
    path = '/api/v1/notifications/webhooks/'

    def create(self, **overrides):
        data = {
            'name': 'Lark group', 'format': 'lark', 'url': 'https://8.8.8.8/open-apis/bot/v2/hook/tok',
            'secret': 'lark-secret', 'events': [DETAIL_EVENT.code],
            'headers': {'Authorization': 'Bearer private-header'},
        }
        data.update(overrides)
        view = WebhookViewSet.as_view({'post': 'create'})
        with transaction.atomic():
            return view(self.request('post', self.path, data))

    def test_create_hides_secrets_and_stores_them_encrypted(self):
        response = self.create()
        self.assertEqual(response.status_code, 201, response.data)
        for name in ('url', 'headers', 'secret'):
            self.assertNotIn(name, response.data)
        self.assertEqual(response.data['url_display'], 'https://8.8.8.8/***')
        self.assertEqual(response.data['header_names'], ['Authorization'])
        self.assertTrue(response.data['has_secret'])
        self.assertNotIn('orgs', response.data)
        webhook = Webhook.objects.get(id=response.data['id'])
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT url, headers, secret FROM notifications_webhook WHERE id = %s',
                [webhook._meta.pk.get_db_prep_value(webhook.pk, connection)],
            )
            raw = ' '.join(cursor.fetchone())
        for value in ('open-apis/bot/v2/hook/tok', 'private-header', 'lark-secret'):
            self.assertNotIn(value, raw)

        view = WebhookViewSet.as_view({'patch': 'partial_update'})
        response = view(self.request('patch', self.path, {'name': 'Renamed'}), pk=webhook.id)
        self.assertEqual(response.status_code, 200)
        webhook.refresh_from_db()
        self.assertEqual(webhook.secret, 'lark-secret')
        self.assertEqual(webhook.headers, {'Authorization': 'Bearer private-header'})

    def test_validation(self):
        for overrides, field in (
            ({'url': 'http://127.0.0.1/hook'}, 'url'),
            ({'url': ''}, 'url'),
            ({'events': ['no.such.event']}, 'events'),
            ({'events': []}, 'events'),
            ({'format': 'custom'}, 'body_template'),
            ({'headers': {'X-JMS-Event': 'x'}}, 'headers'),
        ):
            with self.subTest(field=field):
                response = self.create(name=f'invalid-{field}-{len(str(overrides))}', **overrides)
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.data)

    def test_enabling_again_clears_auto_disable_state(self):
        Webhook.objects.filter(id=self.webhook.id).update(
            is_active=False, consecutive_failures=10, disabled_reason='Disabled',
        )
        view = WebhookViewSet.as_view({'patch': 'partial_update'})
        response = view(self.request('patch', self.path, {'is_active': True}), pk=self.webhook.id)
        self.assertEqual(response.status_code, 200, response.data)
        self.webhook.refresh_from_db()
        self.assertEqual((self.webhook.consecutive_failures, self.webhook.disabled_reason), (0, ''))

    def test_test_endpoints_send_ping_without_saving(self):
        view = WebhookViewSet.as_view({'post': 'test_new'})
        with patch('notifications.webhooks.delivery.send_request', return_value=ok_response()) as sender:
            response = view(self.request('post', self.path + 'test/', {
                'name': 'Draft', 'format': 'jumpserver', 'url': 'https://8.8.8.8/draft',
                'events': [PING.code], 'secret': 'k',
            }))
        self.assertEqual(response.data, {'success': True, 'status_code': 200, 'reason': ''})
        method, url, headers, content = sender.call_args.args
        self.assertEqual(url, 'https://8.8.8.8/draft')
        self.assertEqual(headers['X-JMS-Event'], 'webhook.ping')
        self.assertEqual(json.loads(content)['actor']['username'], 'webhook-admin')
        self.assertFalse(Webhook.objects.filter(name='Draft').exists())

        # A saved webhook is tested with its stored URL and submitted changes.
        view = WebhookViewSet.as_view({'post': 'test'})
        with patch('notifications.webhooks.delivery.send_request', return_value=ok_response(500)) as sender:
            response = view(self.request('post', self.path, {'format': 'slack'}), pk=self.webhook.id)
        self.assertFalse(response.data['success'])
        self.assertEqual(sender.call_args.args[1], 'https://8.8.8.8/hook')
        self.assertIn('text', json.loads(sender.call_args.args[3]))
        self.webhook.refresh_from_db()
        self.assertEqual(self.webhook.format, WebhookFormat.JUMPSERVER)

    def test_requires_license_and_permission(self):
        view = WebhookViewSet.as_view({'get': 'list'})
        with override_settings(XPACK_LICENSE_IS_VALID=False), transaction.atomic():
            self.assertEqual(view(self.request('get', self.path)).status_code, 403)
        user = User.objects.create(username='webhook-nobody', name='Nobody')
        with transaction.atomic():
            self.assertEqual(view(self.request('get', self.path, user=user)).status_code, 403)

    @override_settings(XPACK_LICENSE_IS_VALID=False)
    def test_unlicensed_api_denies_test_and_redelivery(self) -> None:
        with (
            patch('notifications.api.webhook.redeliver') as retry,
            patch('notifications.api.webhook.send_test') as ping,
        ):
            for viewset, action in (
                (WebhookViewSet, 'test_new'), (WebhookViewSet, 'test'), (WebhookDeliveryViewSet, 'redeliver'),
            ):
                with self.subTest(action=action), transaction.atomic():
                    view = viewset.as_view({'post': action})
                    self.assertEqual(view(self.request('post', self.path)).status_code, 403)
            retry.assert_not_called()
            ping.assert_not_called()

    def test_disabled_message_subscription_requires_license(self) -> None:
        path = '/api/v1/notifications/system-msg-subscription/'
        view = SystemMsgSubscriptionViewSet.as_view({'get': 'list'})
        update = SystemMsgSubscriptionViewSet.as_view({'patch': 'partial_update'})
        categories = view(self.request('get', path)).data
        self.assertIn('Webhook', [category['category'] for category in categories])
        with override_settings(XPACK_LICENSE_IS_VALID=False):
            visible = view(self.request('get', path)).data
            self.assertEqual(visible, [category for category in categories if category['category'] != 'Webhook'])
            with transaction.atomic():
                response = update(self.request('patch', path), message_type='WebhookDisabledMessage')
                self.assertEqual(response.status_code, 404)

    def test_matching_webhooks_are_global(self):
        response = self.create(name='Detail only')
        self.assertEqual(response.status_code, 201, response.data)
        detail_only = Webhook.objects.get(id=response.data['id'])

        # Webhooks receive subscribed events whatever organization they come from.
        names = lambda items: sorted(webhook.name for webhook in items)  # noqa: E731
        self.assertEqual(names(matching_webhooks(DETAIL_EVENT.code)), ['Detail only', 'SOC'])
        self.assertEqual(names(matching_webhooks(PING.code)), ['SOC'])
        Webhook.objects.filter(id=detail_only.id).update(is_active=False)
        self.assertEqual(names(matching_webhooks(DETAIL_EVENT.code)), ['SOC'])

    def test_all_events_subscription(self):
        response = self.create(name='Everything', events=[DETAIL_EVENT.code, '*'])
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['events'], ['*'])
        self.assertIn('Everything', [webhook.name for webhook in matching_webhooks('future.event')])
        self.assertEqual(self.create(name='Unknown', events=['future.event']).status_code, 400)

    def test_settings_pages_list_every_webhook_and_delivery_in_the_global_org(self):
        delivery = self.enqueue()
        root = Organization.root()
        response = WebhookViewSet.as_view({'get': 'list'})(self.request('get', self.path, org=root))
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['name'] for item in response.data], ['SOC'])
        response = WebhookDeliveryViewSet.as_view({'get': 'list'})(
            self.request('get', '/api/v1/notifications/webhook-deliveries/', org=root),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data[0]['id'], str(delivery.id))
        self.assertEqual(response.data[0]['org'], {'id': 'org-1', 'name': 'Default'})

    def test_delivery_detail_and_redeliver(self):
        delivery = self.enqueue()
        with patch(SEND, return_value=ok_response(400)):
            deliver(delivery.id)
        path = '/api/v1/notifications/webhook-deliveries/'
        response = WebhookDeliveryViewSet.as_view({'get': 'retrieve'})(self.request('get', path), pk=delivery.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['event_type'], {'value': 'test.command', 'label': 'Test command'})
        self.assertEqual(len(response.data['attempts']), 1)
        self.assertEqual(response.data['payload']['id'], delivery.payload['id'])

        view = WebhookDeliveryViewSet.as_view({'post': 'redeliver'})
        with patch('notifications.webhooks.delivery.dispatch_delivery'):
            response = view(self.request('post', path), pk=delivery.id)
        self.assertEqual(response.status_code, 200)
        response = view(self.request('post', path), pk=delivery.id)
        self.assertEqual(response.status_code, 400)

    def test_operate_log_masks_target_and_skips_delivery_bookkeeping(self):
        data = model_to_dict_for_operate_log(self.webhook)
        logged = {item['name']: item['value'] for item in data.values()}
        self.assertNotIn('https://8.8.8.8/hook', json.dumps(logged, default=str))
        handler = OperatorLogHandler.__new__(OperatorLogHandler)
        _before, after = handler.data_processing(None, data)
        self.assertIn('******', after.values())
        self.assertIn('Webhook', MODELS_NEED_RECORD)
        self.assertNotIn('WebhookDelivery', MODELS_NEED_RECORD)
        self.assertNotIn('WebhookAttempt', MODELS_NEED_RECORD)


class WebhookSettingsTests(SimpleTestCase):
    def test_only_xpack_installations_schedule_webhook_tasks(self) -> None:
        registered = {name for task in get_register_period_tasks() for name in task}
        for task in (recover_webhook_deliveries, clean_webhook_deliveries_period):
            self.assertEqual(task.name in registered, settings.XPACK_ENABLED, task.name)

    def test_retention_requires_license_in_forms_and_search(self) -> None:
        field = 'WEBHOOK_DELIVERY_KEEP_DAYS'
        with override_settings(XPACK_LICENSE_IS_VALID=False):
            self.assertNotIn(field, search_fields('clean', licensed=False))
            for form in (CleaningSerializer, SettingsSerializer):
                serializer = form(data={field: 7}, partial=True)
                self.assertNotIn(field, serializer.fields)
                with self.assertRaises(PermissionDenied):
                    serializer.is_valid(raise_exception=True)
            self.assertIn('LOGIN_LOG_KEEP_DAYS', CleaningSerializer().fields)
        with override_settings(XPACK_LICENSE_IS_VALID=True):
            self.assertIn(field, search_fields('clean', licensed=True))
            serializer = CleaningSerializer(data={field: 7}, partial=True)
            serializer.is_valid(raise_exception=True)
            self.assertEqual(serializer.validated_data[field], 7)


class WebhookPermissionTests(TestCase):
    def codenames(self, role) -> set[str]:
        return set(role.get_role().get_permissions().values_list('codename', flat=True))

    @override_settings(XPACK_LICENSE_IS_VALID=False)
    def test_unlicensed_admin_has_no_webhook_permissions(self) -> None:
        admin = self.codenames(BuiltinRole.system_admin)
        self.assertFalse({name for name in admin if name.endswith(('_webhook', '_webhookdelivery'))})

    @override_settings(XPACK_LICENSE_IS_VALID=True)
    def test_only_system_administrators_manage_webhooks(self) -> None:
        admin = self.codenames(BuiltinRole.system_admin)
        self.assertTrue({'view_webhook', 'add_webhook', 'change_webhook', 'delete_webhook',
                         'view_webhookdelivery', 'change_webhookdelivery'} <= admin)
        self.assertFalse({'add_webhookdelivery', 'delete_webhookdelivery', 'view_webhookattempt'} & admin)
        for role in (BuiltinRole.org_admin, BuiltinRole.org_auditor, BuiltinRole.system_auditor):
            with self.subTest(role=role.name):
                self.assertFalse({'view_webhook', 'view_webhookdelivery'} & self.codenames(role))
