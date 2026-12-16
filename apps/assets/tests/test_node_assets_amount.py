from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError
from django.test import TestCase

from assets.models import AssetQuerySet
from assets.signal_handlers.node_assets_amount import set_assets_size_to_setting
from orgs.models import Organization
from orgs.utils import get_current_org, tmp_to_org


class AssetSizeTests(TestCase):
    def test_counts_across_orgs_with_one_bounded_query(self) -> None:
        org = Organization.default()
        with tmp_to_org(org), self.settings(ASSET_SIZE='small'):
            self.assertEqual(get_current_org(), org)
            with self.assertNumQueries(1) as queries:
                set_assets_size_to_setting(sender=None)
            self.assertEqual(get_current_org(), org)
        sql = queries[0]['sql'].upper()
        self.assertIn('COUNT(', sql)
        self.assertIn('LIMIT 20001', sql)
        self.assertNotIn('ORDER BY', sql)
        self.assertNotIn('WHERE', sql)

    def test_size_thresholds(self) -> None:
        for amount, expected in [
            (0, 'small'), (5000, 'small'), (5001, 'medium'), (20000, 'medium'), (20001, 'large'),
        ]:
            with (
                self.subTest(amount=amount), self.settings(ASSET_SIZE='small'),
                patch.object(AssetQuerySet, 'count', return_value=amount),
            ):
                set_assets_size_to_setting(sender=None)
                self.assertEqual(settings.ASSET_SIZE, expected)

    def test_small_count_or_unavailable_table_keeps_existing_setting(self) -> None:
        with (
            self.settings(ASSET_SIZE='medium'),
            patch.object(AssetQuerySet, 'count', side_effect=[5000, DatabaseError()]) as count,
        ):
            set_assets_size_to_setting(sender=None)
            self.assertEqual(settings.ASSET_SIZE, 'medium')
            set_assets_size_to_setting(sender=None)
            self.assertEqual(settings.ASSET_SIZE, 'medium')
            self.assertEqual(count.call_count, 2)
