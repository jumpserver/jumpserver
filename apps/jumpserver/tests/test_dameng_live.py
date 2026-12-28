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
from django.test.utils import isolate_apps


@skipUnless(os.environ.get('JMS_DM8_COUNT_TEST') == '1', 'Requires isolated DM8 count fixture')
class DamengCountTests(TestCase):
    @isolate_apps('jumpserver.tests')
    def test_inherited_relation_count_with_json_and_text(self):
        """PRBASE(id, payload JSON, note TEXT) and PRCHILD(base_ptr_id): IDs 1, 2.
        PRITEM(id, base_id): two rows for 1 and none for 2.
        """
        class Base(models.Model):
            id = models.IntegerField(primary_key=True)
            payload = models.JSONField()
            note = models.TextField()

            class Meta:
                app_label = 'tests'
                db_table = 'PRBASE'
                managed = False

        class Child(Base):
            class Meta:
                app_label = 'tests'
                db_table = 'PRCHILD'
                managed = False

        class Item(models.Model):
            base = models.ForeignKey(Base, related_name='items', on_delete=models.CASCADE)

            class Meta:
                app_label = 'tests'
                db_table = 'PRITEM'
                managed = False

        for model in (Base, Child):
            rows = model.objects.filter(id__in=[1, 2]).annotate(total=models.Count('items'))
            self.assertEqual([(r.pk, vars(r)['total']) for r in rows.order_by('pk')], [(1, 2), (2, 0)])
            self.assertEqual(rows.order_by('-total')[0].pk, 1)
        summaries = Base.objects.filter(pk__in=[1, 2]).annotate(
            total=models.Count('items', distinct=True),
            recent=models.Count('items', filter=models.Q(items__id__gt=10), distinct=True),
            latest=models.Max('items__id', filter=models.Q(items__id__gt=10)),
        ).order_by('-total', 'pk')
        self.assertEqual([(r.pk, vars(r)['total'], vars(r)['recent'], vars(r)['latest'])
                          for r in summaries], [(1, 2, 1, 11), (2, 0, 0, None)])
        filtered = Base.objects.filter(items__id__in=[10, 11]).distinct().annotate(
            total=models.Count('items', distinct=True), latest=models.Max('items__id'),
        )
        self.assertEqual([(r.pk, vars(r)['total'], vars(r)['latest']) for r in filtered], [(1, 2, 11)])
        joined = Item.objects.select_related('base').annotate(n=models.Count('base__items', distinct=True))
        self.assertEqual([(r.base.pk, vars(r)['n']) for r in joined], [(1, 2), (1, 2)])
        with transaction.atomic():
            item = Item.objects.select_for_update().select_related('base').filter(pk=10).first()
            self.assertEqual(item.base.pk if item else None, 1)
        grouped = Item.objects.values('base_id').annotate(total=models.Count('pk'))
        self.assertEqual(list(grouped), [{'base_id': 1, 'total': 2}])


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
                self.assertTrue(Probe.objects.select_for_update().filter(pk=1).exists())
                self.assertEqual(pool.submit(first, True).result(timeout=5), 2)
            with transaction.atomic():
                page = Probe.objects.order_by('pk').select_for_update().values_list('pk', flat=True)
                self.assertEqual(list(page[:1]), [1])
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
