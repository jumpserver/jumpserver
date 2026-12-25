from django.db.models import Count
from django.test import TestCase

from audits.const import LoginStatusChoices, LoginTypeChoices
from audits.models import UserLoginLog
from common.utils.timezone import local_now
from reports.mixins import aggregate_by_date


class AggregateByDateTimezoneTests(TestCase):
    def test_default_buckets_by_local_day(self):
        local_today = local_now().date()
        # Local 00:30 is still the previous UTC day in Asia/Shanghai.
        early_local = local_now().replace(hour=0, minute=30, second=0, microsecond=0)
        UserLoginLog.objects.create(
            username='tz-report-user',
            type=LoginTypeChoices.web,
            ip='127.0.0.1',
            datetime=early_local,
            status=LoginStatusChoices.success,
        )
        queryset = UserLoginLog.objects.filter(username='tz-report-user')
        data = aggregate_by_date(queryset, 'datetime', [local_today], total=Count('id'))
        self.assertEqual(data[local_today]['total'], 1)
