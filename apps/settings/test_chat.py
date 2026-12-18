import json
import ssl
from unittest.mock import Mock, patch

import httpx2
from django.test import SimpleTestCase, override_settings
from django.utils.translation import override
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory

from settings.api.chat import ChatAIModelsAPI, ChatAITestingAPI, ProbeError


@override_settings(
    CHAT_AI_ENABLED=True, CHAT_AI_METHOD='api', CHAT_AI_MODEL='m',
    CHAT_AI_BASE_URL='https://provider.example/v1', CHAT_AI_API_KEY='saved',
    CHAT_AI_PROVIDER='openai_compatible', CHAT_AI_API_TYPE='auto',
    CHAT_AI_PROXY='', CHAT_AI_IGNORE_VERIFY_CERTS=False,
)
class ChatAIConnectionTests(SimpleTestCase):
    def request(self, view: ChatAIModelsAPI | ChatAITestingAPI, **draft: object) -> Response:
        request = APIRequestFactory().post('/', draft, format='json')
        return view.post(view.initialize_request(request))

    @override_settings(CHAT_AI_ENABLED=False, CHAT_AI_API_KEY=' ')
    def test_missing_key_rejected_before_contacting_provider(self) -> None:
        for view in (ChatAIModelsAPI(), ChatAITestingAPI()):
            with self.subTest(view=type(view)), patch.object(view, 'get_client') as client:
                with self.assertRaises(ValidationError) as error:
                    self.request(view, CHAT_AI_API_KEY='')
                self.assertIn('CHAT_AI_API_KEY', error.exception.detail)
                client.assert_not_called()

    def test_model_discovery_uses_draft_tls_and_proxy(self) -> None:
        for ignore, mode in ((False, ssl.CERT_REQUIRED), (True, ssl.CERT_NONE)):
            models = httpx2.Response(200, json={'data': []})
            with (
                self.subTest(ignore=ignore),
                patch.object(httpx2.Client, '__init__', autospec=True, side_effect=httpx2.Client.__init__) as init,
                patch.object(httpx2.HTTPTransport, 'handle_request', return_value=models) as send,
            ):
                response = self.request(
                    ChatAIModelsAPI(), CHAT_AI_PROXY='https://proxy.example:8443',
                    CHAT_AI_IGNORE_VERIFY_CERTS=ignore, CHAT_AI_API_KEY='new',
                )
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(send.call_args.args[0].headers['Authorization'], 'Bearer new')
                options = init.call_args.kwargs
                self.assertFalse(options['trust_env'])
                self.assertEqual(options['verify'].verify_mode, mode)
                self.assertEqual(options['verify'].check_hostname, not ignore)
                self.assertIs(options['proxy'].ssl_context, options['verify'])

    def test_untrusted_system_certificate_reports_tls_failure(self) -> None:
        error = httpx2.ConnectError('“localhost” certificate is not trusted')
        with override('en'), patch.object(httpx2.HTTPTransport, 'handle_request', side_effect=error):
            response = self.request(ChatAITestingAPI())
            self.assertEqual(response.status_code, 400)
            self.assertIn('certificate verification failed', str(response.data['detail']))

    def test_auto_prefers_responses(self) -> None:
        def reply(request: httpx2.Request) -> httpx2.Response:
            self.assertEqual(request.url.path, '/v1/responses')
            self.assertEqual(request.headers['Authorization'], 'Bearer saved')
            body = json.loads(request.content)
            events = []
            if len(body['input']) == 1:
                item = {
                    'type': 'function_call', 'call_id': 'c', 'arguments': '{}',
                    'name': body['tools'][0]['name'],
                }
            else:
                result = body['input'][-1]
                self.assertEqual(result['type'], 'function_call_output')
                self.assertEqual(result['call_id'], 'c')
                nonce = json.loads(result['output'])['result']['nonce']
                events.append({'type': 'response.output_text.delta', 'output_index': 0,
                               'content_index': 0, 'delta': nonce})
                item = {'type': 'message', 'content': [{'type': 'output_text', 'text': nonce}]}
            events.append({'type': 'response.output_item.done', 'output_index': 0, 'item': item})
            events.append({'type': 'response.completed', 'response': {'status': 'completed'}})
            stream = ''.join(
                f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
            )
            return httpx2.Response(200, headers={'Content-Type': 'text/event-stream'}, text=stream)

        with patch.object(httpx2.HTTPTransport, 'handle_request', side_effect=reply) as send:
            response = self.request(ChatAITestingAPI(), CHAT_AI_API_KEY='')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['api_type'], 'responses')
        self.assertEqual(send.call_count, 2)

    def test_chat_round_trip(self) -> None:
        def reply(request: httpx2.Request) -> httpx2.Response:
            paths.append(request.url.path)
            if request.url.path == responses and not mixed:
                return httpx2.Response(404, json={'detail': 'Not Found'})
            body = json.loads(request.content)
            messages = body['input' if mixed else 'messages']
            if len(messages) == 1:
                tool = body['tools'][0]
                name = tool['name'] if mixed else tool['function']['name']
                choices = [
                    {'delta': {'tool_calls': [{'id': 'c', 'function': {'name': name, 'arguments': '{'}}]}},
                    {'delta': {'tool_calls': [{'function': {'arguments': '}'}}]}, 'finish_reason': 'tool_calls'},
                ]
            elif mixed:
                self.assertEqual(messages[-2]['call_id'], 'c')
                self.assertEqual(messages[-1]['call_id'], 'c')
                nonce = json.loads(messages[-1]['output'])['result']['nonce']
                choices = [{'delta': {'content': nonce}, 'finish_reason': 'stop'}]
            else:
                self.assertEqual(messages[-2]['tool_calls'][0]['id'], 'c')
                self.assertEqual(messages[-1]['tool_call_id'], 'c')
                nonce = json.loads(messages[-1]['content'])['result']['nonce']
                choices = [{'delta': {'content': nonce}, 'finish_reason': 'stop'}]
            events = [json.dumps({'choices': [choice]}) for choice in choices]
            if mixed and len(messages) == 1:
                events.insert(0, json.dumps({'type': 'response.created'}))
            stream = ': ping\n\n' + ''.join(f'data: {event}\n\n' for event in [*events, '[DONE]'])
            return httpx2.Response(200, headers={'Content-Type': 'text/event-stream'}, text=stream)

        chat, responses = '/v1/chat/completions', '/v1/responses'
        for mode, mixed, expected in (
            ('auto', False, [responses, chat, chat]),
            ('chat_completions', False, [chat, chat]),
            ('auto', True, [responses, responses]),
        ):
            paths = []
            with (
                self.subTest(mode=mode, mixed=mixed),
                patch.object(httpx2.HTTPTransport, 'handle_request', side_effect=reply),
            ):
                response = self.request(ChatAITestingAPI(), CHAT_AI_API_TYPE=mode)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data['api_type'], 'responses' if mixed else 'chat_completions')
                self.assertEqual(paths, expected)

    def test_sse_events_across_byte_boundaries(self) -> None:
        stream = Mock(headers={'content-type': 'text/event-stream; charset=utf-8'})
        body = (
            ': ping\r\nevent: message\r\ndata: {"text":\r\ndata: "你好"}\r\n\r\n'
            'data: [DONE]\r\n\r\n'
        ).encode()
        stream.iter_bytes.return_value = (body[i:i + 1] for i in range(len(body)))
        self.assertEqual(list(ChatAITestingAPI.events(stream)), [{'text': '你好'}])

    def test_sse_size_limit_applies_across_chunks(self) -> None:
        stream = Mock(headers={'content-type': 'text/event-stream'})
        stream.iter_bytes.return_value = [b':' + b'x' * 65535] * 64 + [b'\n\ndata: [DONE]\n\n']
        with self.assertRaises(ProbeError):
            list(ChatAITestingAPI.events(stream))

    def test_sse_size_limit_spans_events(self) -> None:
        stream = Mock(headers={'content-type': 'text/event-stream'})
        # Each event exceeds HTTPX2's 1 MiB default but fits the probe's 4 MiB budget.
        event = b'data: ' + b' ' * (1024 * 1024) + b'{}\n\n'
        stream.iter_bytes.return_value = [event] * 4
        events = ChatAITestingAPI.events(stream)
        for _ in range(3):
            self.assertEqual(next(events), {})
        with self.assertRaises(ProbeError):
            next(events)

    def test_sse_rejects_invalid_content_type_or_encoding(self) -> None:
        for mime, payload in (('application/json', b'{}'), ('text/event-stream', b'{"text":"\xff"}')):
            with self.subTest(mime=mime):
                stream = Mock(headers={'content-type': mime})
                stream.iter_bytes.return_value = [b'data: ' + payload + b'\n\ndata: [DONE]\n\n']
                with self.assertRaises(ProbeError):
                    list(ChatAITestingAPI.events(stream))

    def test_chat_requires_done_even_after_finish_reason(self) -> None:
        chunk = {'choices': [{'delta': {'tool_calls': [{'id': 'c', 'function': {
            'name': 'get_jumpserver_health_check_nonce', 'arguments': '{}',
        }}]}, 'finish_reason': 'tool_calls'}]}
        truncated = httpx2.Response(
            200, headers={'Content-Type': 'text/event-stream'}, text=f'data: {json.dumps(chunk)}\n\n',
        )
        with patch.object(httpx2.HTTPTransport, 'handle_request', return_value=truncated) as send:
            response = self.request(ChatAITestingAPI(), CHAT_AI_API_TYPE='chat_completions')
        self.assertEqual(response.status_code, 400)
        send.assert_called_once()

    def test_no_fallback_for_forced_responses_or_model_errors(self) -> None:
        for mode, status, code in (
            ('responses', 404, 'unsupported_endpoint'),
            ('auto', 404, 'model_not_found'),
            ('auto', 400, 'invalid_request'),
            ('auto', 401, 'invalid_api_key'),
        ):
            error = httpx2.Response(status, json={'error': {'code': code, 'message': 'private key'}})
            with (
                self.subTest(mode=mode, code=code),
                patch.object(httpx2.HTTPTransport, 'handle_request', return_value=error) as send,
            ):
                response = self.request(ChatAITestingAPI(), CHAT_AI_API_TYPE=mode)
                self.assertEqual(response.status_code, 400)
                self.assertNotIn('private key', str(response.data))
                send.assert_called_once()
