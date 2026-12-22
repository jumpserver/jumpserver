from django.db.models import QuerySet
from django.test import SimpleTestCase

from assets.models import Asset
from common.db.fields import RelatedManager


class RelatedManagerIpInTests(SimpleTestCase):
    def _filter_by_address(self, value: str | list[str]) -> QuerySet[Asset]:
        rules = {
            'type': 'attrs',
            'attrs': [{'name': 'address', 'match': 'ip_in', 'value': value}],
        }
        return RelatedManager.filter_queryset(rules, Asset._base_manager.all())

    def test_ip_in_wildcard_matches_all_addresses(self) -> None:
        base_sql = str(Asset._base_manager.all().distinct().query)
        for value in (['*'], '*', ['192.168.0.0/24', '*']):
            with self.subTest(value=value):
                self.assertEqual(str(self._filter_by_address(value).query), base_sql)

    def test_ip_in_cidr_still_filters_addresses(self) -> None:
        base_sql = str(Asset._base_manager.all().distinct().query)
        self.assertNotEqual(str(self._filter_by_address(['192.168.0.0/24']).query), base_sql)
