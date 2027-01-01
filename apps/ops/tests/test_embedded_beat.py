from datetime import UTC, datetime
from threading import Event
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from celery import Celery
from django.conf import settings
from django.test import SimpleTestCase
from django.utils.translation import get_language, override
from django_celery_beat.models import CrontabSchedule, PeriodicTask

from common.beat import BeatLease, BeatLeaseLost, leased_database_scheduler
from ops.celery.beat_leader import EmbeddedBeat, run_scheduler
from ops.celery.utils import get_beat_status
from orgs.models import Organization
from orgs.utils import get_current_org_id, tmp_to_org


class EmbeddedBeatTests(SimpleTestCase):
    def setUp(self) -> None:
        self.app = Mock(spec=Celery)
        self.lock = Mock(id='leader')
        self.lock.get_owner_id.return_value = 'leader'
        self.lease = BeatLease(self.lock, on_lost=Mock())

    def test_lease_loss_blocks_reservation_delivery_and_sync(self) -> None:
        with patch('django_celery_beat.schedulers.DatabaseScheduler.sync') as sync:
            scheduler = leased_database_scheduler(self.lease)(app=self.app, lazy=True)
            self.addCleanup(scheduler._finalize.cancel)
            self.lock.get_owner_id.return_value = 'new-leader'
            with self.assertRaises(BeatLeaseLost):
                scheduler.tick()
            with self.assertRaises(BeatLeaseLost):
                scheduler.reserve(Mock())
            with self.assertRaises(BeatLeaseLost):
                scheduler.apply_async(Mock(), advance=False)
            scheduler.sync()
            sync.assert_not_called()

    def test_job_cron_uses_plan_time_even_when_celery_uses_server_time(self) -> None:
        app = Celery('scheduled-job', set_as_current=False)
        self.addCleanup(app.close)
        app.conf.update(enable_utc=False, timezone='Asia/Shanghai')
        task = PeriodicTask(
            name='daily', task='ops.tasks.run_ops_job', last_run_at=datetime(2027, 1, 1, tzinfo=UTC),
            crontab=CrontabSchedule(id=1, minute='17', hour='3', timezone=ZoneInfo('UTC')),
        )
        entry = leased_database_scheduler(self.lease).Entry(task, app=app)
        with patch('celery.schedules.timezone.to_local_fallback', side_effect=AssertionError):
            for minute in (16, 17):
                now = datetime(2027, 1, 1, 3, minute, tzinfo=UTC)
                with patch.object(entry.schedule, 'now', return_value=now):
                    self.assertEqual(entry.is_due().is_due, minute == 17)

    def test_scheduler_publishes_as_root_and_closes_before_thread_reuse(self) -> None:
        wake = Event()
        org = Organization(id=Organization.DEFAULT_ID, name=Organization.DEFAULT_NAME)

        def tick() -> float:
            self.assertEqual(get_current_org_id(), Organization.ROOT_ID)
            self.assertEqual(get_language(), settings.LANGUAGE_CODE)
            wake.set()
            return 60

        with (
            patch('ops.celery.beat_leader.Service') as service,
            patch('ops.celery.beat_leader.signals.beat_init.send'),
            patch.object(self.lease, 'start_queue_depth_monitor') as start_monitor,
            patch.object(Organization, 'orgs_mapping', {org.id: org}),
            tmp_to_org(org), override('fr'),
        ):
            previous = get_current_org_id()
            scheduler = service.return_value.scheduler
            scheduler.tick.side_effect = tick
            run_scheduler(self.app, self.lease, wake)
            start_monitor.assert_called_once_with()
            scheduler.tick.assert_called_once()
            scheduler.close.assert_called_once()
            scheduler._finalize.cancel.assert_called_once()
            self.assertEqual(get_current_org_id(), previous)
            self.assertEqual(get_language(), 'fr')

    def test_standby_stops_without_releasing_another_workers_lease(self) -> None:
        polled = Event()

        def acquire(blocking: bool) -> bool:
            polled.set()
            return False

        self.lock.acquire.side_effect = acquire
        schedule = Mock()
        beat = EmbeddedBeat(self.app, lock_factory=lambda: self.lock, schedule=schedule)
        self.addCleanup(beat.stop, 2)
        beat.start()
        self.assertTrue(polled.wait(2))
        beat.stop(timeout=2)
        self.assertFalse(beat.thread.is_alive())
        self.lock.acquire.assert_called_once_with(blocking=False)
        self.lock.release.assert_not_called()
        schedule.assert_not_called()

    def test_lost_lease_stops_only_scheduling_and_can_be_reacquired(self) -> None:
        second = Mock(id='successor')
        second.get_owner_id.return_value = 'successor'
        self.lock.extend.side_effect = ConnectionError()
        active = Event()

        def schedule(app: Celery, lease: BeatLease, wake: Event) -> None:
            if lease.lock is second:
                active.set()
            wake.wait(5)

        beat = EmbeddedBeat(
            self.app, lock_factory=Mock(side_effect=[self.lock, second]),
            schedule=schedule, retry_interval=0.02, renew_interval=0.05,
        )
        self.addCleanup(beat.stop, 2)
        beat.start()
        beat.start()
        self.assertTrue(active.wait(3))
        self.assertTrue(beat.thread.is_alive())
        self.lock.release.assert_called_once()
        beat.stop(timeout=2)
        self.assertFalse(beat.thread.is_alive())
        second.release.assert_called_once()
        self.app.set_current.assert_called_once()

    def test_scheduling_error_releases_lease_before_retry(self) -> None:
        retried = Event()

        def schedule(app: Celery, lease: BeatLease, wake: Event) -> None:
            if not self.lock.release.called:
                raise RuntimeError('Database unavailable')
            retried.set()
            wake.wait(5)

        beat = EmbeddedBeat(self.app, lock_factory=lambda: self.lock, schedule=schedule, retry_interval=0.02)
        self.addCleanup(beat.stop, 2)
        with self.assertLogs('ops.celery.beat_leader', level='ERROR'):
            beat.start()
            self.assertTrue(retried.wait(3))
            beat.stop(timeout=2)
        self.assertEqual(self.lock.release.call_count, 2)

    def test_health_check_uses_the_scheduler_lease(self) -> None:
        with patch('common.beat.cache') as cache:
            cache.lock.return_value.get_owner_id.side_effect = [None, 'leader']
            self.assertFalse(get_beat_status())
            self.assertTrue(get_beat_status())
            cache.lock.assert_called_with('beat-distribute-start-lock', expire=60, auto_renewal=False)
