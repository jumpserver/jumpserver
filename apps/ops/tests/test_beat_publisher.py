import socket
from datetime import datetime, timezone
from threading import Thread
from unittest.mock import Mock, patch
from uuid import uuid4

from celery import Celery
from django.conf import settings
from django.test import TestCase
from django.utils.translation import get_language, override
from kombu.utils.json import dumps

from ops.celery.beat_publisher import publish, serve
from ops.models import CeleryTaskExecution
from orgs.models import Organization
from orgs.utils import get_current_org_id, tmp_to_org


class BeatPublisherTests(TestCase):
    def setUp(self) -> None:
        cache = self.enterContext(patch('common.beat.cache'))
        cache.lock.return_value.get_owner_id.return_value = 'leader'

    def test_scheduled_job_keeps_routing_context_and_execution_audit(self) -> None:
        app = Celery('test-beat', broker='memory://', backend='cache+memory://', set_as_current=False)
        self.addCleanup(app.close)
        name = 'ops.tasks.run_ops_job'
        job_id = str(uuid4())
        with app.connection_for_read() as connection, connection.SimpleQueue('ansible') as queue:
            with override('fr'), tmp_to_org(Organization.default()):
                previous = get_current_org_id()
                self.assertEqual(str(previous), str(Organization.DEFAULT_ID))
                publish(app, 'leader', name, [job_id], {}, {'headers': {'periodic_task_name': 'test-job'}})
                # A newly created built-in org has a string ID until reloaded as a UUID.
                self.assertEqual(str(get_current_org_id()), str(previous))
                self.assertEqual(get_language(), 'fr')
            message = queue.get(block=False)
            message.ack()
            self.assertEqual(message.headers['periodic_task_name'], 'test-job')
            self.assertEqual(message.headers['timelimit'][1], 60)
            args, kwargs, _ = message.payload
            self.assertEqual(args, [job_id])
            self.assertEqual(str(kwargs['__current_org_id']), str(Organization.ROOT_ID))
            self.assertEqual(kwargs['__current_lang'], settings.LANGUAGE_CODE)
            record = CeleryTaskExecution.objects.get(pk=message.headers['id'])
            self.assertEqual((record.name, record.state, record.kwargs), (name, 'PENDING', {}))

    def test_stale_leader_cannot_publish_even_an_unregistered_task(self) -> None:
        app = Mock()
        app.tasks = {}
        with self.assertRaisesRegex(RuntimeError, 'former Beat leader'):
            publish(app, 'expired', 'external.cleanup', [], {}, {})
        app.send_task.assert_not_called()
        publish(app, 'leader', 'external.cleanup', [], {}, {'queue': 'custom'})
        app.send_task.assert_called_once_with('external.cleanup', [], {}, queue='custom')

    def test_socket_preserves_expiry_and_acknowledges_each_request_once(self) -> None:
        app = Mock()
        expires = datetime(2030, 1, 2, tzinfo=timezone.utc)
        request = ['leader', 'test.job', ['a\nb'], {}, {'expires': expires}]
        client, server = socket.socketpair()
        client.settimeout(5)
        with (
            patch('ops.celery.beat_publisher.publish', side_effect=[RuntimeError, None]) as send,
            self.assertLogs('ops.celery.beat_publisher', level='ERROR'),
        ):
            thread = Thread(target=serve, args=(server, app), daemon=True)
            thread.start()
            with client:
                self.assertEqual(client.recv(1), b'R')
                for expected in (b'0', b'1'):
                    client.sendall(dumps(request).encode() + b'\n')
                    self.assertEqual(client.recv(1), expected)
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(send.call_count, 2)
            send.assert_called_with(app, *request)
