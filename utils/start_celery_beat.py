#!/usr/bin/env python
#
import os
import select
import signal
import socket
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APPS_DIR = os.path.join(BASE_DIR, 'apps')

sys.path.insert(0, APPS_DIR)

publish_fd = os.environ.pop('JMS_BEAT_PUBLISH_FD', None)
if publish_fd is not None:
    os.environ['DJANGO_SETTINGS_MODULE'] = 'jumpserver.beat_settings'
else:
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'jumpserver.settings')
os.environ.setdefault('PYTHONOPTIMIZE', '1')
if os.getuid() == 0:
    os.environ.setdefault('C_FORCE_ROOT', '1')

from common.beat import BEAT_MAX_INTERVAL, BeatLease, BeatLeaseLost, leased_database_scheduler, new_beat_lock

scheduler = "django_celery_beat.schedulers:DatabaseScheduler"


def stop_on_lease_loss() -> None:
    print('Beat lease renewal failed; stopping scheduler', flush=True)
    os.kill(os.getpid(), signal.SIGTERM)


def publishing_scheduler(lease: BeatLease, publisher: socket.socket | None) -> type:
    scheduler_cls = leased_database_scheduler(lease)
    if publisher is None:
        return scheduler_cls

    class PublishingScheduler(scheduler_cls):
        # The sibling worker has the full task registry and publish hooks.
        producer = None

        def tick(self, *args, **kwargs):
            delay = super().tick(*args, **kwargs)
            # Celery swallows apply_entry exceptions. Never reuse a broken stream.
            if publisher.fileno() < 0:
                raise RuntimeError('Lost the Beat publisher connection')
            return delay

        def reserve(self, *args, **kwargs):
            if select.select([publisher], [], [], 0)[0]:
                # No request is outstanding. Readability means EOF or an unexpected reply.
                raise ConnectionError('Beat publisher is no longer ready')
            return super().reserve(*args, **kwargs)

        def apply_async(self, entry, producer=None, advance=True, **kwargs):
            lease.check()
            from kombu.utils.json import dumps

            if advance:
                entry = self.reserve(entry)
            # ModelEntry includes datetime expiry values and periodic headers.
            # Let the worker resolve the task's queue and execution options.
            try:
                request = (lease.lock.id, entry.task, entry.args, entry.kwargs, entry.options)
                publisher.sendall(dumps(request).encode() + b'\n')
                reply = publisher.recv(1)
                if reply == b'0':
                    raise RuntimeError(f'Worker could not publish {entry.task}')
                if reply != b'1':
                    raise ConnectionError('Beat publisher disconnected')
            except OSError:
                # Delivery may have succeeded. Do not send a second copy.
                publisher.close()
                raise
            finally:
                # Match Scheduler.apply_async's accounting for DatabaseScheduler.
                self._tasks_since_sync += 1
                if self.should_sync():
                    self._do_sync()

    return PublishingScheduler


def run_beat_in_process(publisher=None):
    def stop_during_startup(sig, frame):
        raise SystemExit(0)

    # Celery installs its own graceful sync handlers once the scheduler starts.
    # Until then, terminate lock acquisition / Django initialization cleanly.
    signal.signal(signal.SIGTERM, stop_during_startup)
    signal.signal(signal.SIGINT, stop_during_startup)
    os.chdir(APPS_DIR)
    if publisher is not None:
        # Wait before acquiring the leadership lease or reserving a due entry.
        publisher.settimeout(120)
        if publisher.recv(1) != b'R':
            raise ConnectionError('Worker stopped before the Beat publisher was ready')
    lock = new_beat_lock()
    # Redis socket timeouts can be shorter than the previous leader's TTL.
    # Poll atomically instead of blocking in BLPOP until that lease expires.
    while not lock.acquire(blocking=False):
        time.sleep(1)
    lease = BeatLease(lock, on_lost=stop_on_lease_loss)
    try:
        lease.start()
        if publisher is None:
            from ops.celery import app
        else:
            from celery import Celery

            app = Celery('jumpserver-beat')
            app.config_from_object('django.conf:settings', namespace='CELERY')

        class LeasedBeat(app.Beat):
            def init_loader(self):
                super().init_loader()
                self.scheduler_cls = publishing_scheduler(lease, publisher)
                lease.start_queue_depth_monitor()

        print('Get beat lock start to run it in process', flush=True)
        LeasedBeat(loglevel='INFO', scheduler=scheduler, max_interval=BEAT_MAX_INTERVAL).run()
        if lease.lost.is_set():
            raise BeatLeaseLost('Beat stopped after losing its leader lease')
    except SystemExit:
        if lease.lost.is_set():
            raise BeatLeaseLost('Beat stopped after losing its leader lease')
        raise
    finally:
        lease.stop()
        try:
            lock.release()
        except Exception:
            # Token-checked release never removes another leader's lock.
            print('Unable to release Beat lease; it will expire by TTL', flush=True)


def main():
    if publish_fd is None:
        return run_beat_in_process()
    with socket.socket(fileno=int(publish_fd)) as publisher:
        publisher.set_inheritable(False)
        return run_beat_in_process(publisher)


if __name__ == '__main__':
    main()
