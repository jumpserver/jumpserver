from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError
from django.test import TestCase

from assets.models import Asset, AssetQuerySet, Platform
from assets.signal_handlers import node_assets_amount
from orgs.models import Organization
from orgs.utils import get_current_org, tmp_to_org, tmp_to_root_org


class AssetSizeTests(TestCase):
    def test_probes_both_thresholds_across_orgs_in_one_query(self) -> None:
        org = Organization.default()
        with tmp_to_org(org), self.settings(ASSET_SIZE='small'):
            self.assertEqual(get_current_org(), org)
            with self.assertNumQueries(1) as queries:
                node_assets_amount.set_assets_size_to_setting(sender=None)
            self.assertEqual(get_current_org(), org)
        sql = queries[0]['sql'].upper()
        self.assertIn('EXISTS(', sql)
        self.assertIn('LIMIT 1 OFFSET 5000', sql)
        self.assertIn('LIMIT 1 OFFSET 20000', sql)
        self.assertNotIn('COUNT(', sql)
        self.assertNotIn('ORDER BY', sql)
        self.assertNotIn('WHERE', sql)

    def test_size_thresholds(self) -> None:
        org = Organization.default()
        platform = Platform.objects.create(name='Asset size test', category='host', type='linux')
        with tmp_to_root_org():
            initial = Asset.objects.count()
        # Exercise the real SQL on both sides of each boundary with four extra rows.
        with (
            tmp_to_org(org),
            patch.object(node_assets_amount, '_MEDIUM_ASSET_THRESHOLD', initial + 1),
            patch.object(node_assets_amount, '_LARGE_ASSET_THRESHOLD', initial + 3),
        ):
            for i, expected in enumerate(('small', 'medium', 'medium', 'large'), start=1):
                Asset.objects.bulk_create([
                    Asset(name=f'size-{i}', address=f'192.0.2.{i}', platform=platform, org_id=org.id),
                ])
                with self.subTest(added=i), self.settings(ASSET_SIZE='small'):
                    node_assets_amount.set_assets_size_to_setting(sender=None)
                    self.assertEqual(settings.ASSET_SIZE, expected)

    def test_small_count_or_unavailable_table_keeps_existing_setting(self) -> None:
        org = Organization.default()
        with tmp_to_org(org), self.settings(ASSET_SIZE='medium'):
            with patch.object(Asset, 'objects', Asset.objects.none()):
                node_assets_amount.set_assets_size_to_setting(sender=None)
            self.assertEqual(settings.ASSET_SIZE, 'medium')
            with patch.object(AssetQuerySet, 'values_list', side_effect=DatabaseError) as query:
                node_assets_amount.set_assets_size_to_setting(sender=None)
            query.assert_called_once()
            self.assertEqual(settings.ASSET_SIZE, 'medium')
            self.assertEqual(get_current_org(), org)
