import asyncio
import datetime
from typing import TYPE_CHECKING

from asgiref.typing import ASGIReceiveCallable, ASGISendCallable
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer, JsonWebsocketConsumer
from django.utils import timezone
from rest_framework.renderers import JSONRenderer

from common.db.utils import safe_db_connection
from common.utils import get_logger
from common.websocket import SubscriptionWebsocketMixin
from terminal.const import TaskNameType
from terminal.models import Session, Terminal
from terminal.serializers import TaskSerializer, StatSerializer
from .mixin import LokiMixin
from .signal_handlers import component_event_chan

if TYPE_CHECKING:
    from channels.consumer import _ChannelScope

logger = get_logger(__name__)


class TerminalTaskWebsocket(SubscriptionWebsocketMixin, JsonWebsocketConsumer):
    terminal: Terminal = None

    def connect(self):
        user = self.scope["user"]
        if user.is_authenticated and user.terminal:
            self.accept()
            self.terminal = user.terminal
            self.register_subscription(self.watch_component_event())
        else:
            self.close()

    def receive_json(self, content, **kwargs):
        req_type = content.get('type')
        if req_type == "status":
            payload = content.get('payload')
            self.handle_status(payload)

    def handle_status(self, content):
        serializer = StatSerializer(data=content)
        if not serializer.is_valid():
            logger.error('Invalid status data: {}'.format(serializer.errors))
            return
        serializer.validated_data["terminal"] = self.terminal
        session_ids = serializer.validated_data.pop('sessions', [])
        Session.set_sessions_active(session_ids)
        with safe_db_connection():
            serializer.save()

    def send_tasks_msg(self, task_id=None):
        content = self.get_terminal_tasks(task_id)
        self.send(bytes_data=content)

    def get_terminal_tasks(self, task_id=None):
        with safe_db_connection():
            critical_time = timezone.now() - datetime.timedelta(minutes=10)
            tasks = self.terminal.task_set.filter(is_finished=False, date_created__gte=critical_time)
            if task_id:
                tasks = tasks.filter(id=task_id)
            serializer = TaskSerializer(tasks, many=True)
            return JSONRenderer().render(serializer.data)

    def watch_component_event(self):
        # 先发一次已有的任务
        self.send_tasks_msg()

        ws = self

        def handle_task_msg_recv(msg):
            logger.debug('New component task msg recv: {}'.format(msg))
            msg_type = msg.get('type')
            payload = msg.get('payload')
            if msg_type in TaskNameType.names:
                ws.send_tasks_msg(payload.get('id'))

        return component_event_chan.subscribe(handle_task_msg_recv)


class LokiTailWebsocket(AsyncJsonWebsocketConsumer, LokiMixin):
    _tail_task: asyncio.Task[None] | None = None

    async def __call__(self, scope: '_ChannelScope', receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # ASGI cancellation can bypass websocket.disconnect.
            await self._stop_tail()

    def _can_connect(self) -> bool:
        user = self.scope.get('user')
        return user is not None and user.is_authenticated and user.is_superuser

    async def connect(self) -> None:
        if await database_sync_to_async(self._can_connect)():
            await self.accept()
            logger.info('Loki tail websocket connected')
        else:
            await self.close()

    async def receive_json(self, content: dict[str, object], **kwargs: object) -> None:
        if not content:
            return
        query = self.create_loki_query(content.get('components'), content.get('search', ''))
        await self._stop_tail()
        self._tail_task = asyncio.create_task(self._relay_tail(query))

    async def _relay_tail(self, query: str) -> None:
        task = asyncio.current_task()
        try:
            from websockets.legacy.client import connect

            url = self.get_loki_client().tail_ws_url(query)
            async with connect(url, close_timeout=1) as upstream:
                async for message in upstream:
                    if task is not None and task.cancelling():
                        return
                    if isinstance(message, str):
                        await self.send(text_data=message)
                    else:
                        await self.send(bytes_data=bytes(message))
        except Exception as exc:
            # A failed upstream must not prevent a new query on this socket.
            logger.warning('Loki tail stream stopped (%s)', type(exc).__name__)
        finally:
            if self._tail_task is task:
                self._tail_task = None

    async def _stop_tail(self) -> None:
        task = self._tail_task
        if task is None:
            return
        if not task.cancelling():
            task.cancel()
        # Don't interrupt the closing handshake if ASGI cancels a query switch.
        await asyncio.shield(asyncio.gather(task, return_exceptions=True))
        self._tail_task = None

    async def disconnect(self, code: int) -> None:
        await self._stop_tail()
