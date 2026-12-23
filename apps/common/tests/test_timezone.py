from datetime import datetime

from django.test import SimpleTestCase

from common.utils.timezone import contains_time_period

MONDAY_TEN = datetime(2026, 12, 21, 10, 0)


def week(**days: str) -> list[dict]:
    """Seven weekday entries as the ACL form sends them; keys are %w numbers prefixed with d."""
    return [{'id': day, 'value': days.get(f'd{day}', '')} for day in range(7)]


class ContainsTimePeriodTest(SimpleTestCase):
    def test_uses_the_period_of_the_given_day(self):
        periods = week(d1='09:00~12:00')
        self.assertTrue(contains_time_period(periods, MONDAY_TEN))
        self.assertFalse(contains_time_period(periods, datetime(2026, 12, 22, 10, 0)))
        self.assertFalse(contains_time_period(periods, datetime(2026, 12, 21, 13, 0)))

    def test_midnight_end_covers_the_rest_of_the_day(self):
        self.assertTrue(contains_time_period(week(d1='22:00~00:00'), datetime(2026, 12, 21, 23, 30)))
        self.assertTrue(contains_time_period(week(d1='00:00~00:00'), MONDAY_TEN))

    def test_rules_without_values_allow_any_time(self):
        self.assertTrue(contains_time_period([], MONDAY_TEN))
        self.assertTrue(contains_time_period(week(), MONDAY_TEN))

    def test_missing_weekday_has_no_allowed_period(self):
        self.assertFalse(contains_time_period([{'id': 2, 'value': '00:00~00:00'}], MONDAY_TEN))

    def test_malformed_ranges_are_skipped(self):
        self.assertTrue(contains_time_period(week(d1='09:00、10:00~11:00'), MONDAY_TEN))
        self.assertFalse(contains_time_period(week(d1='always'), MONDAY_TEN))

    def test_ranges_need_one_separator_and_two_valid_times(self):
        for value in ('~12:00', '09:00~', '~', '09:00~12:00~13:00', '00:00~99:99', '09:00~1200', '9:00~12:00'):
            with self.subTest(value=value):
                self.assertFalse(contains_time_period(week(d1=value), MONDAY_TEN))

    def test_valid_ranges_still_match_next_to_malformed_ones(self):
        self.assertTrue(contains_time_period(week(d1='~12:00、09:00~12:00~13:00、09:30~10:30'), MONDAY_TEN))
        self.assertFalse(contains_time_period(week(d1='~12:00、09:00~12:00~13:00、11:00~12:00'), MONDAY_TEN))
