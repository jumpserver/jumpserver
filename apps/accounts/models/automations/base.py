from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from accounts.const import SSHKeyStrategy
from accounts.models import Account, SecretWithRandomMixin
from accounts.tasks import execute_account_automation_task
from assets.models.automations import (
    BaseAutomation as AssetBaseAutomation,
    AutomationExecution as AssetAutomationExecution
)
from .account_match import AccountMatchMixin

__all__ = ['AccountBaseAutomation', 'AutomationExecution', 'ChangeSecretMixin']


class AccountBaseAutomation(AssetBaseAutomation):
    def execute(self, trigger='manual'):
        from accounts.models import CredentialRotationRecord
        from accounts.credential_rotation.execution import execute
        rotation = CredentialRotationRecord.objects.filter(change_automation_id=self.id).first()
        if rotation:
            return execute(rotation.id)
        return super().execute(trigger)

    class Meta:
        proxy = True
        verbose_name = _("Account automation task")

    @property
    def execute_task(self):
        return execute_account_automation_task

    @property
    def execution_model(self):
        return AutomationExecution


class AutomationExecution(AssetAutomationExecution):
    class Meta:
        proxy = True
        verbose_name = _("Automation execution")
        verbose_name_plural = _("Automation executions")
        permissions = [
            ('view_changesecretexecution', _('Can view change secret execution')),
            ('add_changesecretexecution', _('Can add change secret execution')),

            ('view_gatheraccountsexecution', _('Can view gather accounts execution')),
            ('add_gatheraccountsexecution', _('Can add gather accounts execution')),

            ('view_pushaccountexecution', _('Can view push account execution')),
            ('add_pushaccountexecution', _('Can add push account execution')),

            ('view_backupaccountexecution', _('Can view backup account execution')),
            ('add_backupaccountexecution', _('Can add backup account execution')),

            ('view_verifyaccountexecution', _('Can view verify account execution')),
            ('add_verifyaccountexecution', _('Can add verify account execution')),
        ]

    def __str__(self) -> str:
        return '{}: {}'.format(self.snapshot.get('name', ''), self.id)

    @property
    def manager(self):
        from accounts.automations.endpoint import ExecutionManager
        manager = ExecutionManager(execution=self)
        return manager


class ChangeSecretMixin(AccountMatchMixin, SecretWithRandomMixin):
    ssh_key_change_strategy = models.CharField(
        choices=SSHKeyStrategy.choices,
        max_length=16,
        default=SSHKeyStrategy.set_jms,
        verbose_name=_('SSH key change strategy')
    )
    check_conn_after_change = models.BooleanField(
        default=True,
        verbose_name=_('Check connection after change')
    )
    get_all_assets: callable  # get all assets
    accounts: list  # account usernames

    class Meta:
        abstract = True

    @staticmethod
    def eligible_accounts(accounts):
        if settings.CHANGE_AUTH_PLAN_SECURE_MODE_ENABLED:
            accounts = accounts.filter(privileged=False).exclude(username__in=['root', 'administrator'])
        return accounts

    def candidate_accounts(self, assets):
        return Account.objects.filter(asset__in=assets, secret_type=self.secret_type)

    def get_account_ids(self):
        return [str(row['id']) for row in self.iter_matching_accounts(self.get_all_assets())]

    def to_attr_json(self):
        attr_json = super().to_attr_json()
        attr_json.update({
            'secret': self.secret,
            'secret_type': self.secret_type,
            'accounts': self.get_account_ids(),
            'password_rules': self.password_rules,
            'secret_strategy': self.secret_strategy,
            'ssh_key_change_strategy': self.ssh_key_change_strategy,
            'check_conn_after_change': self.check_conn_after_change,
        })
        return attr_json
