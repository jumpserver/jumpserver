import json
import re
import secrets
from collections.abc import Iterable, Iterator
from itertools import chain
from typing import TYPE_CHECKING, Any

import httpx
from django.conf import settings
from django.utils.functional import Promise
from django.utils.translation import gettext_lazy as _
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.generics import GenericAPIView
from rest_framework.request import Request
from rest_framework.response import Response

from .. import serializers
from ..models import ChatAIConfig, get_chat_ai_config

if TYPE_CHECKING:
    from openai import APIResponse, APIStatusError, OpenAI
    from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam
    from openai.types.responses import ResponseInputParam, ToolParam
    from openai.types.shared_params import FunctionDefinition


class ProbeError(ValueError):
    """A local capability check failed with a message safe to show in settings."""


class ChatAIProviderMixin:
    serializer_class = serializers.ChatAISettingSerializer
    rbac_perms = {
        'POST': 'settings.change_chatai'
    }

    def get_config(self, request: Request) -> ChatAIConfig:
        serializer = self.serializer_class(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        config = get_chat_ai_config(serializer.validated_data)
        base_url = config['base_url'].rstrip('/')
        if not base_url:
            raise ValidationError({'CHAT_AI_BASE_URL': _('Enter a valid HTTP or HTTPS URL.')})
        if config['api_type'] == 'auto' and (
            base_url.endswith('/chat/completions') or
            settings.CHAT_AI_PROVIDER.lower() == 'chat_completions'
        ):
            config['api_type'] = 'chat_completions'
        for endpoint in ('/chat/completions', '/responses'):
            if base_url.endswith(endpoint):
                base_url = base_url.removesuffix(endpoint)
                break
        config['base_url'] = base_url
        return config

    @staticmethod
    def get_client(config: ChatAIConfig) -> 'OpenAI':
        import openai

        tls = httpx.create_ssl_context(verify=not config['ignore_verify_certs'], trust_env=False)
        proxy = config['proxy'] or None
        if proxy and proxy.lower().startswith('https://'):
            proxy = httpx.Proxy(proxy, ssl_context=tls)
        kwargs = {
            'base_url': config['base_url'],
            'api_key': config['api_key'] or 'not-required',
            'timeout': settings.CHAT_AI_MODEL_TIMEOUT,
            'http_client': httpx.Client(proxy=proxy, verify=tls, trust_env=False),
        }
        return openai.OpenAI(**kwargs)

    @classmethod
    def get_error_response(cls, error):
        detail = cls.get_error_detail(error)
        return Response(
            status=status.HTTP_400_BAD_REQUEST,
            data={'detail': detail},
        )

    @classmethod
    def get_error_detail(cls, error: Exception) -> str | Promise:
        import openai

        if isinstance(error, openai.APITimeoutError):
            return _(
                'The connection to the model provider timed out. Please check '
                'the Base URL, proxy, and network.'
            )

        if isinstance(error, openai.APIConnectionError):
            cause = str(error.__cause__ or error).lower()
            if any(word in cause for word in (
                'certificate verify', 'certificate_verify', 'ssl',
            )):
                return _(
                    'The model provider certificate verification failed. '
                    'Please check its HTTPS certificate.'
                )
            if any(word in cause for word in (
                'getaddrinfo', 'name or service not known',
                'nodename nor servname', 'temporary failure in name resolution',
            )):
                return _(
                    'The model provider hostname could not be resolved. Please '
                    'check the Base URL and DNS settings.'
                )
            if 'connection refused' in cause:
                return _(
                    'The model provider refused the connection. Please check '
                    'the Base URL, port, and service status.'
                )
            return _(
                'Unable to connect to the model provider. Please check the Base '
                'URL, proxy, and network.'
            )

        if isinstance(error, openai.APIStatusError):
            provider_detail, error_code, error_type = cls.get_provider_error(error)
            fingerprint = ' '.join(filter(None, (
                error_code,
                error_type,
                provider_detail,
            ))).lower()
            status_code = getattr(error, 'status_code', None)

            if status_code == 402 or any(word in fingerprint for word in (
                'insufficient balance', 'insufficient_balance',
                'insufficient quota', 'insufficient_quota',
            )):
                return _(
                    'The model provider account has insufficient balance. '
                    'Please recharge it and try again.'
                )
            if status_code == 401 or any(word in fingerprint for word in (
                'invalid_api_key', 'authentication', 'unauthorized',
            )):
                return _(
                    'Authentication with the model provider failed. Please '
                    'check the API key.'
                )
            if status_code == 403:
                return _(
                    'The model provider denied access. Please check the API key '
                    'permissions.'
                )
            if any(word in fingerprint for word in (
                'model_not_found', 'model not found', 'unknown model',
                'model does not exist',
            )):
                return _(
                    'The selected model does not exist or is unavailable. '
                    'Please check the model and Base URL.'
                )
            if status_code == 404:
                return _(
                    'The model provider endpoint was not found. Please check '
                    'the Base URL.'
                )
            if status_code == 429:
                return _(
                    'The model provider request limit was exceeded. Please try '
                    'again later.'
                )
            if status_code and status_code >= 500:
                return _(
                    'The model provider service is temporarily unavailable. '
                    'Please try again later.'
                )
            return _('Model provider request failed (HTTP {status_code}).').format(
                status_code=status_code or '-',
            )

        # Provider bodies and transport exceptions can echo credentials.
        if isinstance(error, ProbeError):
            return str(error)
        return _('Unable to connect to the model provider')

    @staticmethod
    def get_provider_error(error):
        body = getattr(error, 'body', None)
        if isinstance(body, dict):
            body = body.get('error', body)
            if isinstance(body, dict):
                detail = str(body.get('message') or '').strip()
                code = str(body.get('code') or '').strip()
                error_type = str(body.get('type') or '').strip()
                return detail, code, error_type
            if body:
                return str(body).strip(), '', ''

        message = str(getattr(error, 'message', '') or '').strip()
        message = re.sub(r'^Error code:\s*\d+\s*-\s*', '', message)
        if message.startswith(('{', '[')):
            message = ''
        return message, '', ''


class ChatAIModelsAPI(ChatAIProviderMixin, GenericAPIView):
    def post(self, request):
        config = self.get_config(request)
        client = None
        try:
            client = self.get_client(config)
            response = client.models.list()
            model_ids = sorted({
                str(item.id) for item in response.data
                if getattr(item, 'id', None)
            })
        except Exception as error:
            return self.get_error_response(error)
        finally:
            if client is not None:
                client.close()

        models = [{'id': model_id, 'label': model_id} for model_id in model_ids]
        return Response({'count': len(models), 'models': models})


class ChatAITestingAPI(ChatAIProviderMixin, GenericAPIView):
    tool_name = 'get_jumpserver_health_check_nonce'

    @classmethod
    def unsupported_endpoint(cls, error: 'APIStatusError') -> bool:
        # Mirror Kael's endpoint selection. Never retry a failed model invocation.
        if error.status_code in (405, 501):
            return True
        if error.status_code not in (400, 404, 422):
            return False
        message, code, _type = cls.get_provider_error(error)
        code = code.lower()
        message = (message or error.response.text[:32768]).lower()
        if code in ('model_not_found', 'response_not_found', 'previous_response_not_found', 'context_length_exceeded'):
            return False
        if code in ('unsupported_endpoint', 'unsupported_api', 'endpoint_not_supported'):
            return True
        if any(hint in message for hint in (
            'only supports chat completions', 'responses api is not supported',
            'does not support the responses api', 'does not support responses api',
            'does not support /responses', 'not supported in the v1/responses endpoint',
        )):
            return True
        if '/responses' in message and ('unsupported endpoint' in message or 'unknown endpoint' in message):
            return True
        return error.status_code == 404 and 'model' not in code + message and 'previous_response' not in message

    @staticmethod
    def events(stream: 'APIResponse') -> Iterator[dict | None]:
        # Decode SSE before picking a schema. Some Responses routes return Chat
        # chunks with HTTP 200. Preserve [DONE] to detect truncated Chat streams.
        content_type = stream.headers.get('content-type', '').split(';', 1)[0]
        if content_type.strip().lower() != 'text/event-stream':
            raise ProbeError(_('The model provider did not return an event stream.'))
        data = []
        size = 0
        for line in stream.iter_lines():
            size += len(line) + 1
            if size > 4 * 1024 * 1024:
                raise ProbeError(_('The model test response was too large.'))
            if line.startswith('data:'):
                data.append(line[5:].lstrip(' '))
            elif not line and data:
                payload = '\n'.join(data).strip()
                data.clear()
                if payload == '[DONE]':
                    yield None
                    return
                if payload:
                    event = json.loads(payload)
                    if not isinstance(event, dict):
                        raise ProbeError(_('Invalid model stream event.'))
                    yield event

    @classmethod
    def stream_response(
        cls, client: 'OpenAI', model: str, inputs: 'ResponseInputParam',
        tools: list['ToolParam'], detect_chat: bool,
    ) -> tuple[list[dict], str]:
        output = {}
        text_deltas = {}
        argument_deltas = {}
        completed = None
        with client.responses.with_streaming_response.create(
            model=model, input=inputs, tools=tools, stream=True, store=False,
            include=['reasoning.encrypted_content'],
        ) as stream:
            events = cls.events(stream)
            for index, event in enumerate(events):
                if event is None:
                    break
                if detect_chat and index == 0 and (
                    'choices' in event or event.get('object') == 'chat.completion.chunk'
                ):
                    return cls.chat_output(chain([event], events))
                kind = event.get('type')
                if kind in ('error', 'response.failed', 'response.incomplete') or event.get('error'):
                    raise ProbeError(_('The Responses API stream failed.'))
                if kind == 'response.output_item.done':
                    output[event['output_index']] = event['item']
                elif kind == 'response.output_text.delta':
                    key = (event['output_index'], event['content_index'])
                    text_deltas[key] = text_deltas.get(key, '') + event['delta']
                elif kind == 'response.function_call_arguments.delta':
                    key = event['output_index']
                    argument_deltas[key] = argument_deltas.get(key, '') + event['delta']
                elif kind == 'response.completed':
                    completed = event['response']
                    break

        if not completed or completed.get('status') != 'completed' or completed.get('error'):
            raise ProbeError(_(
                'The Responses API stream ended without a successful completion event.'
            ))

        expected_text = {}
        for index, item in output.items():
            if item.get('status') not in (None, 'completed'):
                raise ProbeError(_(
                    'The Responses API stream returned an incomplete output item.'
                ))
            if item['type'] == 'message':
                for content_index, content in enumerate(item['content']):
                    if content['type'] == 'output_text' and content['text']:
                        expected_text[index, content_index] = content['text']

        if expected_text != {key: value for key, value in text_deltas.items() if value}:
            raise ProbeError(_(
                'The Responses API text stream is missing or does not match the final output.'
            ))
        for index, arguments in argument_deltas.items():
            item = output.get(index, {})
            if item.get('type') != 'function_call' or item.get('arguments') != arguments:
                raise ProbeError(_(
                    'The Responses API tool argument stream does not match the final tool call.'
                ))
        return [output[index] for index in sorted(output)], ''.join(
            expected_text[key] for key in sorted(expected_text)
        )

    @classmethod
    def stream_chat(
        cls, client: 'OpenAI', model: str, messages: list['ChatCompletionMessageParam'],
        tools: list['ChatCompletionToolParam'],
    ) -> tuple[list[dict], str]:
        with client.chat.completions.with_streaming_response.create(
            model=model, messages=messages, tools=tools, stream=True,
            stream_options={'include_usage': True},
        ) as stream:
            return cls.chat_output(cls.events(stream))

    @staticmethod
    def chat_output(events: Iterable[dict | None]) -> tuple[list[dict], str]:
        invalid = _('The Chat Completions stream was invalid or incomplete.')
        text = ''
        call = {}
        finish = None
        for chunk in events:
            if chunk is None:
                if finish == 'stop' or (finish == 'tool_calls' and call):
                    output = []
                    if text:
                        output.append({'type': 'message', 'role': 'assistant', 'content': [
                            {'type': 'output_text', 'text': text},
                        ]})
                    if call:
                        output.append(call)
                    return output, text
                break
            choices = chunk.get('choices')
            if chunk.get('error') or (choices is None and not chunk.get('usage')):
                raise ProbeError(invalid)
            if not choices:
                continue
            if finish or len(choices) != 1 or choices[0].get('index', 0) != 0:
                raise ProbeError(invalid)
            delta = choices[0].get('delta') or {}
            text += delta.get('content') or ''
            finish = choices[0].get('finish_reason')
            for index, part in enumerate(delta.get('tool_calls') or []):
                if part.get('index', index) != 0 or part.get('type', 'function') != 'function':
                    raise ProbeError(invalid)
                if not call:
                    call = {'type': 'function_call', 'call_id': '', 'name': '', 'arguments': ''}
                if part.get('id'):
                    if call['call_id'] and call['call_id'] != part['id']:
                        raise ProbeError(invalid)
                    call['call_id'] = part['id']
                function = part.get('function') or {}
                call['name'] += function.get('name') or ''
                call['arguments'] += function.get('arguments') or ''
            if len(text) + len(call.get('arguments', '')) + len(call.get('name', '')) > 65536:
                raise ProbeError(invalid)
        raise ProbeError(invalid)

    @classmethod
    def validate_tool_call(cls, output: list[dict]) -> dict:
        tool_calls = [item for item in output if item['type'] == 'function_call']
        if not tool_calls:
            raise ProbeError(_(
                'The provider is reachable, but the selected model '
                'does not support the required tool calls'
            ))
        if len(tool_calls) == 1:
            call = tool_calls[0]
            try:
                arguments = json.loads(call.get('arguments', ''))
            except (TypeError, ValueError):
                arguments = None
            call_id = call.get('call_id')
            if (
                call.get('name') == cls.tool_name and
                isinstance(call_id, str) and call_id.strip() and arguments == {}
            ):
                return call
        raise ProbeError(_(
            'The model returned an invalid health-check tool call '
            '(name, call ID, or arguments).'
        ))

    def post(self, request: Request) -> Response:
        import openai

        config = self.get_config(request)
        if not config['model']:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={'detail': _('Please select or enter a model first')},
            )

        client = None
        try:
            client = self.get_client(config).with_options(max_retries=0)
            prompt = (
                'Call get_jumpserver_health_check_nonce exactly once with '
                'no arguments to obtain the JumpServer health-check nonce. '
                'Do not answer without calling it. After receiving the tool '
                'result, reply with only the exact value of result.nonce, '
                'without any other text, quotes, or formatting.'
            )
            function: FunctionDefinition = {
                'name': self.tool_name,
                'description': (
                    'Return the private nonce required to complete '
                    'the JumpServer model capability test.'
                ),
                'parameters': {
                    'type': 'object',
                    'properties': {},
                    'required': [],
                    'additionalProperties': False,
                },
            }
            model = config['model']
            api_type = config['api_type']
            detect_chat = api_type == 'auto'
            inputs: list[Any] = [{'role': 'user', 'content': prompt}]
            tools: list[ToolParam] = [{
                'type': 'function', 'name': self.tool_name, 'strict': False,
                'description': function.get('description'), 'parameters': function.get('parameters'),
            }]
            output: list[dict] = []
            # Only an HTTP rejection of the first Responses request can switch
            # protocols. Never replay a stream or a tool result.
            if api_type != 'chat_completions':
                try:
                    output, text = self.stream_response(client, model, inputs, tools, detect_chat)
                    api_type = 'responses'
                except openai.APIStatusError as error:
                    if api_type != 'auto' or not self.unsupported_endpoint(error):
                        raise
                    api_type = 'chat_completions'

            # Only the tool result contains the nonce, so an echo proves receipt.
            nonce = secrets.token_hex(16)
            result = json.dumps({'status': 'success', 'result': {'nonce': nonce}})
            if api_type == 'chat_completions':
                messages: list[ChatCompletionMessageParam] = [{'role': 'user', 'content': prompt}]
                chat_tools: list[ChatCompletionToolParam] = [{'type': 'function', 'function': function}]
                output, text = self.stream_chat(client, model, messages, chat_tools)
                call = self.validate_tool_call(output)
                messages.extend([{
                    'role': 'assistant', 'content': text or None,
                    'tool_calls': [{
                        'type': 'function', 'id': call['call_id'],
                        'function': {'name': call['name'], 'arguments': call['arguments']},
                    }],
                }, {
                    'role': 'tool', 'tool_call_id': call['call_id'], 'content': result,
                }])
                output, text = self.stream_chat(client, model, messages, chat_tools)
            else:
                call = self.validate_tool_call(output)
                # Replay the complete output including reasoning, as Kael/Codex does.
                inputs.extend(output)
                inputs.append({
                    'type': 'function_call_output', 'call_id': call['call_id'], 'output': result,
                })
                output, text = self.stream_response(client, model, inputs, tools, detect_chat)
            if any(item['type'] == 'function_call' for item in output) or text.strip() != nonce:
                raise ProbeError(_(
                    'The model did not correctly return the health-check nonce '
                    'after receiving the tool result.'
                ))
        except Exception as error:
            return self.get_error_response(error)
        finally:
            if client is not None:
                client.close()

        return Response({
            'msg': _('Test success'),
            'model': config['model'],
            'api_type': api_type,
            'responses': api_type == 'responses',
            'tool_calls': True,
            'streaming': True,
            'tool_result': True,
        })
