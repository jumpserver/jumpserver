from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings

from ops.notifications import ServerPerformanceCheckUtil, ServerPerformanceMessage
from terminal.const import TerminalType
from terminal.models import Status, Terminal
from users.models import User


@override_settings(
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
    XPACK_LICENSE_IS_VALID=False, TERMINAL_OFFLINE_NOTICE_INTERVAL_MINUTES=60,
)
class ServerPerformanceTests(TestCase):
    def setUp(self) -> None:
        Terminal.objects.update(is_deleted=True)
        self.checker = ServerPerformanceCheckUtil()

    def test_only_active_eligible_components_are_checked_in_one_batch(self) -> None:
        first, second, inactive, magnus = User.objects.bulk_create([
            User(username='first-node'), User(username='second-node'),
            User(username='inactive-node', is_active=False), User(username='magnus-node'),
        ])
        high, normal, *_ = Terminal.objects.bulk_create([
            Terminal(name='high', user=first), Terminal(name='normal', user=second),
            Terminal(name='inactive', user=inactive), Terminal(name='unbound'),
            Terminal(name='deleted', is_deleted=True), Terminal(name='core', type=TerminalType.core),
            Terminal(name='celery', type=TerminalType.celery), Terminal(name='kael', type=TerminalType.kael),
            Terminal(name='magnus', type=TerminalType.magnus, user=magnus),
        ])
        Status(terminal=high, cpu_load=4.99, memory_used=85, disk_used=80).save()
        Status(terminal=normal, cpu_load=4.9, memory_used=84.9, disk_used=79.9).save()
        with self.assertNumQueries(1) as queries, patch.object(cache, 'get_many', wraps=cache.get_many) as lookup:
            self.checker.check()
        self.assertNotIn('password', queries[0]['sql'].lower())
        lookup.assert_called_once()
        self.assertEqual(len(lookup.call_args.args[0]), 4)
        self.assertEqual(self.checker.inactive_count, 2)
        (term, errors), = self.checker.terms_with_errors
        self.assertEqual(term, high)
        self.assertEqual([values['value'] for _, values in errors], [80, 85, 5])
        with self.settings(XPACK_LICENSE_IS_VALID=True):
            self.checker.check()
        self.assertCountEqual([term.name for term, _ in self.checker.terms_with_errors], ['high', 'magnus'])

    def test_offline_throttling_lock_recovery_and_publish_failure(self) -> None:
        user = User.objects.create(username='offline-node')
        node = Terminal.objects.create(name='offline', user=user)
        key = node.OFFLINE_NOTICE_KEY.format(node.pk)
        lock = f'{key}:lock'
        cache.set(lock, True)
        self.checker.check()
        self.assertFalse(self.checker.terms_with_errors)
        cache.delete(lock)

        with (
            patch.object(ServerPerformanceMessage, 'publish_async', side_effect=RuntimeError('retry')),
            self.assertRaises(RuntimeError),
        ):
            self.checker.check_and_publish()
        self.assertIsNone(cache.get(key))
        self.checker.check()
        self.assertEqual(len(self.checker.terms_with_errors), 1)
        self.checker.check()
        self.assertFalse(self.checker.terms_with_errors)

        Status(terminal=node, memory_used=10).save()
        self.checker.check()
        self.assertFalse(self.checker.terms_with_errors)
        cache.delete(node.ALIVE_KEY.format(node.pk))
        self.checker.check()
        self.assertEqual(len(self.checker.terms_with_errors), 1)
