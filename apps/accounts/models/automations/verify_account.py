from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from accounts.const import AutomationTypes
from accounts.models.account import Account
from assets.const import Category
from .account_match import AccountMatchMixin
from .base import AccountBaseAutomation

__all__ = ['VerifyAccountAutomation']


def get_target_account_details(accounts):
    """Read only the display fields needed to identify an unavailable target."""
    return {
        str(account_id): {'asset_name': asset_name, 'username': username}
        for account_id, asset_name, username
        in accounts.values_list('id', 'asset__name', 'username')
    }


class VerifyAccountAutomation(AccountMatchMixin, AccountBaseAutomation):
    recipients = models.ManyToManyField(
        'users.User', verbose_name=_("Recipient"), blank=True
    )
    allow_all_accounts = True

    def candidate_accounts(self, assets):
        return Account.objects.filter(
            Q(asset__in=assets) | Q(asset__in=assets.values('directory_services')),
            is_active=True,
        )

    def username_filter(self):
        matches = Q(username__in=self.accounts)
        directory_matches = Q()
        for value in self.accounts:
            if '\\' in value:
                domain, _, username = value.partition('\\')
            else:
                username, _, domain = value.rpartition('@')
            if not username or not domain:
                continue

            directory_matches |= (
                Q(username__iexact=f'{username}@{domain}')
                | Q(username__iexact=f'{domain}\\{username}')
                | Q(username__iexact=username, asset__ds__domain_name__iexact=domain)
            )

        if directory_matches:
            matches |= Q(asset__platform__category=Category.DS, asset__ds__isnull=False) & directory_matches
        return matches

    def to_attr_json(self):
        snapshot = super().to_attr_json()
        details = {
            str(row['id']): {'asset_name': row['asset__name'], 'username': row['username']}
            for row in self.iter_matching_accounts(self.get_all_assets(), include_asset_name=True)
        }
        snapshot['accounts'] = list(details)
        snapshot['target_account_details'] = details
        snapshot['recipients'] = [
            str(user.id) for user in self.recipients.all()
        ]
        return snapshot

    def save(self, *args, **kwargs):
        self.type = AutomationTypes.verify_account
        super().save(*args, **kwargs)

    class Meta:
        verbose_name = _("Verify asset account")
