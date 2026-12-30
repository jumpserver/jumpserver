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
        self.assertEqual(filtered.count(), 1)
        self.assertEqual(filtered.order_by('-total')[:1].count(), 1)
        self.assertEqual(filtered.order_by('pk')[1:2].count(), 0)
        self.assertEqual([(r.pk, vars(r)['total'], vars(r)['latest']) for r in filtered], [(1, 2, 11)])
        single = Base.objects.distinct().annotate(total=models.Count('items')).order_by('pk')
        self.assertEqual(single.count(), 2)
        self.assertEqual(single[1:2].count(), 1)
        self.assertEqual([(r.pk, vars(r)['total']) for r in single], [(1, 2), (2, 0)])
        self.assertEqual([r.pk for r in summaries.filter(recent__gt=0)], [1])
        self.assertEqual([r.pk for r in summaries.filter(total=0)], [2])
        joined = Item.objects.select_related('base').annotate(n=models.Count('base__items', distinct=True))
        self.assertEqual([(r.base.pk, vars(r)['n']) for r in joined], [(1, 2), (1, 2)])
        for key in ('base__id', '-base__note'):
            ordered = joined.order_by(key, '-pk')
            self.assertEqual([(r.pk, vars(r)['n']) for r in ordered], [(11, 2), (10, 2)])
        with transaction.atomic():
            item = Item.objects.select_for_update().select_related('base').filter(pk=10).first()
            self.assertEqual(item.base.pk if item else None, 1)
        grouped = Item.objects.values('base_id').annotate(total=models.Count('pk'))
        self.assertEqual(list(grouped), [{'base_id': 1, 'total': 2}])


@skipUnless(os.environ.get('JMS_DM8_WRITE_TEST') == '1', 'Requires disposable DM8 write fixtures')
class DamengWriteTests(TestCase):
    """Run in a fresh process with DB_CONSTRAINT=0 and jumpserver.rewriting.db loaded.

    Requires empty PRPOLICY(id INT PK), PRACCOUNT(id INT PK, name VARCHAR(20)),
    PRBIND(id INT PK, policy_id INT, account_id INT), PRWRITE(id INT PK, amount INT).
    Use a disposable schema: the conflict test commits its rows.
    """
    @isolate_apps('jumpserver.tests')
    def test_conflicts_commit_even_without_default_savepoints(self):
        from jumpserver.rewriting import db
        self.assertEqual(os.environ.get('DB_CONSTRAINT'), '0')
        self.assertIs(transaction.atomic, db.atomic)
        self.assertTrue(connection.get_autocommit())

        class Write(models.Model):
            id = models.IntegerField(primary_key=True)
            amount = models.IntegerField()

            class Meta:
                app_label = 'tests'
                db_table = 'PRWRITE'
                managed = False

        for start, size in ((1, 2), (3, 1)):
            Write.objects.create(pk=start, amount=1)
            rows = [Write(pk=start + 1, amount=2), Write(pk=start, amount=3)]
            Write.objects.bulk_create(rows, batch_size=size, ignore_conflicts=True)
            values = Write.objects.filter(pk__in=[start, start + 1]).order_by('pk').values_list('amount', flat=True)
            connection.close()
            self.assertEqual(list(values), [1, 2])
            Write.objects.bulk_create([Write(pk=start, amount=4), Write(pk=start + 10, amount=5)],
                                      batch_size=size, update_conflicts=True, unique_fields=['id'],
                                      update_fields=['amount'])
            connection.close()
            self.assertEqual(list(values.all()), [4, 2])
            self.assertEqual(Write.objects.get(pk=start + 10).amount, 5)

    @isolate_apps('jumpserver.tests')
    def test_sliced_m2m_preview_per_policy(self):
        class Account(models.Model):
            id = models.IntegerField(primary_key=True)
            name = models.CharField(max_length=20)

            class Meta:
                app_label = 'tests'
                db_table = 'PRACCOUNT'
                managed = False

        class Policy(models.Model):
            id = models.IntegerField(primary_key=True)
            accounts = models.ManyToManyField(Account, through='Binding')

            class Meta:
                app_label = 'tests'
                db_table = 'PRPOLICY'
                managed = False

        class Binding(models.Model):
            id = models.IntegerField(primary_key=True)
            policy = models.ForeignKey(Policy, on_delete=models.CASCADE)
            account = models.ForeignKey(Account, on_delete=models.CASCADE)

            class Meta:
                app_label = 'tests'
                db_table = 'PRBIND'
                managed = False

        with transaction.atomic():
            for pk in (1, 2):
                Policy.objects.create(pk=pk)
                for n, name in enumerate(('z', 'b', 'a', 'b', 'c'), 1):
                    key = pk * 10 + n
                    Account.objects.create(pk=key, name=name)
                    Binding.objects.create(pk=key, policy_id=pk, account_id=key)
            preview = models.Prefetch('accounts', queryset=Account.objects.order_by('name', 'id')[:3],
                                      to_attr='preview')
            rows = Policy.objects.order_by('pk').annotate(
                total=models.Count('accounts', distinct=True),
            ).prefetch_related(preview)
            expected = [(1, 5, [13, 12, 14]), (2, 5, [23, 22, 24])]
            for page, want in ((rows[:1], expected[:1]), (rows[1:2], expected[1:]), (rows, expected)):
                self.assertEqual([(r.pk, vars(r)['total'], [a.pk for a in vars(r)['preview']]) for r in page], want)
            transaction.set_rollback(True)


@skipUnless(os.environ.get('JMS_DM8_SCHEMA_TEST') == '1', 'Requires disposable DM8 schema')
class DamengSchemaRenameTests(TestCase):
    """Uses disposable tables in the configured schema; do not run on shared data."""

    def _drop(self, *tables):
        with connection.cursor() as cursor:
            for table in tables:
                try:
                    cursor.execute(f'DROP TABLE "{table}"')
                except Exception:
                    connection.rollback()

    def _function_indexes(self, table):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT INDEX_NAME FROM USER_INDEXES WHERE TABLE_NAME = %s "
                "AND INDEX_TYPE = 'FUNCTION-BASED NORMAL' AND UNIQUENESS = 'UNIQUE'",
                [table],
            )
            return [row[0] for row in cursor.fetchall()]

    @isolate_apps('jumpserver.tests')
    def test_rename_then_drop_and_alter_nullable_unique(self):
        class Old(models.Model):
            id = models.IntegerField(primary_key=True)
            name = models.CharField(max_length=32)
            owner = models.IntegerField(null=True)

            class Meta:
                app_label = 'tests'
                db_table = 'PRRENAME_OLD'
                unique_together = {('name', 'owner')}

        class Renamed(models.Model):
            id = models.IntegerField(primary_key=True)
            name = models.CharField(max_length=32)
            owner = models.IntegerField(null=True)

            class Meta:
                app_label = 'tests'
                db_table = 'PRRENAME_NEW'
                unique_together = {('name', 'owner')}

        self._drop('PRRENAME_NEW', 'PRRENAME_OLD')

        def create_and_rename():
            with connection.schema_editor() as editor:
                editor.create_model(Old)
            old_names = self._function_indexes('PRRENAME_OLD')
            self.assertEqual(len(old_names), 1)
            with connection.schema_editor() as editor:
                editor.alter_db_table(Old, 'PRRENAME_OLD', 'PRRENAME_NEW')
            self.assertEqual(self._function_indexes('PRRENAME_NEW'), old_names)
            return old_names[0]

        old_name = create_and_rename()
        with connection.schema_editor() as editor:
            editor.alter_unique_together(Renamed, Renamed._meta.unique_together, ())
        self.assertEqual(self._function_indexes('PRRENAME_NEW'), [])
        self.assertNotIn(old_name, self._function_indexes('PRRENAME_NEW'))

        self._drop('PRRENAME_NEW')
        create_and_rename()
        old_field = Renamed._meta.get_field('name')
        assert isinstance(old_field, models.Field)
        new_field = models.CharField(max_length=64)
        new_field.set_attributes_from_name('name')
        new_field.model = Renamed
        with connection.schema_editor() as editor:
            editor.alter_field(Renamed, old_field, new_field)
        self.assertEqual(len(self._function_indexes('PRRENAME_NEW')), 1)

        self._drop('PRRENAME_NEW')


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
                    rows = Probe.objects.order_by('pk').select_for_update(skip_locked=skip)
                    ids = None
                    if skip:
                        from django.db import NotSupportedError
                        with self.assertRaisesRegex(NotSupportedError, 'SKIP LOCKED'):
                            list(rows[:2])
                        with self.assertRaisesRegex(NotSupportedError, 'SKIP LOCKED'):
                            list(rows[1:2])
                        available = rows.exists()
                        ids = list(rows.values_list('pk', flat=True)[:1])
                        self.assertEqual(available, bool(ids))
                        self.assertIn(ids, ([], [2]))
                    row = rows.first()
                    if skip:
                        self.assertEqual(ids, [row.pk] if row else [])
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
