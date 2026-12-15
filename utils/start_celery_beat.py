#!/usr/bin/env python
#
import os
import signal
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APPS_DIR = os.path.join(BASE_DIR, 'apps')

sys.path.insert(0, APPS_DIR)

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'jumpserver.settings')
os.environ.setdefault('PYTHONOPTIMIZE', '1')
# `jms start task|all` already ran Django system checks; skipping them keeps URLconf/views out of Beat.
os.environ.setdefault('CELERY_SKIP_CHECKS', 'true')
if os.getuid() == 0:
    os.environ.setdefault('C_FORCE_ROOT', '1')


def run_beat_in_process():
    def stop_during_startup(sig, frame):
        raise SystemExit(0)

    # Celery installs its own graceful sync handlers once the scheduler starts.
    # Until then, terminate lock acquisition / Django initialization cleanly.
    signal.signal(signal.SIGTERM, stop_during_startup)
    signal.signal(signal.SIGINT, stop_during_startup)
    os.chdir(APPS_DIR)
    from ops.celery.beat_leader import (
        BEAT_MAX_INTERVAL, BEAT_SCHEDULER, BeatLease, BeatLeaseLost, leased_database_scheduler,
        new_beat_lock, wait_for_lock,
    )

    lock = new_beat_lock()
    wait_for_lock(lock)
    lease = BeatLease(lock)
    try:
        lease.start()
        from ops.celery import app

        class LeasedBeat(app.Beat):
            def init_loader(self):
                super().init_loader()
                self.scheduler_cls = leased_database_scheduler(lease)

        print('Get beat lock start to run it in process', flush=True)
        LeasedBeat(loglevel='INFO', scheduler=BEAT_SCHEDULER, max_interval=BEAT_MAX_INTERVAL).run()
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
    return run_beat_in_process()


if __name__ == '__main__':
    main()
