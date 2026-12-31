from typing import Any

from django.db import models
from django.db.models import Count, Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ValidationError

from accounts.const import SecretStrategy, SecretType, Source, default_ssh_key_rules

from labels.mixins import LabeledMixin
from .account import Account
from .base import BaseAccount, SecretWithRandomMixin

__all__ = ['AccountTemplate', ]


class AccountTemplate(LabeledMixin, BaseAccount, SecretWithRandomMixin):
    su_from = models.ForeignKey(
        'self', related_name='su_to', null=True,
        on_delete=models.SET_NULL, verbose_name=_("Su from")
    )
    ssh_key_rules = models.JSONField(default=default_ssh_key_rules, verbose_name=_('SSH key rules'))
    auto_push = models.BooleanField(default=False, verbose_name=_('Auto push'))
    platforms = models.ManyToManyField(
        'assets.Platform', related_name='account_templates',
        verbose_name=_('Platforms'), blank=True,
    )
    push_params = models.JSONField(default=dict, verbose_name=_('Push params'))

    class Meta:
        verbose_name = _('Account template')
        unique_together = (
            ('name', 'org_id'),
        )
        permissions = [
            ('view_accounttemplatesecret', _('Can view asset account template secret')),
        ]

    def __str__(self):
        return f'{self.name}({self.username})'

    @classmethod
    def get_su_from_account_templates(cls, pk=None):
        if pk is None:
            return cls.objects.all()
        return cls.objects.exclude(Q(id=pk) | Q(su_from_id=pk))

    def get_su_from_account(self, asset):
        su_from = self.su_from
        if su_from and asset.platform.su_enabled:
            return asset.find_account(su_from.username, su_from.secret_type)

    def bulk_update_accounts(self, accounts):
        history_model = Account.history.model
        account_ids = accounts.values_list('id', flat=True)
        history_accounts = history_model.objects.filter(id__in=account_ids)
        account_id_count_map = {
            str(i['id']): i['count']
            for i in history_accounts.values('id').order_by('id')
            .annotate(count=Count(1)).values('id', 'count')
        }

        for account in accounts:
            account_id = str(account.id)
            account.version = account_id_count_map.get(account_id) + 1
            account.secret = self.get_secret()
        Account.objects.bulk_update(accounts, ['version', 'secret'])

    @staticmethod
    def bulk_create_history_accounts(accounts, user_id):
        history_model = Account.history.model
        history_account_objs = []
        for account in accounts:
            history_account_objs.append(
                history_model(
                    id=account.id,
                    version=account.version,
                    secret=account.secret,
                    secret_type=account.secret_type,
                    history_user_id=user_id,
                    history_date=timezone.now()
                )
            )
        history_model.objects.bulk_create(history_account_objs)

    def bulk_sync_account_secret(self, accounts, user_id):
        """ 批量同步账号密码 """
        self.bulk_update_accounts(accounts)
        self.bulk_create_history_accounts(accounts, user_id)

    def save(self, *args: Any, **kwargs: Any) -> None:
        previous = None
        if not self._state.adding:
            previous = type(self).objects.filter(pk=self.pk).first()
        if previous and previous.secret_type != self.secret_type:
            if Account.objects.filter(
                org_id=self.org_id, source=Source.TEMPLATE,
                source_id=str(self.pk), follow_template=True,
            ).exists():
                raise ValidationError({'secret_type': _('Disable account template following before changing the secret type.')})
        generation_fields = {'secret_strategy', 'secret_type'}
        if self.secret_type == SecretType.SSH_KEY:
            generation_fields.add('ssh_key_rules')
        elif self.secret_type == SecretType.PASSWORD:
            generation_fields.add('password_rules')
        if kwargs.get('update_fields') is not None:
            generation_fields.intersection_update(kwargs['update_fields'])
        generate = self.secret_strategy != SecretStrategy.custom and (
            previous is None or any(getattr(previous, f) != getattr(self, f) for f in generation_fields)
        )
        if generate:
            vars(self).pop('secret_generator', None)
            self.secret = self.get_secret()
            vars(self).pop('public_key', None)
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = list(set(kwargs['update_fields']) | {'_secret'})
        super().save(*args, **kwargs)
