from datetime import datetime, timedelta, timezone
from select import select
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from celery import Celery
from celery.worker import state
from kombu import Queue
from kombu.asynchronous.hub import Hub

from ops.celery.queue_consumer import QueueConsumerStep, QueueConsumers
from ops.celery.queue_pool import QueueThreadPool


def identity(value: str = '') -> str:
    return value


class QueueConsumerTests(TestCase):
    def setUp(self) -> None:
        self.app = Celery('queue-consumer-tests', broker='memory://', fixups=[], set_as_current=False)
        self.addCleanup(self.app.close)
        self.app.conf.update(task_queues=(Queue('celery'), Queue('ansible')), worker_eta_task_limit=6)
        self.task = self.app.task(name='queue-tests.identity', shared=False)(identity)
        self.conn = self.app.connection_for_read()
        self.addCleanup(self.conn.close)
        self.conn.connect()
        # Exercise real Kombu channels and real Celery strategies without a broker service.
        self.enterContext(patch.object(self.conn.transport, 'driver_type', 'redis'))
        self.pool = Mock(spec=QueueThreadPool)
        self.pool.queue_limits = {'celery': 2, 'ansible': 2}
        self.pool.queue_outstanding = {'celery': 0, 'ansible': 0}
        self.worker = SimpleNamespace(
            app=self.app, connection=self.conn, task_consumer=self.app.amqp.TaskConsumer(self.conn.default_channel),
            pool=self.pool, hostname='test@localhost', restart_count=0, prefetch_multiplier=2,
            controller=SimpleNamespace(state=state), on_task_request=Mock(), on_task_message=set(),
            on_decode_error=Mock(), timer=Mock(), hub=None, _pending_operations=[], task_buckets={},
            disable_rate_limits=True, event_dispatcher=None, connection_errors=self.conn.connection_errors,
        )
        self.step = QueueConsumerStep(self.worker)

    def start(self) -> QueueConsumers:
        self.step.start(self.worker)
        group = self.worker.task_consumer
        self.addCleanup(group.close)
        group.consume()
        return group

    def publish(self, queue: str, eta: datetime | None = None) -> None:
        message = self.app.amqp.create_task_message(str(uuid4()), self.task.name, eta=eta)
        self.conn.Producer().publish(
            message.body, headers=message.headers, **message.properties,
            exchange='', routing_key=queue, serializer='json',
        )
        self.conn.drain_events(timeout=1)

    def test_channels_and_delivery_credit_are_independent(self) -> None:
        self.app.conf.worker_disable_prefetch = True
        self.assertTrue(self.step.include_if(self.worker))
        group = self.start()
        ordinary = group.default.channel.qos
        heavy = group.ansible.channel.qos
        self.assertIsNot(ordinary, heavy)
        self.assertEqual((ordinary.prefetch_count, heavy.prefetch_count), (4, 4))
        self.pool.queue_outstanding['ansible'] = 2
        self.assertFalse(heavy.can_consume())
        self.assertTrue(ordinary.can_consume())
        self.assertEqual({q.name for q in group.queues}, {'ansible', 'celery'})
        group.cancel_by_queue('ansible')
        self.assertFalse(group.consuming_from('ansible'))
        group.add_queue(self.app.amqp.queues['ansible'])
        group.consume()
        self.assertTrue(group.consuming_from('ansible'))

    def test_eta_and_ack_use_the_original_delivery_channel(self) -> None:
        group = self.start()
        self.publish('ansible', eta=datetime.now(timezone.utc) + timedelta(minutes=1))
        self.assertEqual((group.default.qos.value, group.ansible.qos.value), (4, 5))
        self.assertIsNone(group.prev)
        group.update()
        self.assertEqual(group.value, group.prev)
        _, apply_eta_task, args = self.worker.timer.call_at.call_args.args
        apply_eta_task(*args)
        self.assertEqual((group.default.qos.value, group.ansible.qos.value), (4, 4))
        request = self.worker.on_task_request.call_args.args[0]
        self.addCleanup(state.task_ready, request)
        self.assertEqual(request.delivery_info['routing_key'], 'ansible')
        group.cancel()
        request.acknowledge()
        group.ansible.perform_pending_operations()
        self.assertTrue(request.acknowledged)

    def test_reconnect_reduces_and_restores_only_the_busy_queue(self) -> None:
        self.worker.restart_count = 1
        self.pool.queue_outstanding['ansible'] = 1
        group = self.start()
        self.assertEqual((group.default.qos.value, group.ansible.qos.value), (4, 2))
        self.publish('ansible')
        request = self.worker.on_task_request.call_args.args[0]
        self.addCleanup(state.task_ready, request)
        request.acknowledge()
        group.ansible.perform_pending_operations()
        self.assertEqual((group.default.qos.value, group.ansible.qos.value), (4, 4))

    def test_rejection_uses_the_heavy_channel(self) -> None:
        group = self.start()
        self.publish('ansible')
        request = self.worker.on_task_request.call_args.args[0]
        self.addCleanup(state.task_ready, request)
        with patch.object(group.ansible.channel, 'basic_reject', wraps=group.ansible.channel.basic_reject) as heavy:
            with patch.object(group.default.channel, 'basic_reject') as ordinary:
                request.reject(requeue=False)
                group.ansible.perform_pending_operations()
        heavy.assert_called_once()
        ordinary.assert_not_called()

    def test_deselected_ansible_stays_unsubscribed_on_reconnect(self) -> None:
        self.worker.restart_count = 1
        self.worker.task_consumer.queues = [q for q in self.worker.task_consumer.queues if q.name == 'celery']
        group = self.start()
        self.assertFalse(group.consuming_from('ansible'))
        self.assertTrue(group.consuming_from('celery'))

    def assert_slot_wakes_redis(self) -> None:
        self.worker.hub = Hub()
        self.addCleanup(self.worker.hub.close)
        self.start()
        self.addCleanup(self.step.stop, self.worker)
        wakeup = self.step.wakeup
        self.assertIsNotNone(wakeup)
        assert wakeup is not None
        notify = self.pool.on_slot_available
        notify()
        self.assertTrue(select([wakeup.reader], [], [], 0.5)[0])
        wakeup.drain()
        self.assertFalse(select([wakeup.reader], [], [], 0)[0])
        self.step.stop(self.worker)
        notify()
        self.assertIsNone(self.pool.on_slot_available)

    def test_prefetched_queue_releases_delivery_credit_without_waiting_for_a_timer(self) -> None:
        self.app.conf.worker_disable_prefetch = False
        self.assert_slot_wakes_redis()

    def test_disabled_prefetch_wakes_redis_when_an_executor_has_capacity(self) -> None:
        self.app.conf.worker_disable_prefetch = True
        self.assert_slot_wakes_redis()

    def test_other_pools_are_unaffected(self) -> None:
        self.worker.pool = object()
        self.assertFalse(self.step.include_if(self.worker))
