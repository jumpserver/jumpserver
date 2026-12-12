from collections.abc import Callable
from concurrent.futures import CancelledError
from threading import Event
from typing import Any
from unittest import TestCase
from unittest.mock import Mock

from ops.celery.queue_pool import QueueThreadPool


def submit(
    pool: QueueThreadPool, key: str, work: Callable[[], Any], **options: Any,
) -> Any:
    request = {'delivery_info': {'routing_key': key}}
    options.setdefault('callback', lambda _: None)
    return pool.apply_async(
        lambda *_: work(), args=('task-name', 'task-id', request, b'', None, None),
        **options,
    )


class QueueThreadPoolTests(TestCase):
    def test_wakes_consumer_only_when_a_full_queue_can_admit_again(self) -> None:
        pool = QueueThreadPool(4)
        releases = [Event() for _ in range(3)]
        started = [Event() for _ in range(3)]
        notified = Event()
        snapshots = []

        def notify() -> None:
            snapshots.append(pool.queue_outstanding)
            notified.set()

        def hold(i: int) -> None:
            started[i].set()
            if not releases[i].wait(5):
                raise TimeoutError('test did not release task')

        pool.on_slot_available = notify
        try:
            for i in range(3):
                submit(pool, 'ansible', lambda i=i: hold(i))
            self.assertTrue(started[0].wait(5))
            self.assertTrue(started[1].wait(5))
            releases[0].set()
            self.assertTrue(started[2].wait(5))
            self.assertFalse(notified.is_set())
            releases[1].set()
            self.assertTrue(notified.wait(5))
        finally:
            for release in releases:
                release.set()
            pool.stop()
        self.assertEqual(snapshots, [{'celery': 0, 'ansible': 1}])
        self.assertIsNone(pool.on_slot_available)

    def test_wakeup_failure_does_not_change_the_task_result(self) -> None:
        pool = QueueThreadPool(2)
        attempted = Event()

        def notify() -> None:
            attempted.set()
            raise OSError('wakeup channel closed')

        pool.on_slot_available = notify
        completed = Mock()
        with self.assertLogs('ops.celery.queue_pool', level='ERROR'):
            try:
                result = submit(pool, 'celery', lambda: 'done', callback=completed)
                result.get(timeout=5)
                self.assertTrue(attempted.wait(5))
            finally:
                pool.stop()
        completed.assert_called_once_with('done')
        self.assertEqual(pool.queue_outstanding, {'celery': 0, 'ansible': 0})

    def test_each_queue_can_run_when_the_other_queue_has_a_backlog(self) -> None:
        for busy, free in [('ansible', 'celery'), ('celery', 'ansible')]:
            with self.subTest(busy=busy):
                pool = QueueThreadPool(2)
                started, release, second = Event(), Event(), Event()
                accepted, completed = Mock(), Mock()

                def hold() -> None:
                    started.set()
                    if not release.wait(5):
                        raise TimeoutError('test did not release the busy task')

                try:
                    submit(pool, busy, hold)
                    self.assertTrue(started.wait(5))
                    next_job = submit(pool, busy, second.set)
                    available = submit(
                        pool, free, lambda: 'free', accept_callback=accepted,
                        callback=completed,
                    )
                    available.get(timeout=5)
                    self.assertFalse(second.is_set())
                    self.assertEqual(pool.queue_outstanding[busy], 2)
                    accepted.assert_called_once()
                    completed.assert_called_once_with('free')
                    self.assertEqual(pool.info['queue-threads'], {'celery': 1, 'ansible': 1})
                finally:
                    release.set()
                    pool.stop()
                next_job.get(timeout=5)
                self.assertTrue(second.is_set())
                self.assertEqual(pool.queue_outstanding, {'celery': 0, 'ansible': 0})

    def test_unrouted_work_uses_default_queue_and_reports_exceptions(self) -> None:
        pool = QueueThreadPool(limit=4)
        try:
            self.assertEqual(pool.info['max-concurrency'], 4)
            self.assertEqual(pool.queue_limits, {'celery': 2, 'ansible': 2})
            completed = Mock()
            failed = pool.apply_async(int, args=('invalid',), callback=completed)
            with self.assertRaises(ValueError):
                failed.get(timeout=5)
            completed.assert_not_called()
            self.assertEqual(pool.info['queue-threads'], {'celery': 1, 'ansible': 0})
        finally:
            pool.stop()
        with self.assertRaises(RuntimeError):
            submit(pool, 'ansible', lambda: None)
        self.assertEqual(pool.queue_outstanding, {'celery': 0, 'ansible': 0})

    def test_cold_shutdown_cancels_waiting_jobs_without_accepting_them(self) -> None:
        pool = QueueThreadPool(2)
        running, release = Event(), Event()
        waiting_accept = Mock()

        def hold() -> None:
            running.set()
            if not release.wait(5):
                raise TimeoutError('test did not release the running task')

        try:
            active = submit(pool, 'ansible', hold)
            self.assertTrue(running.wait(5))
            pending = submit(pool, 'ansible', lambda: None, accept_callback=waiting_accept)
            pool.terminate()
            with self.assertRaises(CancelledError):
                pending.get(timeout=5)
            waiting_accept.assert_not_called()
            self.assertEqual(pool.queue_outstanding, {'celery': 0, 'ansible': 1})
            with self.assertRaises(NotImplementedError):
                pool.terminate_job(123)
        finally:
            release.set()
            pool.stop()
        active.wait(timeout=5)
        self.assertEqual(pool.queue_outstanding, {'celery': 0, 'ansible': 0})

    def test_concurrency_is_split_into_two_positive_equal_limits(self) -> None:
        for limit in (0, 1, 3):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                QueueThreadPool(limit)
