from datetime import timezone as dt_timezone
from types import SimpleNamespace

from django.test import SimpleTestCase

from jumpserver.api.dashboard import IndexApi
from common.utils.timezone import local_now


class _FakeQuerySet:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, **kwargs):
        return self

    def values_list(self, *fields):
        return self.rows


class DashboardDateMetricsTimezoneTests(SimpleTestCase):
    def test_early_morning_local_record_is_counted_on_local_day(self):
        early_local = local_now().replace(hour=0, minute=30, second=0, microsecond=0)
        early_utc = early_local.astimezone(dt_timezone.utc)
        api = IndexApi()
        api.request = SimpleNamespace(query_params={'days': '1'})
        queryset = _FakeQuerySet([(early_utc, 'session-id')])

        counts = api.get_date_metrics(queryset, 'date_start', 'id').get('id', [])

        self.assertEqual(counts, [1])
