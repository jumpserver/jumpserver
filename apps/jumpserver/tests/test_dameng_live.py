"""Opt-in smoke test for a disposable DM8 database, run with unittest after django.setup().

Set JMS_DM8_LOCK_TEST=1 only on a dedicated test database. Pre-create
PRLOCK (ID INT PRIMARY KEY) with IDs 1 and 2 in the configured schema.
Grant the login SELECT and UPDATE on this fixture and configure a finite
server lock timeout. No fixture DDL or DML is issued by this test.
"""
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest import TestCase, skipUnless

from django.db import connection, models, transaction


@skipUnless(os.environ.get('JMS_DM8_LOCK_TEST') == '1', 'Requires isolated DM8 fixture')
class DamengLockTests(TestCase):
    def test_ordered_first_under_contention(self):
        self.assertEqual(connection.settings_dict['ENGINE'], 'jumpserver.db.backends.dameng')

        class Probe(models.Model):
            id = models.IntegerField(primary_key=True)

            class Meta:
                app_label = 'dameng_probe'
                db_table = 'PRLOCK'
                managed = False

        def session_id():
            with connection.cursor() as cursor:
                cursor.execute('SELECT SESSID()')
                return cursor.fetchone()[0]

        holder = session_id()
        locking = Event()

        def observe(execute, sql, params, many, context):
            if 'FOR UPDATE' in sql.upper():
                locking.set()
            return execute(sql, params, many, context)

        def first(skip):
            try:
                with transaction.atomic(), connection.execute_wrapper(observe):
                    self.assertNotEqual(session_id(), holder)
                    row = Probe.objects.order_by('pk').select_for_update(skip_locked=skip).first()
                    return row.pk if row else None
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Probe.objects.select_for_update().get(pk=1)
                self.assertEqual(pool.submit(first, True).result(timeout=5), 2)
                Probe.objects.select_for_update().get(pk=2)
                self.assertIsNone(pool.submit(first, True).result(timeout=5))
                locking.clear()
                blocked = pool.submit(first, False)
                self.assertTrue(locking.wait(5))
                with self.assertRaises(TimeoutError):
                    blocked.result(timeout=0.5)
                self.assertFalse(blocked.done())
            self.assertEqual(blocked.result(timeout=5), 1)
