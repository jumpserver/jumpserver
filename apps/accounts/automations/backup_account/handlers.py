import os
import time
from collections import defaultdict
from collections.abc import Collection
from tempfile import TemporaryDirectory

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db.models import F, QuerySet
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from accounts.const import AccountBackupType
from accounts.models import BackupAccountAutomation, Account
from accounts.notifications import AccountBackupExecutionTaskMsg, AccountBackupByObjStorageExecutionTaskMsg
from accounts.serializers import AccountSecretSerializer
from assets.const import AllTypes
from common.const import Status
from common.utils.file import encrypt_and_compress_zip_file, zip_files
from common.utils.timezone import local_now_filename, local_now_display
from terminal.models.component.storage import ReplayStorage
from users.models import User

PATH = os.path.join(os.path.dirname(settings.BASE_DIR), 'tmp')
split_help_text = _('The account key will be split into two parts and sent')


class RecipientsNotFound(Exception):
    pass


class BaseAccountHandler:
    @classmethod
    def unpack_data(cls, serializer_data, serializer, data=None):
        if data is None:
            data = {}
        for k, v in serializer_data.items():
            field = serializer.fields.get(k)
            if isinstance(field, serializers.Serializer) and isinstance(v, dict):
                cls.unpack_data(v, field, data)
            else:
                if isinstance(v, dict):
                    v = v.get('label')
                elif v is None:
                    v = ''
                data[k] = v
        return data

    @classmethod
    def get_header_fields(cls, serializer: serializers.Serializer):
        try:
            exclude_backup_fields = getattr(serializer, 'Meta').exclude_backup_fields
        except AttributeError:
            exclude_backup_fields = []
        backup_fields = serializer.fields.keys()

        header_fields = {}
        for field in backup_fields:
            if field in exclude_backup_fields:
                continue

            v = serializer.fields[field]
            if isinstance(v, serializers.Serializer):
                _fields = cls.get_header_fields(v)
                header_fields.update(_fields)
            else:
                header_fields[field] = str(v.label)
        return header_fields

    @classmethod
    def create_row(cls, data, header_fields, serializer):
        data = cls.unpack_data(data, serializer)
        row_dict = {}
        for field, header_name in header_fields.items():
            row_dict[header_name] = str(data.get(field, field))
        return row_dict

    @classmethod
    def add_rows(cls, data, header_fields, sheet, serializer):
        data_map = defaultdict(list)
        for i in data:
            row = cls.create_row(i, header_fields, serializer)
            if sheet not in data_map:
                data_map[sheet].append(list(row.keys()))
            data_map[sheet].append(list(row.values()))
        return data_map


class AssetAccountHandler(BaseAccountHandler):
    @staticmethod
    def get_filename(name: str, directory: str | None = None) -> str:
        name = name.replace('/', '-')
        filename = os.path.join(
            directory or PATH, f'{name}-{local_now_filename()}-{time.time()}.xlsx'
        )
        return filename

    @staticmethod
    def handler_secret(data, section):
        for account_data in data:
            secret = account_data.get('secret')
            if not secret:
                continue
            length = len(secret)
            index = length // 2
            if section == "front":
                secret = secret[:index] + '*' * (length - index)
            elif section == "back":
                secret = '*' * (length - index) + secret[index:]
            account_data['secret'] = secret

    @classmethod
    def iter_sheet_rows(cls, accounts, section, batch_size=500):
        type_dict = {}
        for i in AllTypes.grouped_choices_to_objs():
            for j in i['children']:
                type_dict[j['value']] = j['display_name']

        header_fields = None
        seen_sheets = set()
        last_pk = None
        exported_count = 0
        # MySQL's normal cursor buffers the result, so iterator() alone does
        # not bound memory. A stable keyset also avoids OFFSET shifts when an
        # account is removed while a large backup is being generated.
        accounts = accounts.order_by('pk')
        while True:
            batch_qs = accounts if last_pk is None else accounts.filter(pk__gt=last_pk)
            batch = list(batch_qs[:batch_size])
            if not batch:
                break
            last_pk = batch[-1].pk
            exported_count += len(batch)
            if header_fields is None:
                serializer = AccountSecretSerializer(batch[0])
                header_fields = cls.get_header_fields(serializer)
            data = AccountSecretSerializer(batch, many=True).data
            cls.handler_secret(data, section)
            for account, item in zip(batch, data):
                sheet_name = str(type_dict.get(account.type, account.type))
                row = cls.create_row(item, header_fields, serializer)
                if sheet_name not in seen_sheets:
                    seen_sheets.add(sheet_name)
                    yield sheet_name, list(row.keys())
                yield sheet_name, list(row.values())
        number_of_backup_accounts = _('Number of backup accounts')
        print('\033[33m- {}: {}\033[0m'.format(number_of_backup_accounts, exported_count))


class AccountBackupHandler:
    def __init__(self, manager, execution):
        self.manager = manager
        self.execution = execution
        self.name = self.execution.snapshot.get('name', '-')

    def get_accounts(self) -> QuerySet[Account]:
        # TODO 可以优化一下查询 在账号上做 category 的缓存 避免数据量大时连表操作
        types = self.execution.snapshot.get('types', [])
        self.manager.summary['total_types'] = len(types)
        qs = Account.objects.filter(
            asset__platform__type__in=types
        ).annotate(type=F('asset__platform__type'))
        qs = AccountSecretSerializer.setup_eager_loading(qs)
        return AccountSecretSerializer.setup_eager_labels(qs)

    def create_excel(self, section: str = 'complete', directory: str | None = None) -> list[str]:
        from xlsxwriter import Workbook

        hint = _('Generating asset related backup information files')
        print(
            f'\033[32m>>> {hint}\033[0m'
            ''
        )

        time_start = time.time()
        files = []
        accounts = self.get_accounts()
        count = accounts.count()
        self.manager.summary['total_accounts'] = count
        if not count:
            return files

        filename = AssetAccountHandler.get_filename(self.name, directory)

        with Workbook(filename, {'constant_memory': True, 'tmpdir': directory}) as wb:
            worksheets = {}
            row_indices = defaultdict(int)
            for sheet, row_data in AssetAccountHandler.iter_sheet_rows(accounts, section):
                if sheet not in worksheets:
                    worksheets[sheet] = wb.add_worksheet(sheet)
                ws = worksheets[sheet]
                row_index = row_indices[sheet]
                for col_index, col_data in enumerate(row_data):
                    ws.write_string(row_index, col_index, col_data)
                row_indices[sheet] += 1
            self.manager.summary['total_accounts'] = sum(row_indices.values()) - len(worksheets)
        files.append(filename)
        timedelta = round((time.time() - time_start), 2)
        time_cost = _('Duration')
        file_created = _('Backup file creation completed')
        print('{}: {} {}s'.format(file_created, time_cost, timedelta))
        return files

    def send_backup_mail(self, files, recipients):
        if not files:
            return
        recipients = User.objects.filter(id__in=list(recipients))
        msg = _("Start sending backup emails")
        print(
            f'\033[32m>>> {msg}\033[0m'
            ''
        )
        name = self.name
        for user in recipients:
            if not user.secret_key:
                attachment_list = []
            else:
                attachment = os.path.join(PATH, f'{name}-{local_now_filename()}-{time.time()}.zip')
                encrypt_and_compress_zip_file(attachment, user.secret_key, files)
                attachment_list = [attachment]
            AccountBackupExecutionTaskMsg(name, user).publish(attachment_list)

        for file in files:
            os.remove(file)

    def _record_error(self, error: str, status: Status = Status.failed) -> None:
        previous = self.manager.summary.get('error')
        self.manager.summary['error'] = f'{previous}; {error}' if previous else error
        self.manager.status = status

    def send_backup_obj_storage(
        self, recipients: Collection[str], password: str | None, section: str = 'complete',
    ) -> None:
        with TemporaryDirectory(dir=PATH) as directory:
            files = self.create_excel(section, directory)
            if not files:
                return
            print('\033[32m>>> 📃 ---> sftp \033[0m')
            attachment = os.path.splitext(files[0])[0] + '.zip'
            if password:
                encrypt_file = _('Encrypting files using encryption password')
                print(f'\033[32m>>> {encrypt_file}\033[0m')
                encrypt_and_compress_zip_file(attachment, password, files)
            else:
                zip_files(attachment, files)

            targets = {str(rec.id): rec for rec in ReplayStorage.objects.filter(id__in=list(recipients))}
            for target_id in recipients:
                rec = targets.get(str(target_id))
                if rec is None:
                    self._record_error(f"{target_id}: {_('Recipients not found')}")
                    continue
                try:
                    AccountBackupByObjStorageExecutionTaskMsg(self.name, rec).publish(attachment)
                except SoftTimeLimitExceeded:
                    raise
                except Exception as exc:
                    self._record_error(f'{rec.name}: {str(exc) or type(exc).__name__}')
                else:
                    print('{}: {}({})'.format(_('The backup file will be sent to'), rec.name, rec.id))

    def _run(self) -> None:
        try:
            backup_type = self.execution.snapshot.get('backup_type', AccountBackupType.email)
            if backup_type == AccountBackupType.email:
                self.backup_by_email()
            elif backup_type == AccountBackupType.object_storage:
                self.backup_by_obj_storage()
        except Exception as e:
            error = str(e) or type(e).__name__
            print(f'\033[31m>>> {error}\033[0m')
            self._record_error(error, Status.error)

    def backup_by_obj_storage(self) -> None:
        object_id = self.execution.snapshot.get('id')
        zip_encrypt_password = BackupAccountAutomation.objects.get(id=object_id).zip_encrypt_password
        obj_recipients_part_one = self.execution.snapshot.get('obj_recipients_part_one', [])
        obj_recipients_part_two = self.execution.snapshot.get('obj_recipients_part_two', [])
        no_assigned_sftp_server = _('The backup task has no assigned sftp server')
        if not obj_recipients_part_one and not obj_recipients_part_two:
            print(
                '\n'
                f'\033[31m>>> {no_assigned_sftp_server}\033[0m'
                ''
            )
            raise RecipientsNotFound(_('Recipients not found'))
        if obj_recipients_part_one and obj_recipients_part_two:
            print(f'\033[32m>>> {split_help_text}\033[0m')
            self.send_backup_obj_storage(obj_recipients_part_one, zip_encrypt_password, 'front')
            self.send_backup_obj_storage(obj_recipients_part_two, zip_encrypt_password, 'back')
        else:
            recipients = obj_recipients_part_one or obj_recipients_part_two
            self.send_backup_obj_storage(recipients, zip_encrypt_password)

    def backup_by_email(self):
        warn_text = _('The backup task has no assigned recipient')
        recipients_part_one = self.execution.snapshot.get('recipients_part_one', [])
        recipients_part_two = self.execution.snapshot.get('recipients_part_two', [])
        if not recipients_part_one and not recipients_part_two:
            print(
                '\n'
                f'\033[31m>>> {warn_text}\033[0m'
                ''
            )
            return
        if recipients_part_one and recipients_part_two:
            print(f'\033[32m>>> {split_help_text}\033[0m')
            files = self.create_excel(section='front')
            self.send_backup_mail(files, recipients_part_one)

            files = self.create_excel(section='back')
            self.send_backup_mail(files, recipients_part_two)
        else:
            recipients = recipients_part_one or recipients_part_two
            files = self.create_excel()
            self.send_backup_mail(files, recipients)

    def run(self):
        print('{}: {}'.format(_('Plan start'), local_now_display()))
        self._run()
