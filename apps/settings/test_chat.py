import json
import ssl
from unittest.mock import patch

import httpx
from django.test import SimpleTestCase, override_settings
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory

from settings.api.chat import ChatAIModelsAPI, ChatAITestingAPI


@override_settings(
    CHAT_AI_ENABLED=True, CHAT_AI_METHOD='api', CHAT_AI_MODEL='m',
    CHAT_AI_BASE_URL='https://provider.example/v1', CHAT_AI_API_KEY='',
    CHAT_AI_PROVIDER='openai_compatible', CHAT_AI_API_TYPE='auto',
    CHAT_AI_PROXY='', CHAT_AI_IGNORE_VERIFY_CERTS=False,
)
class ChatAIConnectionTests(SimpleTestCase):
    def request(self, view: ChatAIModelsAPI | ChatAITestingAPI, **draft: object) -> Response:
        request = APIRequestFactory().post('/', draft, format='json')
        return view.post(view.initialize_request(request))

    def test_model_discovery_uses_draft_tls_and_proxy(self) -> None:
        with (
            patch.object(httpx.Client, '__init__', autospec=True, side_effect=httpx.Client.__init__) as init,
            patch.object(httpx.HTTPTransport, 'handle_request', return_value=httpx.Response(200, json={'data': []})),
        ):
            response = self.request(
                ChatAIModelsAPI(), CHAT_AI_PROXY='https://proxy.example:8443',
                CHAT_AI_IGNORE_VERIFY_CERTS=True,
            )
        self.assertEqual(response.status_code, 200, response.data)
        options = init.call_args.kwargs
        self.assertFalse(options['trust_env'])
        self.assertEqual(options['verify'].verify_mode, ssl.CERT_NONE)
        self.assertIs(options['proxy'].ssl_context, options['verify'])

    def test_auto_prefers_responses(self) -> None:
        def reply(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, '/v1/responses')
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
            return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, text=stream)

        with patch.object(httpx.HTTPTransport, 'handle_request', side_effect=reply) as send:
            response = self.request(ChatAITestingAPI())
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['api_type'], 'responses')
        self.assertEqual(send.call_count, 2)

    def test_chat_round_trip(self) -> None:
        def reply(request: httpx.Request) -> httpx.Response:
            paths.append(request.url.path)
            if request.url.path == responses and not mixed:
                return httpx.Response(404, json={'detail': 'Not Found'})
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
            stream = ': ping\n\n' + ''.join(f'data: {event}\n\n' for event in [*events, '[DONE]'])
            return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, text=stream)

        chat, responses = '/v1/chat/completions', '/v1/responses'
        for mode, mixed, expected in (
            ('auto', False, [responses, chat, chat]),
            ('chat_completions', False, [chat, chat]),
            ('auto', True, [responses, responses]),
        ):
            paths = []
            with (
                self.subTest(mode=mode, mixed=mixed),
                patch.object(httpx.HTTPTransport, 'handle_request', side_effect=reply),
            ):
                response = self.request(ChatAITestingAPI(), CHAT_AI_API_TYPE=mode)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data['api_type'], 'responses' if mixed else 'chat_completions')
                self.assertEqual(paths, expected)

    def test_no_fallback_for_forced_responses_or_model_errors(self) -> None:
        for mode, status, code in (
            ('responses', 404, 'unsupported_endpoint'),
            ('auto', 404, 'model_not_found'),
            ('auto', 400, 'invalid_request'),
        ):
            error = httpx.Response(status, json={'error': {'code': code, 'message': 'private key'}})
            with (
                self.subTest(mode=mode, code=code),
                patch.object(httpx.HTTPTransport, 'handle_request', return_value=error) as send,
            ):
                response = self.request(ChatAITestingAPI(), CHAT_AI_API_TYPE=mode)
                self.assertEqual(response.status_code, 400)
                self.assertNotIn('private key', str(response.data))
                send.assert_called_once()
