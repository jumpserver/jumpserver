"""Separate Redis delivery credit for the two queues in one threaded worker."""
import socket
from collections.abc import Callable
from threading import Lock
from typing import Any

from celery import bootsteps
from celery.worker.consumer.consumer import Consumer as WorkerConsumer
from celery.worker.consumer.tasks import Tasks
from kombu import Consumer, Queue
from kombu.asynchronous.hub import Hub
from kombu.common import QoS, ignore_errors
from kombu.transport.virtual.base import Channel

from .queue_pool import QueueThreadPool


class SlotWakeup:
    """Wake the Redis poll loop when an executor can accept another message."""

    def __init__(self, hub: Hub) -> None:
        self.hub = hub
        self.lock = Lock()
        self.reader, self.writer = socket.socketpair()
        try:
            self.reader.setblocking(False)
            self.writer.setblocking(False)
            hub.add_reader(self.reader.fileno(), self.drain)
        except BaseException:
            self.reader.close()
            self.writer.close()
            raise

    def notify(self) -> None:
        with self.lock:
            if self.writer.fileno() >= 0:
                try:
                    self.writer.send(b'\0')
                except BlockingIOError:
                    # A full buffer already wakes the hub.
                    pass

    def drain(self) -> None:
        self.reader.recv(4096)

    def close(self) -> None:
        fd = self.reader.fileno()
        try:
            if fd in self.hub.readers:
                self.hub.remove_reader(fd)
        finally:
            with self.lock:
                self.reader.close()
                self.writer.close()


class QueueLane(WorkerConsumer):
    """Bind the stock Celery strategy, ETA callbacks and ack recovery to one channel."""

    def __init__(self, worker: Any, name: str, consumer: Consumer) -> None:
        # Share the single event loop, timer, rate buckets, pending ack callbacks
        # and pool. Only the channel, strategy closures and prefetch state differ.
        self.__dict__.update(vars(worker))
        self.task_consumer = consumer
        if not isinstance(consumer.channel, Channel):
            raise TypeError('The isolated queue worker requires a Kombu virtual channel.')
        self.channel = consumer.channel
        self.queue_name = name
        self.prefetch_multiplier: int = worker.prefetch_multiplier
        self.initial_prefetch_count = self.max_prefetch_count
        if worker.restart_count > 0 and worker.app.conf.worker_enable_prefetch_count_reduction:
            self.initial_prefetch_count = max(
                self.prefetch_multiplier,
                self.max_prefetch_count - worker.pool.queue_outstanding[name] * self.prefetch_multiplier,
            )
        self._maximum_prefetch_restored = self.initial_prefetch_count == self.max_prefetch_count
        self.qos = QoS(consumer.qos, self.initial_prefetch_count, worker.app.conf.worker_eta_task_limit)
        self.qos.update()
        if worker.app.conf.worker_disable_prefetch:
            channel_qos = self.channel.qos
            # The stock Tasks bootstep installs a process-wide admission check on
            # the default channel. Preserve Redis' actual unacked-message limit.
            broker_can_consume = type(channel_qos).can_consume

            def can_consume() -> bool:
                return (
                    worker.pool.queue_outstanding[name] < worker.pool.queue_limits[name]
                    and broker_can_consume(channel_qos)
                )

            channel_qos.can_consume = can_consume
        self.strategies = {
            name: task.start_strategy(worker.app, self) for name, task in worker.app.tasks.items()
        }
        consumer.on_message = self.create_task_handler()

    @property
    def max_prefetch_count(self) -> int:
        return self.pool.queue_limits[self.queue_name] * self.prefetch_multiplier


class QueueConsumers:
    """Present both channels to Celery's existing event loop and remote controls."""

    def __init__(self, worker: Any, default: QueueLane, ansible: QueueLane) -> None:
        self.connection = worker.connection
        self.default = default
        self.ansible = ansible
        self.lanes = (default, ansible)
        # Celery installs a generic on_message on its event-loop facade. The
        # actual consumers already have the handlers bound to their own QoS.
        self.on_message: Callable[..., Any] | None = None

    @property
    def queues(self) -> list[Queue]:
        return [q for lane in self.lanes for q in lane.task_consumer.queues]

    def _for(self, queue: str) -> Consumer:
        return (self.ansible if queue == 'ansible' else self.default).task_consumer

    def consuming_from(self, queue: str) -> bool:
        return self._for(queue).consuming_from(queue)

    def add_queue(self, queue: Queue) -> None:
        self._for(queue.name).add_queue(queue)

    def cancel_by_queue(self, queue: str) -> None:
        self._for(queue).cancel_by_queue(queue)

    def consume(self) -> None:
        for lane in self.lanes:
            lane.task_consumer.consume()

    def cancel(self) -> None:
        # Cancel delivery on warm stop; keep the channels alive for in-flight acks.
        for lane in self.lanes:
            ignore_errors(self.connection, lane.task_consumer.cancel)

    def close(self) -> None:
        self.cancel()
        # The other channel is Kombu's connection-owned default channel.
        ignore_errors(self.connection, self.ansible.channel.close)

    @property
    def value(self) -> int:
        return sum(lane.qos.value for lane in self.lanes)

    @property
    def prev(self) -> int | None:
        # Opposite ETA changes can leave the sum unchanged while both channels
        # need a basic_qos call. Only report an exact match if every lane agrees.
        if any(lane.qos.prev != lane.qos.value for lane in self.lanes):
            return None
        return self.value

    def update(self) -> None:
        for lane in self.lanes:
            lane.qos.update()


class QueueConsumerStep(bootsteps.StartStopStep):
    requires = (Tasks,)
    wakeup: SlotWakeup | None = None

    def include_if(self, worker: Any) -> bool:
        return isinstance(worker.pool, QueueThreadPool)

    def start(self, worker: Any) -> None:
        connection = worker.connection
        if connection.transport.driver_type != 'redis':
            raise ValueError('The isolated queue worker requires a Redis or Redis Sentinel broker.')
        default_consumer = worker.task_consumer
        selected = default_consumer.queues
        default_consumer.queues = [q for q in selected if q.name != 'ansible']
        channel = connection.channel()
        try:
            ansible_queue = worker.app.amqp.queues['ansible']
            ansible_consumer = worker.app.amqp.TaskConsumer(
                channel, queues=[ansible_queue], on_decode_error=worker.on_decode_error,
            )
            if not any(q.name == 'ansible' for q in selected):
                # Keep a remote cancel_consumer effective across a reconnect.
                ansible_consumer.queues = []
            group = QueueConsumers(
                worker, QueueLane(worker, 'celery', default_consumer),
                QueueLane(worker, 'ansible', ansible_consumer),
            )
            # A thread can release a slot or queue an ack while Redis is no
            # longer polling a full lane. Wake the hub to return delivery credit.
            if worker.hub is not None:
                self.wakeup = SlotWakeup(worker.hub)
                worker.pool.on_slot_available = self.wakeup.notify
        except BaseException:
            ignore_errors(connection, channel.close)
            raise
        # Drop the original third set of per-task Request subclasses. Keep a
        # separate index for Tasks.update_strategies on the next connection.
        worker.strategies = group.default.strategies.copy()
        worker.task_consumer = worker.qos = group

    def stop(self, worker: Any) -> None:
        if self.wakeup is not None:
            worker.pool.on_slot_available = None
            self.wakeup.close()
            self.wakeup = None

    shutdown = stop

    def info(self, worker: Any) -> dict[str, Any]:
        group = worker.task_consumer
        if not isinstance(group, QueueConsumers):
            return {}
        return {'queue_prefetch_count': {lane.queue_name: lane.qos.value for lane in group.lanes}}
