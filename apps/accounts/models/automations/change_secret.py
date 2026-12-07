from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from accounts.const import (
    AutomationTypes, ChangeSecretRecordStatusChoice
)
from common.db import fields
from common.db.models import JMSBaseModel
from orgs.utils import get_current_org
from .base import AccountBaseAutomation, ChangeSecretMixin

__all__ = ['ChangeSecretAutomation', 'ChangeSecretRecord', 'BaseSecretRecord']


class ChangeSecretAutomation(ChangeSecretMixin, AccountBaseAutomation):
    allow_asset_selections = True
    recipients = models.ManyToManyField('users.User', verbose_name=_("Recipient"), blank=True)

    def save(self, *args, **kwargs):
        self.type = AutomationTypes.change_secret
        super().save(*args, **kwargs)

    class Meta:
        verbose_name = _("Change secret automation")

    @classmethod
    def eligible_accounts(cls, accounts):
        return super().eligible_accounts(accounts.filter(secret_reset=True))

    def to_attr_json(self):
        attr_json = super().to_attr_json()
        attr_json.update({
            'recipients': [str(r.id) for r in self.recipients.all()]
        })
        return attr_json


class BaseSecretRecord(JMSBaseModel):
    account = models.ForeignKey(
        'accounts.Account', on_delete=models.SET_NULL,
        null=True, related_name='%(class)ss'
    )
    asset = models.ForeignKey(
        'assets.Asset', on_delete=models.SET_NULL,
        null=True, related_name='asset_%(class)ss'
    )
    execution = models.ForeignKey(
        'accounts.AutomationExecution', on_delete=models.SET_NULL,
        null=True, related_name='execution_%(class)ss',
    )
    date_finished = models.DateTimeField(blank=True, null=True, verbose_name=_('Date finished'), db_index=True)
    status = models.CharField(
        max_length=16, verbose_name=_('Status'), default=ChangeSecretRecordStatusChoice.pending.value
    )
    error = models.TextField(blank=True, null=True, verbose_name=_('Error'))

    class Meta:
        abstract = True

    def __str__(self) -> str:
        return f'{self.account.username}@{self.asset}'

    @classmethod
    def get_valid_records(cls):
        org = get_current_org()
        if org is None or org.is_root():
            kwargs = {}
        else:
            kwargs = {'execution__org_id': org.id}

        return cls.objects.exclude(
            Q(execution__isnull=True) | Q(asset__isnull=True) | Q(account__isnull=True)
        ).filter(**kwargs)


class ChangeSecretRecord(BaseSecretRecord):
    old_secret = fields.EncryptTextField(blank=True, null=True, verbose_name=_('Old secret'))
    new_secret = fields.EncryptTextField(blank=True, null=True, verbose_name=_('New secret'))
    account_version = models.IntegerField(
        blank=True, null=True, verbose_name=_('Account version')
    )
    verification_status = models.CharField(
        max_length=16, choices=ChangeSecretRecordStatusChoice.choices,
        blank=True, default='', verbose_name=_('Verification status')
    )
    verification_error = models.TextField(
        blank=True, default='', verbose_name=_('Verification error')
    )
    date_verified = models.DateTimeField(
        blank=True, null=True, verbose_name=_('Date verified')
    )
    ignore_fail = models.BooleanField(default=False, verbose_name=_('Ignore fail'))

    class Meta:
        verbose_name = _("Change secret record")
