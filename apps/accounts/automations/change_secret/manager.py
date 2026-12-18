import os
from tempfile import TemporaryDirectory

from django.conf import settings
from django.utils.translation import gettext_lazy as _

from accounts.const import (
    AutomationTypes, SecretStrategy, ChangeSecretRecordStatusChoice
)
from accounts.models import ChangeSecretRecord
from accounts.notifications import ChangeSecretExecutionTaskMsg
from accounts.serializers import ChangeSecretRecordBackUpSerializer
from common.const import Status
from common.utils import get_logger
from common.utils.file import encrypt_and_compress_zip_file
from common.utils.timezone import local_now_filename
from ops.ansible.utils import escape_jinja2_syntax
from ..base.manager import BaseChangeSecretPushManager

logger = get_logger(__name__)


class ChangeSecretManager(BaseChangeSecretPushManager):
    ansible_account_prefer = ''

    @classmethod
    def method_type(cls):
        return AutomationTypes.change_secret

    def gen_account_inventory(self, account, asset, h, path_dir):
        record = self.get_or_create_record(asset, account, h['name'])
        new_secret, private_key_path = self.handle_ssh_secret(account.secret_type, record.new_secret, path_dir)
        h = self.gen_inventory(h, account, new_secret, private_key_path, asset, path_dir)
        error = self.get_old_secret_required_error(asset, h)
        if error:
            if not record.old_secret:
                raise ValueError(error)
            h['account']['old_secret'] = escape_jinja2_syntax(
                record.old_secret
            )
        if (
                self.get_change_secret_method_id(asset) == 'change_secret_by_ldap'
                and self.is_retried_record(asset, account)
        ):
            # Only a retried record's secret may already have been applied by an
            # earlier attempt; a new record's secret has never been sent to AD.
            h['account']['change_started_at'] = int(record.date_created.timestamp())
        return h, record

    def is_retried_record(self, asset, account):
        return f'{asset.id}-{account.id}' in self.record_map

    @staticmethod
    def get_change_secret_method_id(asset):
        return getattr(asset.platform.automation, 'change_secret_method', None)

    @staticmethod
    def get_old_secret_required_error(asset, h):
        if (
                asset.platform.type == 'oracle'
                and h['jms_asset'].get(
                    'oracle_change_secret_with_old_password', False
                )
        ):
            return _(
                'The currently managed password is required when Oracle '
                'password changes use the REPLACE clause'
            )
        if (
                ChangeSecretManager.get_change_secret_method_id(asset) == 'change_secret_by_ldap'
                and (h.get('params') or {}).get('use_current_password')
        ):
            return _(
                'The currently managed password is required when AD '
                'passwords are changed with the current password'
            )
        return None

    def get_or_create_record(self, asset, account, name):
        asset_account_id = f'{asset.id}-{account.id}'

        if asset_account_id in self.record_map:
            record_id = self.record_map[asset_account_id]
            record = ChangeSecretRecord.objects.filter(id=record_id).first()
            if not record:
                raise ValueError(_(
                    'Change secret record not found: %(record_id)s'
                ) % {'record_id': record_id})
            record.status = ChangeSecretRecordStatusChoice.pending.value
            record.error = ''
            record.date_finished = None
            record.save(update_fields=['status', 'error', 'date_finished'])
        else:
            new_secret = self.get_secret(account)
            record = self.create_record(asset, account, new_secret)

        self.name_record_mapper[name] = record
        return record

    def create_record(self, asset, account, new_secret):
        # Persist both the old and candidate secret before touching the remote
        # account. If the worker is killed after the remote change, the
        # candidate remains recoverable and the record stays pending.
        record = ChangeSecretRecord.objects.create(
            asset=asset, account=account, execution=self.execution,
            old_secret=account.secret, new_secret=new_secret,
            account_version=account.version,
            comment=f'{account.username}@{asset.address}'
        )
        return record

    def check_secret(self):
        if self.secret_strategy == SecretStrategy.custom \
                and not self.execution.snapshot.get('secret'):
            print(_("Secret cannot be empty"))
            return False
        return True

    def get_runners(self):
        if not self.check_secret():
            self.status = Status.failed
            return []
        return super().get_runners()

    @staticmethod
    def get_summary(records):
        succeed, failed, unverified = (
            BaseChangeSecretPushManager.get_record_result_counts(records)
        )
        total = succeed + failed + unverified
        summary = _(
            'Successful: %(success)s, Needs verification: %(unverified)s, '
            'Failed: %(failed)s, Total: %(total)s'
        ) % {
            'success': succeed,
            'unverified': unverified,
            'failed': failed,
            'total': total,
        }
        return summary

    def send_report_if_need(self, *args, **kwargs):
        if self.secret_type and not self.check_secret():
            return

        records = list(self.name_record_mapper.values())
        if self.record_map:
            return

        recipients = self.execution.recipients
        if not recipients:
            return

        if not records:
            return

        summary = self.get_summary(records)
        self.send_record_mail(recipients, records, summary)

    def send_record_mail(self, recipients, records, summary):
        name = self.execution.snapshot['name']
        path = os.path.join(os.path.dirname(settings.BASE_DIR), 'tmp')
        with TemporaryDirectory(dir=path) as directory:
            basename = f'{name.replace("/", "-")}-{local_now_filename()}'
            filename = os.path.join(directory, basename + '.xlsx')
            attachment = os.path.join(directory, basename + '.zip')
            if not self.create_file(records, filename):
                return

            for user in recipients:
                try:
                    attachments = []
                    if user.secret_key:
                        encrypt_and_compress_zip_file(attachment, user.secret_key, [filename])
                        attachments = [attachment]
                    sent = ChangeSecretExecutionTaskMsg(name, user, summary).publish(attachments)
                except Exception as exc:
                    self.print_log(f"{_('Send')} {user.email}: {_('Failed')} ({type(exc).__name__})", 'error')
                    continue
                result = _('Success') if sent else _('Failed')
                self.print_log(f"{_('Send')} {user.email}: {result}", 'success' if sent else 'error')

    @staticmethod
    def create_file(records, filename):
        from itertools import islice
        from xlsxwriter import Workbook

        serializer_cls = ChangeSecretRecordBackUpSerializer
        records = iter(records)
        batch = list(islice(records, 500))
        if not batch:
            return False

        with Workbook(filename, {'constant_memory': True}) as wb:
            ws = wb.add_worksheet('Sheet1')
            serializer = serializer_cls(batch, many=True)
            header = [str(v.label) for v in serializer.child.fields.values()]
            for col_index, value in enumerate(header):
                ws.write_string(0, col_index, value)
            row_index = 1
            while batch:
                serializer = serializer_cls(batch, many=True)
                for row in serializer.data:
                    for col_index, value in enumerate(row.values()):
                        ws.write_string(row_index, col_index, str(value))
                    row_index += 1
                batch = list(islice(records, 500))
        return True

    def get_report_template(self):
        return "accounts/change_secret_report.html"
