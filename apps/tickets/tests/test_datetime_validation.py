from datetime import datetime, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase
from rest_framework import serializers

from tickets.serializers.ticket.common import AssetRequestValidationMixin


class _DummySerializer(AssetRequestValidationMixin, serializers.Serializer):
    apply_date_start = serializers.DateTimeField()
    apply_date_expired = serializers.DateTimeField()


class TicketDatetimeValidationTests(SimpleTestCase):
    def test_validate_compares_aware_datetimes_across_timezones(self):
        shanghai = ZoneInfo('Asia/Shanghai')
        # 2026-06-15 10:00+08:00 == 02:00Z; 2026-06-15 09:00Z == 17:00+08:00 (7 hours later).
        valid = _DummySerializer(data={
            'apply_date_start': datetime(2026, 6, 15, 10, 0, 0, tzinfo=shanghai).isoformat(),
            'apply_date_expired': datetime(2026, 6, 15, 9, 0, 0, tzinfo=dt_timezone.utc).isoformat(),
        })
        self.assertTrue(valid.is_valid(), valid.errors)

        # 2026-06-15 09:00Z == 17:00+08:00; 2026-06-15 10:00+08:00 == 02:00Z (7 hours earlier).
        invalid = _DummySerializer(data={
            'apply_date_start': datetime(2026, 6, 15, 9, 0, 0, tzinfo=dt_timezone.utc).isoformat(),
            'apply_date_expired': datetime(2026, 6, 15, 10, 0, 0, tzinfo=shanghai).isoformat(),
        })
        self.assertFalse(invalid.is_valid())
        self.assertIn('apply_date_expired', invalid.errors)
