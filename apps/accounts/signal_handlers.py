from collections import defaultdict
from typing import Any

from django.db.models.deletion import ProtectedError
from django.db.models.signals import pre_delete, post_delete
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils.functional import LazyObject
from django.utils.translation import gettext_noop

from accounts.backends import vault_client, refresh_vault_client
from accounts.const import AutomationTypes, ChangeSecretRecordStatusChoice, SecretType, Source
from audits.const import ActivityChoices
from audits.signal_handlers import create_activities
from common.decorators import merge_delay_run
from common.signals import django_ready
from common.utils import get_logger, i18n_fmt
from common.utils.connection import RedisPubSub
from notifications.webhooks import triggers
from settings.const import SERVICE_SECRET_FIELDS
from settings.signals import setting_changed
from .exceptions import VaultException
from .models import Account, AccountTemplate, ChangeSecretRecord, PersonalAssetCredential
from .models.mixins.vault import VAULT_CREDENTIAL_FIELDS, VAULT_METADATA_FIELDS
from .tasks.push_account import push_accounts_to_assets_task

logger = get_logger(__name__)


@merge_delay_run(ttl=5)
def push_accounts_if_need(accounts=()):
    from .models import AccountTemplate

    template_accounts = defaultdict(list)
    for ac in accounts:
        # 再强调一次吧
        if ac.source != Source.TEMPLATE:
            continue
        template_accounts[ac.source_id].append(ac)

    for source_id, accounts in template_accounts.items():
        template = AccountTemplate.objects.filter(id=source_id).first()
        if not template or not template.auto_push:
            continue
        logger.debug("Push accounts to source: %s", source_id)
        account_ids = [str(ac.id) for ac in accounts]
        task = push_accounts_to_assets_task.delay(
            account_ids, params=template.push_params, accounts_just_created=True,
        )
        detail = i18n_fmt(
            gettext_noop('Push related accounts to assets: %s, by system'),
            len(account_ids)
        )
        create_activities([str(template.id)], detail, task.id, ActivityChoices.task, template.org_id)
        logger.debug("Push accounts to source: %s, task: %s", source_id, task)


def create_accounts_activities(account, action='create'):
    if action == 'create':
        detail = i18n_fmt(gettext_noop('Add account: %s'), str(account))
    else:
        detail = i18n_fmt(gettext_noop('Delete account: %s'), str(account))
    create_activities([account.asset_id], detail, None, ActivityChoices.operate_log, account.org_id)


@receiver(post_save, sender=Account)
def on_account_create_by_template(
    sender: type[Account], instance: Account, created: bool = False, using: str | None = None, **kwargs: Any,
) -> None:
    if not created:
        return
    push_accounts_if_need.delay(accounts=(instance,))
    create_accounts_activities(instance, action='create')


@receiver(post_save, sender=ChangeSecretRecord)
def on_change_secret_record_failed(sender, instance, **kwargs):
    # Push automations reuse these records; only report secret changes.
    if instance.status != ChangeSecretRecordStatusChoice.failed or instance.ignore_fail:
        return
    execution = instance.execution
    if execution is None or execution.type != AutomationTypes.change_secret:
        return
    # The record id is the dedupe key, so later saves of a failed record send nothing.
    triggers.secret_change_failed(instance)


@receiver(pre_delete, sender=AccountTemplate)
def protect_followed_account_template(sender, instance, **kwargs):
    from orgs.utils import tmp_to_org
    with tmp_to_org(instance.org_id):
        accounts = Account.objects.filter(
            org_id=instance.org_id, source=Source.TEMPLATE,
            source_id=str(instance.id), follow_template=True,
        )
        if accounts.exists():
            raise ProtectedError('Disable account template following before deleting the template.', accounts)


@receiver(pre_delete, sender=Account)
def on_account_pre_delete(sender: type[Account], instance: Account, using: str, **kwargs: Any) -> None:
    # History and Vault may need deferred attributes after the row is gone.
    if deferred := instance.get_deferred_fields():
        instance.refresh_from_db(using=using, fields=deferred)


@receiver(post_delete, sender=Account)
def on_account_delete(sender, instance, **kwargs):
    create_accounts_activities(instance, action='delete')


class VaultSignalHandler(object):
    """ 处理 Vault 相关的信号 """

    @staticmethod
    def save_to_vault(sender, instance, created, **kwargs):
        if isinstance(instance, Account) and instance.follows_template:
            return
        if instance.secret_type == SecretType.SSH_CERTIFICATE:
            return
        if getattr(instance, 'skip_vault_when_saving', False):
            return
        try:
            if created or getattr(instance, '_create_vault_on_detach', False):
                vault_client.create(instance)
            else:
                update_fields = kwargs.get('update_fields')
                if (isinstance(instance, (Account, AccountTemplate, PersonalAssetCredential))
                        and update_fields is not None
                        and not VAULT_CREDENTIAL_FIELDS.intersection(update_fields)):
                    # Metadata edits must not rewrite a concurrently changed credential.
                    if instance.is_sync_metadata and VAULT_METADATA_FIELDS.intersection(update_fields):
                        vault_client.save_metadata(vault_client.build_entry(instance))
                else:
                    vault_client.update(instance)
        except Exception as e:
            logger.exception('Vault save failed: %s', e)
            raise VaultException()

    @staticmethod
    def delete_to_vault(sender, instance, **kwargs):
        if instance.secret_type == SecretType.SSH_CERTIFICATE:
            return
        try:
            vault_client.delete(instance)
        except Exception as e:
            logger.exception('Vault delete failed: %s', e)
            raise VaultException()


for model in (
        Account, AccountTemplate, Account.history.model,
        PersonalAssetCredential,
):
    post_save.connect(VaultSignalHandler.save_to_vault, sender=model)
    post_delete.connect(VaultSignalHandler.delete_to_vault, sender=model)


class VaultPubSub(LazyObject):
    def _setup(self):
        self._wrapped = RedisPubSub('refresh_vault')


vault_pub_sub = VaultPubSub()


@receiver(django_ready)
def subscribe_vault_change(sender, **kwargs):
    logger.debug("Start subscribe vault change")

    vault_pub_sub.subscribe(lambda name: refresh_vault_client())


@receiver(setting_changed)
def refresh_vault_credential(sender, name, **kwargs):
    if name in SERVICE_SECRET_FIELDS['vault']:
        refresh_vault_client()
