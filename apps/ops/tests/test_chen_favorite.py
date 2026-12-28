from django.test import TestCase

from ops.const import Scope
from ops.models import ChenFavorite


class ChenFavoriteSqlNameTests(TestCase):
    def test_save_materializes_sql_name_and_allows_mongodb_duplicates(self):
        self.assertEqual(ChenFavorite._meta.get_field('sql_name').null, False)
        first = ChenFavorite.objects.create(
            creator=None,
            org_id=None,
            module=ChenFavorite.Module.mongodb_filter,
            name='same',
            content='{}',
            scope=Scope.private,
        )
        second = ChenFavorite.objects.create(
            creator=None,
            org_id=None,
            module=ChenFavorite.Module.mongodb_filter,
            name='same',
            content='{}',
            scope=Scope.private,
        )
        sql = ChenFavorite.objects.create(
            creator=None,
            org_id=None,
            module=ChenFavorite.Module.mysql,
            name='same',
            content='select 1',
            scope=Scope.private,
        )
        self.assertEqual(first.sql_name, str(first.pk))
        self.assertEqual(second.sql_name, str(second.pk))
        self.assertEqual(sql.sql_name, 'same')

    def test_save_refreshes_sql_name_when_module_or_name_changes(self):
        favorite = ChenFavorite.objects.create(
            module=ChenFavorite.Module.mysql,
            name='before',
            content='select 1',
            scope=Scope.private,
        )
        favorite.name = 'after'
        favorite.save(update_fields=['name', 'sql_name'])
        favorite.refresh_from_db()
        self.assertEqual(favorite.sql_name, 'after')
        favorite.module = ChenFavorite.Module.mongodb_filter
        favorite.save(update_fields=['module', 'sql_name'])
        favorite.refresh_from_db()
        self.assertEqual(favorite.sql_name, str(favorite.pk))
