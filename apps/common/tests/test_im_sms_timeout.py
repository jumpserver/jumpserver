from collections import OrderedDict
from contextlib import redirect_stderr, redirect_stdout
import io
import logging
import socket
import threading
import time
from types import SimpleNamespace, TracebackType
from typing import Any
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings
from requests import exceptions as req_exce

from common.exceptions import JMSException
from common.sdk.im import exceptions as im_exce
from common.sdk.im.dingtalk import DingTalk
from common.sdk.im.feishu import FeiShu
from common.sdk.im.lark import Lark
from common.sdk.im.mixin import DEFAULT_HTTP_TIMEOUT
from common.sdk.im.slack import Slack
from common.sdk.im.utils import sanitize_url
from common.sdk.im.wecom import WeCom
from common.sdk.sms.base import DEFAULT_HTTP_TIMEOUT as SMS_DEFAULT_HTTP_TIMEOUT
from common.sdk.sms.custom import CustomSMS
from common.sdk.sms.huawei import HuaweiClient, HuaweiSMS
from notifications.backends import BACKEND
from notifications.backends.dingtalk import DingTalk as DingTalkBackend
from notifications.backends.feishu import FeiShu as FeiShuBackend
from notifications.backends.lark import Lark as LarkBackend
from notifications.backends.slack import Slack as SlackBackend
from notifications.backends.wecom import WeCom as WeComBackend
from notifications.notifications import Message
from ops.celery.task_logging import TaskLog


def _mock_response(payload: dict[str, Any], status_code: int = 200) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.url = 'https://example.invalid/api'
    response.content = b'{}'
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    return response


class _BlackholeHTTPServer:
    """TCP server that accepts connections and intentionally never writes a response."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(('127.0.0.1', 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.port: int = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._accepted: list[socket.socket] = []
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def url(self) -> str:
        return f'http://127.0.0.1:{self.port}'

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._accepted.append(conn)

    def __enter__(self) -> '_BlackholeHTTPServer':
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._stop.set()
        self._sock.close()
        for conn in self._accepted:
            try:
                conn.close()
            except OSError:
                pass
        self._thread.join(timeout=2)


class IMRequestTimeoutTests(SimpleTestCase):
    def test_feishu_uses_default_timeout_for_token_and_send_text(self) -> None:
        token_resp = _mock_response({'code': 0, 'tenant_access_token': 'tok-fs', 'expire': 7200})
        send_resp = _mock_response({'code': 0, 'msg': 'ok'})

        with patch('common.sdk.im.mixin.cache') as mock_cache, \
                patch('common.sdk.im.mixin.requests.post', side_effect=[token_resp, send_resp]) as mock_post:
            mock_cache.get.return_value = None
            client = FeiShu(app_id='app-id', app_secret='app-secret')
            invalid = client.send_text(['u1'], 'hello')

        self.assertEqual(invalid, [])
        self.assertEqual(mock_post.call_count, 2)
        for call in mock_post.call_args_list:
            self.assertEqual(call.kwargs['timeout'], DEFAULT_HTTP_TIMEOUT)

    def test_lark_uses_default_timeout_for_token_and_send_text(self) -> None:
        token_resp = _mock_response({'code': 0, 'tenant_access_token': 'tok-lk', 'expire': 7200})
        send_resp = _mock_response({'code': 0, 'msg': 'ok'})

        with patch('common.sdk.im.mixin.cache') as mock_cache, \
                patch('common.sdk.im.mixin.requests.post', side_effect=[token_resp, send_resp]) as mock_post:
            mock_cache.get.return_value = None
            client = Lark(app_id='lark-id', app_secret='lark-secret')
            invalid = client.send_text(['u1'], 'hello')

        self.assertEqual(invalid, [])
        self.assertEqual(mock_post.call_count, 2)
        for call in mock_post.call_args_list:
            self.assertEqual(call.kwargs['timeout'], DEFAULT_HTTP_TIMEOUT)

    def test_wecom_uses_default_timeout_for_token_and_send_text(self) -> None:
        token_resp = _mock_response({'errcode': 0, 'access_token': 'tok-wc', 'expires_in': 7200})
        send_resp = _mock_response({'errcode': 0})

        with patch('common.sdk.im.mixin.cache') as mock_cache, \
                patch('common.sdk.im.mixin.requests.get', return_value=token_resp) as mock_get, \
                patch('common.sdk.im.mixin.requests.post', return_value=send_resp) as mock_post:
            mock_cache.get.return_value = None
            client = WeCom(corpid='corp', corpsecret='secret', agentid='1001')
            invalid = client.send_text(['u1'], 'hello')

        self.assertEqual(invalid, ())
        self.assertEqual(mock_get.call_args.kwargs['timeout'], DEFAULT_HTTP_TIMEOUT)
        self.assertEqual(mock_post.call_args.kwargs['timeout'], DEFAULT_HTTP_TIMEOUT)

    def test_dingtalk_uses_default_timeout_for_token_and_send_text(self) -> None:
        token_resp = _mock_response({'errcode': 0, 'access_token': 'tok-dt', 'expires_in': 7200})
        send_resp = _mock_response({'errcode': 0, 'task_id': 1})

        with patch('common.sdk.im.mixin.cache') as mock_cache, \
                patch('common.sdk.im.mixin.requests.get', return_value=token_resp) as mock_get, \
                patch('common.sdk.im.mixin.requests.post', return_value=send_resp) as mock_post:
            mock_cache.get.return_value = None
            client = DingTalk(appid='app', appsecret='secret', agentid='1001')
            client.send_text(['u1'], 'hello')

        self.assertEqual(mock_get.call_args.kwargs['timeout'], DEFAULT_HTTP_TIMEOUT)
        self.assertEqual(mock_post.call_args.kwargs['timeout'], DEFAULT_HTTP_TIMEOUT)

    def test_custom_and_per_request_timeouts_are_respected_and_none_uses_default(self) -> None:
        resp = _mock_response({'code': 0, 'msg': 'ok'})

        with patch('common.sdk.im.mixin.cache') as mock_cache, \
                patch('common.sdk.im.mixin.requests.post', return_value=resp) as mock_post:
            mock_cache.get.return_value = 'cached-token'
            client = FeiShu(app_id='app-id', app_secret='app-secret', timeout=(2, 8))
            client._requests.raw_request('post', 'https://example.invalid/a')
            client._requests.raw_request('post', 'https://example.invalid/b', timeout=(1, 3))
            client._requests.raw_request('post', 'https://example.invalid/c', timeout=None)

        timeouts = [call.kwargs['timeout'] for call in mock_post.call_args_list]
        self.assertEqual(timeouts, [(2, 8), (1, 3), (2, 8)])

    def test_base_request_converts_connect_read_and_connection_errors_to_net_error(self) -> None:
        for exc_cls in (req_exce.ConnectTimeout, req_exce.ReadTimeout, req_exce.ConnectionError):
            with self.subTest(exc=exc_cls.__name__):
                with patch('common.sdk.im.mixin.cache') as mock_cache, \
                        patch('common.sdk.im.mixin.requests.post', side_effect=exc_cls('boom')):
                    mock_cache.get.return_value = 'cached-token'
                    client = FeiShu(app_id='app-id', app_secret='app-secret')
                    with self.assertRaises(im_exce.NetError):
                        client._requests.raw_request('post', 'https://example.invalid/msg')

    def test_feishu_send_text_continues_after_connect_timeout_for_one_recipient(self) -> None:
        ok_resp = _mock_response({'code': 0, 'msg': 'ok'})

        with patch('common.sdk.im.mixin.cache') as mock_cache, \
                patch(
                    'common.sdk.im.mixin.requests.post',
                    side_effect=[req_exce.ConnectTimeout('connect hung'), ok_resp],
                ) as mock_post:
            mock_cache.get.return_value = 'cached-token'
            client = FeiShu(app_id='app-id', app_secret='app-secret')
            invalid = client.send_text(['u1', 'u2'], 'hello')

        self.assertEqual(invalid, ['u1'])
        self.assertEqual(mock_post.call_count, 2)

    def test_slack_uses_default_and_custom_timeout_and_converts_network_errors(self) -> None:
        ok_resp = _mock_response({'ok': True})

        with patch('common.sdk.im.slack.requests.post', return_value=ok_resp) as mock_post:
            slack = Slack(bot_token='xoxb-test')
            slack.is_valid()
        self.assertEqual(mock_post.call_args.kwargs['timeout'], DEFAULT_HTTP_TIMEOUT)

        with patch('common.sdk.im.slack.requests.post', return_value=ok_resp) as mock_post:
            slack = Slack(bot_token='xoxb-test', timeout=(3, 9))
            slack.is_valid()
            slack._client.request('post', 'https://example.invalid/a', timeout=None)
        self.assertEqual(
            [call.kwargs['timeout'] for call in mock_post.call_args_list],
            [(3, 9), (3, 9)],
        )

        with patch(
            'common.sdk.im.slack.requests.post',
            side_effect=[req_exce.ConnectTimeout('connect hung'), ok_resp],
        ) as mock_post:
            slack = Slack(bot_token='xoxb-test')
            slack.send_text(['U1', 'U2'], 'hello')
        self.assertEqual(mock_post.call_count, 2)

        for exc_cls in (req_exce.ConnectTimeout, req_exce.ReadTimeout, req_exce.ConnectionError):
            with self.subTest(exc=exc_cls.__name__):
                with patch('common.sdk.im.slack.requests.post', side_effect=exc_cls('boom')):
                    slack = Slack(bot_token='xoxb-test')
                    with self.assertRaises(im_exce.NetError):
                        slack.is_valid()

    @override_settings(
        FEISHU_APP_ID='fs-id',
        FEISHU_APP_SECRET='fs-secret',
        LARK_APP_ID='lk-id',
        LARK_APP_SECRET='lk-secret',
        WECOM_CORPID='wc-corp',
        WECOM_SECRET='wc-secret',
        WECOM_AGENTID='1001',
        DINGTALK_APPKEY='dt-key',
        DINGTALK_APPSECRET='dt-secret',
        DINGTALK_AGENTID='1002',
        SLACK_BOT_TOKEN='xoxb-test',
    )
    def test_notification_backends_apply_default_timeout(self) -> None:
        with patch('common.sdk.im.mixin.cache') as mock_cache:
            mock_cache.get.return_value = 'cached-token'
            self.assertEqual(FeiShuBackend().client._requests._request_kwargs['timeout'], DEFAULT_HTTP_TIMEOUT)
            self.assertEqual(LarkBackend().client._requests._request_kwargs['timeout'], DEFAULT_HTTP_TIMEOUT)
            self.assertEqual(WeComBackend().wecom._requests._request_kwargs['timeout'], DEFAULT_HTTP_TIMEOUT)
            self.assertEqual(DingTalkBackend().dingtalk._request._request_kwargs['timeout'], DEFAULT_HTTP_TIMEOUT)
            self.assertEqual(SlackBackend().client._client._timeout, DEFAULT_HTTP_TIMEOUT)

    def test_sanitize_url_strips_query_fragment_and_userinfo(self) -> None:
        self.assertEqual(
            sanitize_url('https://user:pass@qyapi.weixin.qq.com/cgi-bin/gettoken?corpid=c&corpsecret=s#frag'),
            'https://qyapi.weixin.qq.com/cgi-bin/gettoken',
        )
        self.assertEqual(
            sanitize_url('/cgi-bin/gettoken?corpsecret=s'),
            '/cgi-bin/gettoken',
        )

    def test_slack_request_error_redacts_query_string_and_suppresses_cause_chain(self) -> None:
        with patch('common.sdk.im.slack.requests.get', side_effect=req_exce.ConnectionError('secret=TOPSECRET')):
            slack = Slack(bot_token='xoxb-test')
            with self.assertLogs('jumpserver.common.sdk.im.slack', level=logging.ERROR) as logs:
                with self.assertRaises(im_exce.NetError) as ctx:
                    slack._client.request('get', 'https://slack.com/api/users.info?token=TOPSECRET')

        self.assertIsNone(ctx.exception.__cause__)
        joined = '\n'.join(logs.output)
        self.assertNotIn('TOPSECRET', joined)
        self.assertIn('https://slack.com/api/users.info', joined)
        self.assertIn('ConnectionError', joined)


class HTTPSMSTimeoutTests(SimpleTestCase):
    def test_huawei_sms_uses_default_and_custom_timeout(self) -> None:
        ok_resp = _mock_response({'code': '000000', 'description': 'Success'})

        with patch('common.sdk.sms.huawei.requests.post', return_value=ok_resp) as mock_post:
            client = HuaweiSMS(
                app_key='k', app_secret='s', url='https://sms.example.invalid/', sign_channel_num='100'
            )
            client.send_sms(['+8613800138000'], 'sig', 'tpl', OrderedDict(code='123456'))
        self.assertEqual(mock_post.call_args.kwargs['timeout'], SMS_DEFAULT_HTTP_TIMEOUT)

        with patch('common.sdk.sms.huawei.requests.post', return_value=ok_resp) as mock_post:
            client = HuaweiSMS(
                app_key='k', app_secret='s', url='https://sms.example.invalid', sign_channel_num='100',
                timeout=(2, 7),
            )
            client.send_sms(['+8613800138000'], 'sig', 'tpl', OrderedDict(code='123456'))
        self.assertEqual(mock_post.call_args.kwargs['timeout'], (2, 7))

    @override_settings(VERIFY_EXTERNAL_SSL=True)
    def test_custom_sms_uses_default_and_custom_timeout_for_post_and_get(self) -> None:
        ok_resp = _mock_response({})

        with patch('common.sdk.sms.custom.requests.post', return_value=ok_resp) as mock_post:
            client = CustomSMS(
                url='https://sms.example.invalid/send',
                method='post',
                params={'phone': '{phone_numbers}', 'code': '{code}'},
            )
            client.send_sms(['+8613800138000'], OrderedDict(code='123456'))
        self.assertEqual(mock_post.call_args.kwargs['timeout'], SMS_DEFAULT_HTTP_TIMEOUT)

        with patch('common.sdk.sms.custom.requests.get', return_value=ok_resp) as mock_get:
            client = CustomSMS(
                url='https://sms.example.invalid/send',
                method='get',
                params={'phone': '{phone_numbers}', 'code': '{code}'},
                timeout=(3, 10),
            )
            client.send_sms(['+8613800138000'], OrderedDict(code='123456'))
        self.assertEqual(mock_get.call_args.kwargs['timeout'], (3, 10))


class HungSocketIntegrationTests(SimpleTestCase):
    def test_im_and_sms_clients_abort_promptly_against_hung_http_server(self) -> None:
        with _BlackholeHTTPServer() as server:
            with patch('common.sdk.im.mixin.cache') as mock_cache:
                mock_cache.get.return_value = None
                start = time.monotonic()
                with patch.object(FeiShu.requests_cls.url_instance, 'host', server.url):
                    with self.assertRaises(im_exce.NetError):
                        FeiShu(app_id='app', app_secret='secret', timeout=(0.2, 0.2))
                self.assertLess(time.monotonic() - start, 2.0)

            with patch('common.sdk.im.mixin.cache') as mock_cache:
                mock_cache.get.return_value = 'cached-token'
                feishu = FeiShu(app_id='app', app_secret='secret', timeout=(0.2, 0.2))
                start = time.monotonic()
                with patch.object(feishu.url_instance, 'host', server.url):
                    invalid = feishu.send_text(['u1', 'u2'], 'hello')
                self.assertEqual(invalid, ['u1', 'u2'])
                self.assertLess(time.monotonic() - start, 2.0)

            with patch('common.sdk.im.mixin.cache') as mock_cache:
                mock_cache.get.return_value = None
                start = time.monotonic()
                with patch.object(Lark.requests_cls.url_instance, 'host', server.url):
                    with self.assertRaises(im_exce.NetError):
                        Lark(app_id='lark-app', app_secret='lark-secret', timeout=(0.2, 0.2))
                self.assertLess(time.monotonic() - start, 2.0)

            with patch('common.sdk.im.mixin.cache') as mock_cache:
                mock_cache.get.return_value = 'cached-token'
                lark = Lark(app_id='lark-app', app_secret='lark-secret', timeout=(0.2, 0.2))
                start = time.monotonic()
                with patch.object(lark.url_instance, 'host', server.url):
                    invalid = lark.send_text(['u1', 'u2'], 'hello')
                self.assertEqual(invalid, ['u1', 'u2'])
                self.assertLess(time.monotonic() - start, 2.0)

            slack = Slack(bot_token='xoxb-test', timeout=(0.2, 0.2))
            start = time.monotonic()
            with self.assertRaises(im_exce.NetError):
                slack._client.request('post', f'{server.url}/api/chat.postMessage', json={'channel': 'U1'})
            self.assertLess(time.monotonic() - start, 2.0)

            huawei = HuaweiClient('k', 's', server.url, '100', timeout=(0.2, 0.2))
            start = time.monotonic()
            with self.assertRaises(JMSException):
                huawei.send_sms('+8613800138000', 'sig', 'tpl', '["123456"]')
            self.assertLess(time.monotonic() - start, 2.0)

            custom = CustomSMS(
                url=f'{server.url}/sms', method='post', params={'code': '{code}'}, timeout=(0.2, 0.2)
            )
            start = time.monotonic()
            with self.assertRaises(JMSException):
                custom.send_sms(['+8613800138000'], OrderedDict(code='123456'))
            self.assertLess(time.monotonic() - start, 2.0)

    def test_wecom_connection_error_does_not_leak_query_secrets_in_logs_or_cause(self) -> None:
        closed_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        closed_sock.bind(('127.0.0.1', 0))
        closed_port = closed_sock.getsockname()[1]
        closed_sock.close()
        token_url = f'http://127.0.0.1:{closed_port}/cgi-bin/gettoken'

        with patch('common.sdk.im.mixin.cache') as mock_cache, \
                patch('common.sdk.im.wecom.URL.GET_TOKEN', token_url):
            mock_cache.get.return_value = None
            with self.assertLogs('jumpserver.common.sdk.im.mixin', level=logging.ERROR) as logs:
                with self.assertRaises(im_exce.NetError) as ctx:
                    WeCom('CORP123', 'SUPER_SECRET_TOKEN', '1001', timeout=(0.2, 0.2))

        self.assertIsNone(ctx.exception.__cause__)
        joined = '\n'.join(logs.output)
        self.assertNotIn('SUPER_SECRET_TOKEN', joined)
        self.assertNotIn('CORP123', joined)
        self.assertIn(token_url, joined)
        self.assertIn('ConnectionError', joined)

    @override_settings(
        FEISHU_APP_ID='fs-app-id',
        FEISHU_APP_SECRET='SUPER_SECRET_FEISHU',
        LARK_APP_ID='lk-app-id',
        LARK_APP_SECRET='SUPER_SECRET_LARK',
    )
    def test_hung_feishu_token_fetch_does_not_block_subsequent_notification_channel(self) -> None:
        user = SimpleNamespace(id='user-1', feishu_id='ou_1', email='user@example.com')
        qs = MagicMock()
        qs.all.return_value = [user]
        stderr_buf = io.StringIO()
        task_log = TaskLog(logging.getLogger('jumpserver.test.notifications'), 'test-publish')

        with _BlackholeHTTPServer() as server, \
                patch('common.sdk.im.mixin.cache') as mock_cache, \
                patch.object(FeiShu.requests_cls, 'default_timeout', (0.2, 0.2)), \
                patch.object(FeiShu.requests_cls.url_instance, 'host', server.url), \
                patch('notifications.notifications.User.objects.filter', return_value=qs), \
                patch('notifications.backends.email.send_mail_async') as mock_send_mail, \
                redirect_stderr(stderr_buf):
            mock_cache.get.return_value = None
            start = time.monotonic()
            Message.send_msg(
                [user.id],
                {
                    BACKEND.FEISHU: {'subject': 'Alert', 'message': 'hello'},
                    BACKEND.EMAIL: {'subject': 'Alert', 'message': 'hello'},
                },
                task_log=task_log,
            )
            elapsed = time.monotonic() - start

        self.assertLess(elapsed, 2.0)
        self.assertEqual(task_log.checked, 2)
        self.assertEqual(sum(task_log.failures.values()), 1)
        self.assertEqual(task_log.processed, 1)
        self.assertNotIn('SUPER_SECRET_FEISHU', stderr_buf.getvalue())
        mock_send_mail.assert_called_once_with('Alert', 'hello', ['user@example.com'], html_message='hello')

    @override_settings(
        LARK_APP_ID='lk-app-id',
        LARK_APP_SECRET='SUPER_SECRET_LARK',
    )
    def test_hung_lark_send_message_does_not_block_subsequent_notification_channel(self) -> None:
        user = SimpleNamespace(id='user-2', lark_id='ou_2', email='lark@example.com')
        qs = MagicMock()
        qs.all.return_value = [user]
        stdout_buf = io.StringIO()
        task_log = TaskLog(logging.getLogger('jumpserver.test.notifications'), 'test-publish')

        with _BlackholeHTTPServer() as server, \
                patch('common.sdk.im.mixin.cache') as mock_cache, \
                patch.object(Lark.requests_cls, 'default_timeout', (0.2, 0.2)), \
                patch.object(Lark.requests_cls.url_instance, 'host', server.url), \
                patch('notifications.notifications.User.objects.filter', return_value=qs), \
                patch('notifications.backends.email.send_mail_async') as mock_send_mail, \
                self.assertLogs('jumpserver.common.sdk.im.mixin', level=logging.ERROR) as logs, \
                redirect_stdout(stdout_buf):
            mock_cache.get.return_value = 'cached-token'
            start = time.monotonic()
            Message.send_msg(
                [user.id],
                {
                    BACKEND.LARK: {'subject': 'Alert', 'message': 'hello'},
                    BACKEND.EMAIL: {'subject': 'Alert', 'message': 'hello'},
                },
                task_log=task_log,
            )
            elapsed = time.monotonic() - start

        self.assertLess(elapsed, 2.0)
        self.assertEqual(task_log.checked, 2)
        self.assertEqual(sum(task_log.failures.values()), 0)
        self.assertEqual(task_log.processed, 2)
        self.assertIn('ReadTimeout', '\n'.join(logs.output))
        mock_send_mail.assert_called_once_with('Alert', 'hello', ['lark@example.com'], html_message='hello')
