import json
import secrets
from collections.abc import Iterable, Iterator, Mapping
from itertools import chain
from typing import TYPE_CHECKING, Any

import httpx
from django.conf import settings
from django.utils.functional import Promise
from django.utils.translation import gettext_lazy as _
from rest_framework import status
from rest_framework.generics import GenericAPIView
from rest_framework.request import Request
from rest_framework.response import Response

from .. import serializers
from ..models import ChatAIConfig, get_chat_ai_config

if TYPE_CHECKING:
    from openai import APIResponse, APIStatusError, OpenAI
    from openai.types.chat import ChatCompletionMessageFunctionToolCallParam, ChatCompletionMessageParam
    from openai.types.responses import ResponseInputParam
    from openai.types.shared_params import FunctionDefinition


class ProbeError(ValueError):
    """A local capability check failed with a message safe to show in settings."""


class ChatAIProviderMixin:
    serializer_class = serializers.ChatAISettingSerializer
    rbac_perms = {
        'POST': 'settings.change_chatai'
    }

    def get_config(self, request: Request) -> ChatAIConfig:
        serializer = self.serializer_class(data=request.data, partial=True, context={'check_provider': True})
        serializer.is_valid(raise_exception=True)
        config = get_chat_ai_config(serializer.validated_data)
        base_url = config['base_url'].rstrip('/')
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
            'api_key': config['api_key'].strip(),
            'timeout': settings.CHAT_AI_MODEL_TIMEOUT,
            'http_client': httpx.Client(proxy=proxy, verify=tls, trust_env=False),
        }
        return openai.OpenAI(**kwargs)

    @classmethod
    def get_error_response(cls, error: Exception) -> Response:
        return Response({'detail': cls.get_error_detail(error)}, status=status.HTTP_400_BAD_REQUEST)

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
            status_code = error.status_code
            fingerprint = f'{error.code} {error.type} {cls.provider_message(error)}'.lower()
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
            if status_code >= 500:
                return _(
                    'The model provider service is temporarily unavailable. '
                    'Please try again later.'
                )
            return _('Model provider request failed (HTTP {status_code}).').format(status_code=status_code)

        # Provider bodies and transport exceptions can echo credentials.
        if isinstance(error, ProbeError):
            return str(error)
        return _('Unable to connect to the model provider')

    @staticmethod
    def provider_message(error: 'APIStatusError') -> str:
        # The SDK unwraps error.message. Some providers return plain text or detail.
        message = error.body
        if isinstance(message, dict):
            message = message.get('message') or message.get('detail')
        return str(message or '')[:32768]


class ChatAIModelsAPI(ChatAIProviderMixin, GenericAPIView):
    def post(self, request: Request) -> Response:
        config = self.get_config(request)
        try:
            with self.get_client(config) as client:
                model_ids = sorted({
                    str(item.id) for item in client.models.list().data if getattr(item, 'id', None)
                })
        except Exception as error:
            return self.get_error_response(error)

        models = [{'id': model_id, 'label': model_id} for model_id in model_ids]
        return Response({'count': len(models), 'models': models})


class ChatAITestingAPI(ChatAIProviderMixin, GenericAPIView):
    prompt = (
        'Call get_jumpserver_health_check_nonce exactly once with no arguments to obtain the '
        'JumpServer health-check nonce. Do not answer without calling it. After receiving the '
        'tool result, reply with only the exact value of result.nonce, without any other text, '
        'quotes, or formatting.'
    )
    function: 'FunctionDefinition' = {
        'name': 'get_jumpserver_health_check_nonce',
        'description': 'Return the private nonce required to complete the JumpServer model capability test.',
        'parameters': {'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False},
    }

    @classmethod
    def unsupported_endpoint(cls, error: 'APIStatusError') -> bool:
        # Mirror Kael's endpoint selection. Never retry a failed model invocation.
        if error.status_code in (405, 501):
            return True
        if error.status_code not in (400, 404, 422):
            return False
        code = str(error.code or '').lower()
        message = cls.provider_message(error).lower()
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
    def events(stream: 'APIResponse') -> Iterator[dict]:
        content_type = stream.headers.get('content-type', '').partition(';')[0]
        if content_type.strip().lower() != 'text/event-stream':
            raise ProbeError(_('The model provider did not return an event stream.'))

        def lines() -> Iterator[bytes]:
            # Bound the response before buffering even a single unterminated line.
            size = 0
            pending = bytearray()
            after_cr = False
            for chunk in stream.iter_bytes():
                if not chunk:
                    continue
                size += len(chunk)
                if size > 4 * 1024 * 1024:
                    raise ProbeError(_('The model test response was too large.'))
                # A CRLF pair can straddle two network chunks.
                if after_cr:
                    chunk = chunk.removeprefix(b'\n')
                after_cr = chunk.endswith(b'\r')
                for part in chunk.splitlines(keepends=True):
                    pending.extend(part)
                    if part.endswith((b'\r', b'\n')):
                        yield bytes(pending).rstrip(b'\r\n')
                        pending.clear()

        # Only SSE data fields contribute to a model event. The SDK's high-level
        # iterator hides [DONE], which we need to distinguish Chat completion from EOF.
        fields = []
        for line in lines():
            if line:
                if line.startswith(b'data:') or line == b'data':
                    fields.append(line[5:].removeprefix(b' '))
                continue
            if not fields:
                continue
            payload = b'\n'.join(fields)
            fields.clear()
            if not payload:
                continue
            if payload.strip() == b'[DONE]':
                return
            try:
                data = json.loads(payload.decode('utf-8'))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ProbeError(_('Invalid model stream event.')) from error
            if not isinstance(data, dict) or data.get('error'):
                raise ProbeError(_('Invalid model stream event.'))
            yield data
        raise ProbeError(_('The model stream ended unexpectedly.'))

    @classmethod
    def stream_response(
        cls, client: 'OpenAI', model: str, inputs: 'ResponseInputParam', detect_chat: bool,
    ) -> tuple[list[dict], str]:
        output = {}
        text_deltas = {}
        argument_deltas = {}
        completed = None
        with client.responses.with_streaming_response.create(
            model=model, input=inputs, stream=True, store=False,
            tools=[{
                'type': 'function', 'strict': False, 'name': cls.function['name'],
                'description': cls.function.get('description'), 'parameters': cls.function.get('parameters'),
            }],
            include=['reasoning.encrypted_content'],
        ) as stream:
            events = cls.events(stream)
            for event in events:
                kind = event.get('type')
                if kind in ('response.created', 'response.in_progress'):
                    continue
                if detect_chat and ('choices' in event or event.get('object') == 'chat.completion.chunk'):
                    # Only mixed endpoints need a Chat result in Responses input format.
                    text, call = cls.chat_output(chain([event], events))
                    items = []
                    if text:
                        items.append({'type': 'message', 'role': 'assistant', 'content': [
                            {'type': 'output_text', 'text': text},
                        ]})
                    if call:
                        items.append({'type': 'function_call', 'call_id': call['id'], **call['function']})
                    return items, text
                detect_chat = False
                if kind in ('error', 'response.failed', 'response.incomplete'):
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
    ) -> tuple[str, 'ChatCompletionMessageFunctionToolCallParam | None']:
        with client.chat.completions.with_streaming_response.create(
            model=model, messages=messages, tools=[{'type': 'function', 'function': cls.function}],
            stream=True, stream_options={'include_usage': True},
        ) as stream:
            return cls.chat_output(cls.events(stream))

    @staticmethod
    def chat_output(events: Iterable[dict]) -> tuple[str, 'ChatCompletionMessageFunctionToolCallParam | None']:
        # The probe expects a single choice and at most one function call.
        invalid = _('The Chat Completions stream was invalid or incomplete.')
        text = name = arguments = ''
        call_id = None
        finish = None
        for chunk in events:
            choices = chunk.get('choices')
            if choices == [] or (choices is None and chunk.get('usage')):
                continue
            if finish or not choices or len(choices) != 1 or choices[0].get('index', 0) != 0:
                raise ProbeError(invalid)
            delta = choices[0].get('delta') or {}
            text += delta.get('content') or ''
            finish = choices[0].get('finish_reason')
            for index, part in enumerate(delta.get('tool_calls') or []):
                if part.get('index', index) != 0 or part.get('type', 'function') != 'function':
                    raise ProbeError(invalid)
                if call_id and part.get('id') and part['id'] != call_id:
                    raise ProbeError(invalid)
                call_id = part.get('id') or call_id or ''
                function = part.get('function') or {}
                name += function.get('name') or ''
                arguments += function.get('arguments') or ''
            if len(text) + len(arguments) + len(name) > 65536:
                raise ProbeError(invalid)
        if finish != 'stop' and not (finish == 'tool_calls' and call_id):
            raise ProbeError(invalid)
        if call_id is None:
            return text, None
        return text, {'type': 'function', 'id': call_id, 'function': {'name': name, 'arguments': arguments}}

    @classmethod
    def validate_call(cls, call_id: str, function: Mapping[str, Any]) -> None:
        try:
            arguments = json.loads(function.get('arguments', ''))
        except (TypeError, ValueError):
            arguments = None
        if (
            function.get('name') != cls.function['name'] or arguments != {} or
            not isinstance(call_id, str) or not call_id.strip()
        ):
            raise ProbeError(_(
                'The model returned an invalid health-check tool call (name, call ID, or arguments).'
            ))

    @classmethod
    def probe(cls, client: 'OpenAI', model: str, api_type: str) -> str:
        import openai

        # Only the first request can switch endpoints. Never replay a tool result.
        auto = api_type == 'auto'
        output = None
        inputs: list[Any] = [{'role': 'user', 'content': cls.prompt}]
        if api_type != 'chat_completions':
            try:
                output, _text = cls.stream_response(client, model, inputs, auto)
            except openai.APIStatusError as error:
                if not auto or not cls.unsupported_endpoint(error):
                    raise

        nonce = secrets.token_hex(16)
        result = json.dumps({'status': 'success', 'result': {'nonce': nonce}})
        if output is None:
            api_type = 'chat_completions'
            messages: list[ChatCompletionMessageParam] = [{'role': 'user', 'content': cls.prompt}]
            text, call = cls.stream_chat(client, model, messages)
            if not call:
                raise ProbeError(_('The selected model did not return the required tool call.'))
            cls.validate_call(call['id'], call['function'])
            messages.extend([
                {'role': 'assistant', 'content': text or None, 'tool_calls': [call]},
                {'role': 'tool', 'tool_call_id': call['id'], 'content': result},
            ])
            text, extra_call = cls.stream_chat(client, model, messages)
        else:
            api_type = 'responses'
            calls = [item for item in output if item.get('type') == 'function_call']
            if len(calls) != 1:
                raise ProbeError(_('The selected model did not return the required tool call.'))
            call_id = calls[0].get('call_id', '')
            cls.validate_call(call_id, calls[0])
            inputs.extend(output)
            inputs.append({'type': 'function_call_output', 'call_id': call_id, 'output': result})
            output, text = cls.stream_response(client, model, inputs, auto)
            extra_call = any(item.get('type') == 'function_call' for item in output)
        if extra_call or text.strip() != nonce:
            raise ProbeError(_(
                'The model did not correctly return the health-check nonce after receiving the tool result.'
            ))
        return api_type

    def post(self, request: Request) -> Response:
        config = self.get_config(request)
        if not config['model']:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={'detail': _('Please select or enter a model first')},
            )
        try:
            with self.get_client(config).with_options(max_retries=0) as client:
                api_type = self.probe(client, config['model'], config['api_type'])
        except Exception as error:
            return self.get_error_response(error)

        return Response({
            'msg': _('Test success'),
            'model': config['model'],
            'api_type': api_type,
            'responses': api_type == 'responses',
            'tool_calls': True,
            'streaming': True,
            'tool_result': True,
        })
