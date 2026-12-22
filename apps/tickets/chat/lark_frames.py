"""Binary WebSocket framing shared by Feishu and Lark (pbbp2.proto)."""
import base64
import json
import time
from collections.abc import Callable
from typing import Any

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from google.protobuf.message import DecodeError


def frame_type() -> Any:
    # Only the transport envelope is protobuf. Keep unknown extension fields intact on ACK.
    schema = descriptor_pb2.FileDescriptorProto(name='pbbp2.proto', syntax='proto2')
    header = schema.message_type.add(name='Header')
    field = descriptor_pb2.FieldDescriptorProto
    for number, name in enumerate(('key', 'value'), 1):
        header.field.add(name=name, number=number, label=field.LABEL_REQUIRED, type=field.TYPE_STRING)
    frame = schema.message_type.add(name='Frame')
    for number, name in enumerate(('SeqID', 'LogID', 'service', 'method'), 1):
        frame.field.add(name=name, number=number, label=field.LABEL_REQUIRED,
                        type=field.TYPE_UINT64 if number <= 2 else field.TYPE_INT32)
    frame.field.add(name='headers', number=5, label=field.LABEL_REPEATED, type=field.TYPE_MESSAGE, type_name='.Header')
    frame.field.add(name='payload', number=8, label=field.LABEL_OPTIONAL, type=field.TYPE_BYTES)
    pool = descriptor_pool.DescriptorPool()
    pool.Add(schema)
    return message_factory.GetMessageClass(pool.FindMessageTypeByName('Frame'))


Frame = frame_type()


def ping(service: int) -> bytes:
    frame = Frame(SeqID=0, LogID=0, service=service, method=0)
    frame.headers.add(key='type', value='ping')
    return frame.SerializeToString()


class Frames:
    def __init__(self, pong: Callable[[], None]) -> None:
        self.pong = pong
        self.parts: dict[str, tuple[float, list[bytes]]] = {}

    def decode(self, raw: bytes) -> tuple[Any, dict] | None:
        try:
            frame = Frame.FromString(raw)
        except DecodeError as exc:
            raise ValueError('Invalid Lark frame') from exc
        headers = {item.key: item.value for item in frame.headers}
        if frame.method == 0 and headers.get('type') == 'pong':
            self.pong()
            return None
        if frame.method != 1 or headers.get('type') != 'event':
            return None
        total = int(headers.get('sum', 1))
        payload = frame.payload
        if total > 1:
            now = time.monotonic()
            self.parts = {k: v for k, v in self.parts.items() if now - v[0] < 5}
            key, seq = headers['message_id'], int(headers['seq'])
            if total > 32 or not 0 <= seq < total or (len(self.parts) >= 16 and key not in self.parts):
                raise ValueError('Invalid fragment count')
            _, parts = self.parts.setdefault(key, (now, [b''] * total))
            if len(parts) != total or len(payload) > 32768:
                raise ValueError('Invalid fragment size')
            parts[seq] = payload
            if not all(parts):
                return None
            del self.parts[key]
            payload = b''.join(parts)
        return frame, json.loads(payload)


def reply(frame: Any, elapsed_ms: int, toast: str = '') -> bytes:
    result: dict[str, Any] = {'code': 200}
    if toast:
        body = json.dumps({'toast': {'type': 'info', 'content': toast}})
        result['data'] = base64.b64encode(body.encode()).decode()
    frame.headers.add(key='biz_rt', value=str(elapsed_ms))
    frame.payload = json.dumps(result).encode()
    return frame.SerializeToString()
