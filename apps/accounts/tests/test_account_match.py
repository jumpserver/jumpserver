from django.core.exceptions import ValidationError
from django.test import SimpleTestCase

from accounts.models.automations.account_match import AccountMatchMixin


class AccountMatchTests(SimpleTestCase):
    def test_literal_modes_accept_non_regex_usernames(self) -> None:
        for mode in ('exact', 'exclude'):
            self.assertIsNone(AccountMatchMixin.validate_account_rule(mode, ['[']))

    def test_regex_modes_compile_unique_patterns_and_reject_invalid_ones(self) -> None:
        for mode in ('regex', 'regex_exclude'):
            patterns = AccountMatchMixin.validate_account_rule(mode, ['^alice$', '^alice$'])
            self.assertIsNotNone(patterns)
            self.assertEqual(len(patterns or []), 1)
            self.assertTrue(patterns and patterns[0].isinstance_python('alice'))
            with self.assertRaises(ValidationError):
                AccountMatchMixin.validate_account_rule(mode, ['['])
