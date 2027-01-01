from unittest.mock import Mock

from django.db.models import QuerySet
from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from users.filters import UserFilter
from users.models import User


class LongTimeNoLoginFilterTests(SimpleTestCase):
    def filtered(self, days: str) -> QuerySet[User]:
        request = Mock(GET={'no_login_days': days})
        data = {'is_long_time_no_login': 'true'}
        return UserFilter(data=data, queryset=User.objects.none(), request=request).qs

    def test_invalid_days_are_a_validation_error(self) -> None:
        for days in ('abc', '', '1.5', '9' * 12):
            with self.subTest(days=days), self.assertRaises(ValidationError) as context:
                self.filtered(days)
            self.assertIn('no_login_days', context.exception.detail)

    def test_valid_and_negative_days_filter_normally(self) -> None:
        for days in ('30', '0', '-3'):
            with self.subTest(days=days):
                self.assertIsInstance(self.filtered(days), QuerySet)
