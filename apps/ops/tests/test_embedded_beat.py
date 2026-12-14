import threading
import time
import uuid
from collections.abc import Callable

from django.test import SimpleTestCase

from ops.celery.beat_leader import BeatLease, EmbeddedBeat


class FakeRedis:
    def __init__(self) -> None:
        self.owner: str | None = None
        self.mutex = threading.Lock()


class FakeLock:
    """Token-checked lock with the subset of the redis lock API Beat uses."""

    def __init__(self, redis: FakeRedis) -> None:
        self.redis = redis
        self.id = uuid.uuid4().hex

    def acquire(self, blocking: bool = True) -> bool:
        with self.redis.mutex:
            if self.redis.owner is None:
                self.redis.owner = self.id
                return True
            return False

    def get_owner_id(self) -> str | None:
        return self.redis.owner

    def extend(self, expire: int) -> None:
        with self.redis.mutex:
            if self.redis.owner != self.id:
                raise RuntimeError('lock not owned')

    def release(self) -> None:
        with self.redis.mutex:
            if self.redis.owner != self.id:
                raise RuntimeError('lock not owned')
            self.redis.owner = None


class FakeService:
    def __init__(self, lease: BeatLease) -> None:
        self.lease = lease
        self.stopped = threading.Event()

    def start(self) -> None:
        # Like the scheduler: check the lease on every tick.
        while not self.stopped.wait(0.01):
            self.lease.check()

    def stop(self) -> None:
        self.stopped.set()


def wait_until(condition: Callable[[], bool], timeout: float = 3) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class EmbeddedBeatTests(SimpleTestCase):
    def make_beat(self, redis: FakeRedis) -> EmbeddedBeat:
        beat = EmbeddedBeat(
            app=None, lock_factory=lambda: FakeLock(redis), service_factory=FakeService,
            retry_interval=0.02, renew_interval=0.05,
        )
        self.addCleanup(beat.stop, 2)
        return beat

    def test_single_leader_and_failover_on_stop(self) -> None:
        redis = FakeRedis()
        first, second = self.make_beat(redis), self.make_beat(redis)
        first.start()
        self.assertTrue(wait_until(first.is_leader.is_set))
        second.start()
        time.sleep(0.2)
        self.assertFalse(second.is_leader.is_set())

        first.stop(timeout=2)
        self.assertFalse(first.thread.is_alive())
        self.assertTrue(wait_until(second.is_leader.is_set))
        second.stop(timeout=2)
        self.assertIsNone(redis.owner)

    def test_lost_lease_stops_only_beat_and_rejoins(self) -> None:
        redis = FakeRedis()
        beat = self.make_beat(redis)
        beat.start()
        self.assertTrue(wait_until(beat.is_leader.is_set))

        # Another node took the lock after this node's lease expired.
        redis.owner = 'other-node'
        self.assertTrue(wait_until(lambda: not beat.is_leader.is_set()))
        self.assertTrue(beat.thread.is_alive())

        redis.owner = None
        self.assertTrue(wait_until(beat.is_leader.is_set))

    def test_stop_while_standing_by(self) -> None:
        redis = FakeRedis()
        redis.owner = 'other-node'
        beat = self.make_beat(redis)
        beat.start()
        time.sleep(0.1)
        beat.stop(timeout=2)
        self.assertFalse(beat.thread.is_alive())
        self.assertEqual(redis.owner, 'other-node')

    def test_scheduler_error_releases_lease_and_retries(self) -> None:
        redis = FakeRedis()
        attempts = []

        def failing_service(lease: BeatLease) -> FakeService:
            attempts.append(lease)
            if len(attempts) == 1:
                raise RuntimeError('boom')
            return FakeService(lease)

        beat = EmbeddedBeat(
            app=None, lock_factory=lambda: FakeLock(redis), service_factory=failing_service,
            retry_interval=0.02, renew_interval=0.05, error_backoff=0.3,
        )
        self.addCleanup(beat.stop, 2)
        with self.assertLogs('ops.celery.beat_leader', 'ERROR'):
            beat.start()
            self.assertTrue(wait_until(lambda: len(attempts) == 1))
        # The lease is released before the back-off, so other nodes can take over meanwhile.
        self.assertTrue(wait_until(lambda: redis.owner is None, timeout=0.25))
        self.assertTrue(wait_until(lambda: len(attempts) == 2 and beat.is_leader.is_set()))
