import os
import runpy
import signal
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, call, patch

from django.core.management.base import SystemCheckError
from django.db.utils import OperationalError


class StartupCheckTests(TestCase):
    def setUp(self) -> None:
        # Load the command without touching the real project settings or filesystem.
        const = SimpleNamespace(VERSION='test', CONFIG=None)
        with (
            patch.dict(sys.modules, {
                'jumpserver': SimpleNamespace(const=const), 'jumpserver.const': const,
                'common.utils': SimpleNamespace(make_dirs=Mock()),
            }),
            patch.dict(os.environ), patch.object(sys, 'path', sys.path.copy()),
            patch('os.chdir'), patch('django.setup'), patch('logging.basicConfig'),
            patch('django.conf.settings', SimpleNamespace(DEBUG_DEV=False)),
        ):
            script = Path(__file__).resolve().parents[1] / 'jms'
            self.check = runpy.run_path(str(script))['check_database_connection']

    def test_system_check_error_is_reported_immediately(self) -> None:
        with (
            patch('django.core.management.call_command', side_effect=SystemCheckError('bad settings')) as check,
            patch('time.sleep') as sleep,
            self.assertRaisesRegex(SystemCheckError, 'bad settings'),
        ):
            self.check()
        check.assert_called_once_with('check', '--database', 'default')
        sleep.assert_not_called()

    def test_database_unavailable_is_retried(self) -> None:
        with (
            patch('django.core.management.call_command', side_effect=[OperationalError(), None]) as check,
            patch('time.sleep') as sleep,
        ):
            self.check()
        self.assertEqual(check.call_args_list, [call('check', '--database', 'default')] * 2)
        sleep.assert_called_once_with(1)


class StandaloneBeatTests(TestCase):
    def setUp(self) -> None:
        with patch.dict(os.environ), patch.object(sys, 'path', sys.path.copy()):
            from utils import start_celery_beat
        self.beat = start_celery_beat
        self.enterContext(patch.object(self.beat, 'print', create=True))

    def test_standby_waits_for_lease_before_scheduling_then_releases_it(self) -> None:
        events = Mock()
        events.acquire.side_effect = [False, True]

        class Beat:
            def __init__(self, **kwargs: object) -> None:
                pass

            run = events.run

        publisher = Mock()
        publisher.recv.return_value = b'R'
        app = Mock(Beat=Beat)
        with (
            patch.object(self.beat, 'new_beat_lock', return_value=events),
            patch.dict(sys.modules, {'celery': SimpleNamespace(Celery=Mock(return_value=app))}),
            patch('os.chdir'), patch('signal.signal'), patch('time.sleep', events.sleep),
        ):
            self.beat.run_beat_in_process(publisher)
        self.assertEqual(events.mock_calls, [
            call.acquire(blocking=False), call.sleep(1), call.acquire(blocking=False),
            call.run(), call.release(),
        ])

    def test_former_leader_cannot_reserve_publish_or_sync(self) -> None:
        lock = Mock(id='former')
        lock.get_owner_id.return_value = 'successor'
        lease = self.beat.BeatLease(lock, on_lost=self.beat.stop_on_lease_loss)
        publisher = Mock()
        base = type('Scheduler', (), {'sync': Mock()})
        with patch.dict(sys.modules, {
            'django_celery_beat.schedulers': SimpleNamespace(DatabaseScheduler=base, ModelEntry=object),
            'django_celery_beat.models': SimpleNamespace(PeriodicTask=object),
        }):
            scheduler = self.beat.publishing_scheduler(lease, publisher)()
        with patch.object(self.beat.select, "select", return_value=([], [], [])), self.assertRaises(self.beat.BeatLeaseLost):
            scheduler.reserve(Mock())
        with self.assertRaises(self.beat.BeatLeaseLost):
            scheduler.apply_async(Mock(), advance=False)
        scheduler.sync()
        publisher.sendall.assert_not_called()
        base.sync.assert_not_called()

    def test_renewal_failure_stops_the_standalone_scheduler(self) -> None:
        lock = Mock()
        lock.extend.side_effect = ConnectionError()
        lease = self.beat.BeatLease(lock, on_lost=self.beat.stop_on_lease_loss)
        with patch.object(lease.stopping, 'wait', side_effect=[False, True]), patch('os.kill') as kill:
            lease._renew()
        self.assertTrue(lease.lost.is_set())
        kill.assert_called_once_with(os.getpid(), signal.SIGTERM)
