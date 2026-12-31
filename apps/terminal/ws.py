import asyncio
import datetime
import threading
from collections import OrderedDict
from time import monotonic
from typing import TYPE_CHECKING
from uuid import UUID

from asgiref.typing import ASGIReceiveCallable, ASGISendCallable
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer, JsonWebsocketConsumer
from django.utils import timezone
from rest_framework.renderers import JSONRenderer

from common.db.utils import safe_db_connection
from common.utils import get_logger, parse_uuid
from common.utils.connection import Subscription
from common.websocket import SubscriptionWebsocketMixin
from terminal.models import Task, Terminal
from terminal.serializers import TaskSerializer, StatSerializer
from .mixin import LokiMixin
from .signal_handlers import terminal_task_channel

if TYPE_CHECKING:
    from channels.consumer import _ChannelScope

logger = get_logger(__name__)


class TerminalTaskWebsocket(SubscriptionWebsocketMixin, JsonWebsocketConsumer):
    terminal: Terminal
    reconcile_interval = 120

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._task_lock = threading.Lock()
        self._sent_at: OrderedDict[UUID, float] = OrderedDict()
        self._next_reconcile = monotonic() + self.reconcile_interval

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

    def handle_status(self, content: dict) -> None:
        serializer = StatSerializer(data=content)
        if not serializer.is_valid():
            logger.error('Invalid status data: {}'.format(serializer.errors))
            return
        with safe_db_connection():
            serializer.save(terminal=self.terminal)
        self.send_tasks_msg(periodic=True)

    def send_tasks_msg(self, task_id: UUID | None = None, *, periodic: bool = False) -> None:
        # Heartbeats and Redis use different threads. Mark a delivery only after sending it.
        with self._task_lock:
            now = monotonic()
            if periodic and now < self._next_reconcile:
                return
            # Expire entries on live notifications too, even if a component stops heartbeating.
            while self._sent_at and now - next(iter(self._sent_at.values())) >= self.reconcile_interval:
                self._sent_at.popitem(last=False)
            if task_id is None:
                self._next_reconcile = now + self.reconcile_interval
            elif task_id in self._sent_at:
                return

            with safe_db_connection():
                tasks = Task.objects.filter(
                    terminal=self.terminal, is_finished=False,
                    date_created__gte=timezone.now() - datetime.timedelta(minutes=10),
                )
                if task_id is not None:
                    # A missed lock event must not be replayed after a later unlock.
                    # Scope both the notification and its pending siblings to this terminal.
                    tasks = tasks.filter(args=tasks.filter(pk=task_id).values('args')[:1])
                pending = [
                    task for task in tasks.order_by('date_created', 'id') if task.pk not in self._sent_at
                ]
                if not pending:
                    return
                content = JSONRenderer().render(TaskSerializer(pending, many=True).data)
            self.send(bytes_data=content)
            self._sent_at.update((task.pk, now) for task in pending)

    def handle_task_event(self, msg: object) -> None:
        task_id = parse_uuid(msg)
        if task_id is not None:
            self.send_tasks_msg(task_id)

    def watch_component_event(self) -> Subscription:
        channel = terminal_task_channel(self.terminal.pk)
        return channel.subscribe(self.handle_task_event, on_subscribe=self.send_tasks_msg)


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
