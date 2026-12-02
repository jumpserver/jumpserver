from django.utils.translation import gettext_lazy as _

from accounts.const import (
    AutomationTypes,
)
from common.utils import get_logger
from ops.ansible.inventory import JMSInventory
from ..base.manager import BaseChangeSecretPushManager
from ...models import PushSecretRecord

logger = get_logger(__name__)


class PushAccountManager(BaseChangeSecretPushManager):

    @staticmethod
    def require_update_version(account, record):
        account.skip_history_when_saving = True
        return False

    @classmethod
    def method_type(cls):
        return AutomationTypes.push_account

    def get_inventory_account_selector(self):
        if not self.execution.snapshot.get('accounts_just_created'):
            return super().get_inventory_account_selector()

        new_account_ids = set(map(str, self.account_ids))

        def select_account(asset):
            accounts = JMSInventory.sorted_accounts(asset.all_accounts.filter(is_active=True))
            for account in accounts:
                if str(account.id) in new_account_ids:
                    continue
                if asset.platform.su_enabled and str(account.su_from_id) in new_account_ids:
                    continue
                return account
            # A newly registered credential can already exist on the asset.
            return accounts[0] if accounts else None

        return select_account

    def get_secret(self, account):
        secret = account.secret
        if not secret and not account.follows_template:
            secret = super().get_secret(account)
        return secret

    def gen_account_inventory(self, account, asset, h, path_dir):
        secret = self.get_secret(account)
        secret_type = account.secret_type
        if not secret:
            raise ValueError(_('Secret cannot be empty'))
        record = self.get_or_create_record(asset, account, h['name'])
        new_secret, private_key_path = self.handle_ssh_secret(secret_type, secret, path_dir)
        h = self.gen_inventory(h, account, new_secret, private_key_path, asset, path_dir)
        return h, record

    def get_or_create_record(self, asset, account, name):
        asset_account_id = f'{asset.id}-{account.id}'

        if asset_account_id in self.record_map:
            record_id = self.record_map[asset_account_id]
            record = PushSecretRecord.objects.filter(id=record_id).first()
            if not record:
                raise ValueError(_(
                    'Push secret record not found: %(record_id)s'
                ) % {'record_id': record_id})
        else:
            record = self.create_record(asset, account)

        self.name_record_mapper[name] = record
        return record

    def create_record(self, asset, account):
        record = PushSecretRecord.objects.create(
            asset=asset, account=account, execution=self.execution,
            comment=f'{account.username}@{asset.address}'
        )
        return record

    def print_summary(self):
        records = {
            str(record.id): record
            for record in self.name_record_mapper.values()
        }.values()
        success, failed, unverified = self.get_record_result_counts(records)
        # Inventory preparation can reject an account before a push record is
        # created. Include those failures in the final summary while avoiding
        # double-counting record failures already tracked by fail_accounts.
        failed = max(failed, self.summary.get('fail_accounts', 0))
        self.print_result_summary(
            success,
            failed,
            unverified,
            total=success + failed + unverified,
            include_unverified=True,
        )

    def get_report_template(self):
        return "accounts/push_account_report.html"
