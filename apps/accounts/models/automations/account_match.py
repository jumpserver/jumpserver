from typing import TYPE_CHECKING

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

if TYPE_CHECKING:
    from pydantic_core import SchemaValidator


class AccountMatchMixin(models.Model):
    allow_all_accounts = False
    allow_asset_selections = False

    class Meta:
        abstract = True

    class MatchMode(models.TextChoices):
        EXACT = 'exact', _('Specified accounts')
        EXCLUDE = 'exclude', _('Exclude accounts')
        REGEX = 'regex', _('Match regex')
        REGEX_EXCLUDE = 'regex_exclude', _('Exclude regex matches')

    account_match_mode = models.CharField(
        max_length=16, choices=MatchMode.choices, default=MatchMode.EXACT,
        verbose_name=_('Account matching'),
    )

    @classmethod
    def validate_account_rule(cls, mode: str, usernames: object) -> 'list[SchemaValidator] | None':
        if mode == cls.MatchMode.EXACT and cls.allow_all_accounts and usernames == []:
            return
        # Older change-secret plans can contain asset-specific selections.
        if cls.allow_asset_selections and mode == cls.MatchMode.EXACT and isinstance(usernames, list) and usernames:
            if all(
                isinstance(item, dict) and set(item) in ({'asset', 'username'}, {'id', 'asset', 'username'})
                and all(isinstance(value, str) and value.strip() for value in item.values())
                for item in usernames
            ):
                return
        if (
            mode not in cls.MatchMode.values or not isinstance(usernames, list) or not usernames
            or any(not isinstance(name, str) or not name.strip() for name in usernames)
        ):
            raise ValidationError(_('Please enter your account username'))
        if mode in (cls.MatchMode.REGEX, cls.MatchMode.REGEX_EXCLUDE):
            from pydantic_core import SchemaError, SchemaValidator, core_schema

            if any(len(pattern) > 256 for pattern in usernames):
                raise ValidationError(_('Each regular expression must be at most 256 characters.'))
            if any(pattern.strip() == '*' for pattern in usernames):
                raise ValidationError(_('A standalone * is invalid. Use .* to match all usernames.'))
            try:
                # Compile each tag separately so flags and groups stay local to that rule.
                return [
                    SchemaValidator(core_schema.str_schema(pattern=pattern, regex_engine='rust-regex'))
                    for pattern in dict.fromkeys(usernames)
                ]
            except SchemaError as exc:
                raise ValidationError(_('Invalid or unsupported regular expression.')) from exc

    @staticmethod
    def eligible_accounts(accounts):
        return accounts

    def username_filter(self):
        return Q(username__in=self.accounts)

    def iter_matching_accounts(self, assets, *, preview=False, include_asset_name=False):
        mode = self.account_match_mode
        if not self.accounts and mode == self.MatchMode.EXACT and not self.allow_all_accounts:
            return
        patterns = self.validate_account_rule(mode, self.accounts)
        accounts = self.candidate_accounts(assets)
        selected = None
        if mode == self.MatchMode.EXACT and self.accounts and isinstance(self.accounts[0], dict):
            selected = {(item['asset'], item['username']): item.get('id') for item in self.accounts}
            accounts = accounts.filter(username__in={name for _, name in selected})
        elif mode == self.MatchMode.EXACT and self.accounts:
            accounts = accounts.filter(self.username_filter())
        elif mode == self.MatchMode.EXCLUDE:
            accounts = accounts.exclude(self.username_filter())

        fields = ['id', 'username']
        if preview:
            accounts = self.eligible_accounts(accounts).order_by('asset_id', 'username', 'id')
            fields.extend(['asset_id', 'asset__address'])
        if preview or selected is not None or include_asset_name:
            fields.append('asset__name')
        include = mode == self.MatchMode.REGEX
        for row in accounts.values(*fields).iterator(chunk_size=2000):
            if selected is not None:
                key = (row['asset__name'], row['username'])
                if key not in selected or selected[key] not in (None, str(row['id'])):
                    continue
            if not patterns or any(p.isinstance_python(row['username']) for p in patterns) == include:
                yield row

    def preview_accounts(self, asset_ids, offset, limit, search=''):
        search = search.casefold()
        results = []
        matched_assets = set()
        count = 0
        for row in self.iter_matching_accounts(asset_ids, preview=True):
            if search and not any(
                search in (row[key] or '').casefold()
                for key in ('username', 'asset__name', 'asset__address')
            ):
                continue
            if offset <= count < offset + limit:
                results.append({
                    'id': str(row['id']),
                    'username': row['username'],
                    'asset': row['asset__name'],
                    'address': row['asset__address'],
                })
            count += 1
            matched_assets.add(row['asset_id'])
        return {
            'assets': len(matched_assets), 'accounts': count,
            'offset': offset, 'results': results,
        }
