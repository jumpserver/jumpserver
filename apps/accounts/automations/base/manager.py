import json
import os
import re
import shutil
from collections import defaultdict
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from accounts.const import AutomationTypes, SSHKeyStrategy, SecretStrategy, SecretType, ChangeSecretRecordStatusChoice, \
    ChangeSecretAccountStatus
from accounts.models import Account, ChangeSecretAutomation, PushAccountAutomation
from accounts.utils import SecretGenerator, account_secret_task_status
from assets.automations.base.manager import BasePlaybookManager
from assets.const import HostTypes
from assets.const.ds import DirectoryTypes
from assets.models import Asset, PlatformAutomation
from common.const import Status
from common.db.utils import safe_atomic_db_connection
from common.utils import get_logger
from ops.ansible.exception import AnsibleDockerImageNotFound
from ops.ansible.runner import SuperPlaybookRunner
from ops.ansible.utils import escape_jinja2_syntax, neutralize_jinja2_syntax

logger = get_logger(__name__)


class AccountBasePlaybookManager(BasePlaybookManager):
    template_path = ''

    @staticmethod
    def changes_execution_account(runner):
        try:
            with open(runner.inventory, 'r') as inventory_file:
                inventory = json.load(inventory_file)
        except (OSError, TypeError, ValueError):
            return False

        hosts = inventory.get('all', {}).get('hosts', {})
        for detail in hosts.values():
            target = (detail.get('account') or {}).get('username')
            execution = (
                (detail.get('jms_account') or {}).get('username')
                or detail.get('ansible_user')
            )
            if (
                    target and execution
                    and str(target).casefold() == str(execution).casefold()
            ):
                return True
        return False

    @staticmethod
    def configure_runner_environment(runner):
        BasePlaybookManager.configure_runner_environment(runner)
        # Account automations represent every account as an Ansible host. The
        # hosts can share one physical asset and one privileged account, so
        # re-authenticating for every task creates dozens of identical SSH
        # logins. Serialize creation of the first connection and reuse it for
        # the remaining operations on that endpoint.
        if not AccountBasePlaybookManager.changes_execution_account(runner):
            runner.envs.setdefault(
                'ANSIBLE_SSH_ARGS',
                '-C -o ControlMaster=auto -o ControlPersist=60s',
            )
        wrapper_source = os.path.join(
            settings.APPS_DIR, 'ops', 'ansible', 'serialized_ssh.py'
        )
        wrapper_dir = os.path.join(
            runner.project_dir, '.serialized-ssh'
        )
        os.makedirs(wrapper_dir, mode=0o700, exist_ok=True)
        for client in ('ssh', 'scp', 'sftp'):
            wrapper_path = os.path.join(wrapper_dir, client)
            shutil.copyfile(wrapper_source, wrapper_path)
            os.chmod(wrapper_path, 0o700)
            runner.envs[f'ANSIBLE_{client.upper()}_EXECUTABLE'] = (
                wrapper_path
            )

    def get_target_summary(self):
        account_count = len(set(map(
            str, self.execution.snapshot.get('accounts', [])
        )))
        asset_count = len(set(map(
            str, self.execution.snapshot.get('assets', [])
        )))
        return _(
            "Targets: %(accounts)s account(s) on %(assets)s asset(s)"
        ) % {
            'accounts': account_count,
            'assets': asset_count,
        }

    def get_execution_asset_source_ids(self):
        source_asset_ids_by_asset_id = getattr(
            self, '_source_asset_ids_by_asset_id', None
        )
        if source_asset_ids_by_asset_id is not None:
            return source_asset_ids_by_asset_id

        # An asset can use accounts from joined directory services. Keep the
        # same source set as Asset.all_accounts without querying that relation
        # repeatedly while generating a large inventory.
        asset_ids = {
            str(asset_id)
            for asset_id in self.execution.get_all_asset_ids()
        }
        source_asset_ids_by_asset_id = {
            asset_id: {asset_id} for asset_id in asset_ids
        }
        from assets.models import Asset
        relations = Asset.directory_services.through.objects.filter(
            asset_id__in=asset_ids
        ).values_list('asset_id', 'directoryservice_id')
        for asset_id, directory_service_id in relations:
            source_asset_ids_by_asset_id[str(asset_id)].add(
                str(directory_service_id)
            )
        self._source_asset_ids_by_asset_id = source_asset_ids_by_asset_id
        return source_asset_ids_by_asset_id

    def index_accounts_by_execution_asset(self, accounts, include_related=True):
        if include_related:
            accounts = accounts.select_related(
                'asset__platform', 'asset__ds', 'su_from',
                'su_from__asset__platform', 'su_from__asset__ds',
            )

        accounts_by_source_asset_id = defaultdict(list)
        for account in accounts:
            accounts_by_source_asset_id[str(account.asset_id)].append(account)

        accounts_by_asset_id = defaultdict(list)
        for asset_id, source_asset_ids in (
                self.get_execution_asset_source_ids().items()
        ):
            for source_asset_id in source_asset_ids:
                accounts_by_asset_id[asset_id].extend(
                    accounts_by_source_asset_id[source_asset_id]
                )
        return accounts_by_asset_id

    @property
    def platform_automation_methods(self):
        from assets.const import AllTypes
        return AllTypes.get_automation_methods()


class BaseChangeSecretPushManager(AccountBasePlaybookManager):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.secret_type = self.execution.snapshot.get('secret_type')
        self.secret_strategy = self.execution.snapshot.get(
            'secret_strategy', SecretStrategy.custom
        )
        self.ssh_key_change_strategy = self.execution.snapshot.get(
            'ssh_key_change_strategy', SSHKeyStrategy.set_jms
        )
        self.account_ids = self.execution.snapshot['accounts']
        self.record_map = self.execution.snapshot.get('record_map', {})  # 这个是某个失败的记录重试
        self.name_record_mapper = {}  # 做个映射，方便后面处理
        self.inventory_account_mapper = {}
        self.account_locks = {}
        self.found_account_ids = set()
        self._accounts_by_asset_id: dict[str, list[Account]] | None = None
        self._excluded_by_asset_id: dict[str, list[Account]] = {}

    @staticmethod
    def generate_playbook(method: dict, sub_playbook_dir: str | os.PathLike[str]) -> str | None:
        playbook = AccountBasePlaybookManager.generate_playbook(method, sub_playbook_dir)
        if playbook and DirectoryTypes.WINDOWS_AD in method.get('type', ()):
            # Ansible discovers playbook-local strategies on both native and SSH executors.
            shutil.copytree(
                Path(__file__).with_name('strategy_plugins'),
                Path(playbook).parent / 'strategy_plugins',
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns('__pycache__', '*.pyc'),
            )
        return playbook

    @staticmethod
    def get_record_result_counts(records):
        success = failed = unverified = 0
        for record in records:
            if record.status == ChangeSecretRecordStatusChoice.success.value:
                success += 1
            elif record.status == ChangeSecretRecordStatusChoice.unverified.value:
                unverified += 1
            else:
                failed += 1
        return success, failed, unverified

    def on_runner_failed(self, runner, error, **kwargs):
        not_started = isinstance(error, AnsibleDockerImageNotFound)
        self._remote_change_not_started = not_started
        if not_started and (self.execution.snapshot or {}).get('credential_rotation_id'):
            self.summary['rotation_no_remote_change'] = True
        try:
            return super().on_runner_failed(runner, error, **kwargs)
        finally:
            self._remote_change_not_started = False

    def get_host_success_log(self, host):
        return None, None

    def print_final_host_result(self, host, record):
        host = self.get_host_display_label(host)
        if (
                record
                and record.status
                == ChangeSecretRecordStatusChoice.unverified.value
        ):
            self.print_log(_(
                "△ %(host)s: operation completed; verification pending"
            ) % {'host': host}, 'progress')
            return

        if str(self.method_type()) == 'change_secret':
            result = _("secret changed and verified")
        else:
            result = _("account pushed and verified")
        self.print_log(_("✓ %(host)s: %(result)s") % {
            'host': host,
            'result': result,
        }, 'success')

    def gen_account_inventory(self, account, asset, h, path_dir):
        raise NotImplementedError

    def get_ssh_params(
        self, secret: str, secret_type: str, legacy_comment: str | None = None,
    ) -> dict[str, str]:
        kwargs = {}
        if secret_type != SecretType.SSH_KEY:
            return kwargs
        kwargs['strategy'] = self.ssh_key_change_strategy
        kwargs['exclusive'] = 'yes' if kwargs['strategy'] == SSHKeyStrategy.set else 'no'

        if kwargs['strategy'] == SSHKeyStrategy.set_jms:
            comments = [secret.split()[2]]
            if legacy_comment:
                comments.append(legacy_comment)
            pattern = '|'.join(re.escape(comment) for comment in comments)
            kwargs['regexp'] = rf'^\S+\s+\S+\s+(?:{pattern})\s*$'
        return kwargs

    def get_secret(self, account):
        if self.secret_strategy == SecretStrategy.custom:
            new_secret = self.execution.snapshot.get('secret')
        else:
            generator = SecretGenerator(
                self.secret_strategy, self.secret_type,
                self.execution.snapshot.get('password_rules')
            )
            new_secret = generator.get_secret()
        return new_secret

    def load_accounts_by_asset(self) -> None:
        if self._accounts_by_asset_id is not None:
            return

        accounts = Account.objects.filter(
            id__in=self.account_ids,
        ).exclude(secret_type=SecretType.SSH_CERTIFICATE)
        # Permission to rotate credentials must not prevent account provisioning.
        if self.method_type() == AutomationTypes.change_secret:
            accounts = ChangeSecretAutomation.eligible_accounts(accounts)
        else:
            accounts = PushAccountAutomation.eligible_accounts(accounts)

        if self.secret_type:
            accounts = accounts.filter(secret_type=self.secret_type)

        # Account automation can target a large node. Loading the eligible
        # accounts once avoids issuing the complete account-id IN query again
        # for every asset while inventories are prepared.
        self._accounts_by_asset_id = self.index_accounts_by_execution_asset(accounts)
        eligible_ids = {
            str(account.id) for group in self._accounts_by_asset_id.values() for account in group
        }
        excluded_ids = set(map(str, self.account_ids)) - eligible_ids
        if not excluded_ids:
            return
        # Read only the fields needed to explain exclusions, never their credentials.
        self._excluded_by_asset_id = self.index_accounts_by_execution_asset(
            Account.objects.filter(id__in=excluded_ids).only(
                'id', 'asset_id', 'username', 'secret_type', 'secret_reset', 'privileged'
            ),
            include_related=False,
        )

    def get_skip_reason(self, target: Account) -> str:
        if target.secret_type == SecretType.SSH_CERTIFICATE:
            return str(_('This task does not support SSH certificates.'))
        if self.secret_type and target.secret_type != self.secret_type:
            labels = dict(SecretType.choices)
            return _('Credential type mismatch: account uses %(actual)s, task requires %(expected)s.') % {
                'actual': labels.get(target.secret_type, target.secret_type),
                'expected': labels.get(self.secret_type, self.secret_type),
            }
        if self.method_type() == AutomationTypes.change_secret and not target.secret_reset:
            return str(_('Secret reset is disabled for this account.'))
        if settings.CHANGE_AUTH_PLAN_SECURE_MODE_ENABLED:
            if target.privileged:
                return str(_('Secure mode excludes privileged accounts.'))
            if target.username.casefold() in ('root', 'administrator'):
                return str(_('Secure mode excludes root and administrator accounts.'))
        return str(_('Account not found, inactive, or not eligible for this task'))

    def record_account_skip(self, asset: Asset, target: Account, reason: str) -> None:
        self.summary['skipped_accounts'] += 1
        self.result['skipped_accounts'].append({
            **self.get_asset_result_metadata(asset),
            'asset': str(asset),
            'account_id': str(target.id),
            'username': target.username,
            'reason': reason,
        })
        self.print_log(_('○ %(asset)s / %(username)s: skipped (%(reason)s)') % {
            'asset': self.format_asset_label(asset),
            'username': target.username,
            'reason': reason,
        }, 'progress')

    def get_accounts(self, asset: Asset, privilege_account: Account | None, error: str = '') -> list[Account]:
        self.load_accounts_by_asset()
        asset_id = str(asset.id)
        excluded = self._excluded_by_asset_id.get(asset_id, [])
        for target in excluded:
            self.record_account_skip(asset, target, self.get_skip_reason(target))

        eligible = (self._accounts_by_asset_id or {}).get(asset_id, [])
        accounts = []
        for account in eligible:
            if error:
                reason = error
            elif not privilege_account:
                reason = str(_('No privileged account'))
            elif settings.CHANGE_AUTH_PLAN_SECURE_MODE_ENABLED and account.username == privilege_account.username:
                reason = str(_('Secure mode excludes the account used to run this task.'))
            elif asset.type == HostTypes.WINDOWS and account.secret_type != SecretType.PASSWORD:
                reason = str(_('Only password accounts are supported on Windows.'))
            else:
                accounts.append(account)
                continue
            self.record_account_skip(asset, account, reason)

        if not eligible and not excluded and not error:
            reason = str(_('No account on this asset matched the task’s account selection and credential type.'))
            self.result['skipped_assets'].append({
                **self.get_asset_result_metadata(asset),
                'asset': str(asset),
                'reason': reason,
            })
            self.print_log(_('○ %(asset)s: skipped (%(reason)s)') % {
                'asset': self.format_asset_label(asset), 'reason': reason,
            }, 'progress')
        return accounts

    def handle_ssh_secret(self, secret_type, new_secret, path_dir):
        private_key_path = None
        if secret_type == SecretType.SSH_KEY:
            private_key_path = self.generate_private_key_path(new_secret, path_dir)
            new_secret = self.generate_public_key(new_secret)
        return new_secret, private_key_path

    def gen_inventory(
        self, h: dict, account: Account, new_secret: str,
        private_key_path: str | None, asset: Asset, path_dir: str,
    ) -> dict:
        secret_type = account.secret_type
        legacy_comment = None
        if secret_type == SecretType.SSH_KEY:
            key_type, key_data, legacy_comment = new_secret.split()
            # Prefer the public deployment address over a container hostname.
            hostname = urlsplit(settings.SITE_URL).hostname
            if not hostname or hostname in {'localhost', '127.0.0.1', '::1'}:
                hostname = legacy_comment.partition('@')[2]
            comment = f'{quote(account.username, safe="")}@{hostname}'
            new_secret = f'{key_type} {key_data} {comment}'
        h['ssh_params'].update(self.get_ssh_params(new_secret, secret_type, legacy_comment))
        h['account'] = {
            'name': escape_jinja2_syntax(account.name),
            'username': escape_jinja2_syntax(account.username),
            'full_username': escape_jinja2_syntax(account.full_username),
            'secret_type': secret_type,
            'secret': escape_jinja2_syntax(new_secret),
            'private_key_path': private_key_path,
            'become': account.get_ansible_become_auth(path_dir=path_dir),
        }
        if asset.platform.type == 'oracle':
            use_sysdba = (
                account.privileged and
                h['jms_asset'].get('oracle_sysdba', False)
            )
            h['account']['mode'] = 'sysdba' if use_sysdba else None
        return h

    def host_callback(
        self, host: dict, asset: Asset | None = None, account: Account | None = None,
        automation: PlatformAutomation | None = None, path_dir: str | None = None, **kwargs: Any,
    ) -> dict | list[dict]:
        host = super().host_callback(
            host, asset=asset, account=account, automation=automation,
            path_dir=path_dir, **kwargs
        )
        if asset is None:
            return host
        if not host.get('error') and asset.type == HostTypes.WINDOWS and self.secret_type == SecretType.SSH_KEY:
            host['error'] = _("Windows does not support SSH key authentication")
        error = self.get_user_error_message(host['error']) if host.get('error') else ''
        accounts = self.get_accounts(asset, account, error)
        if host.get('error'):
            return host

        inventory_hosts = []
        host['ssh_params'] = {}
        for account in accounts:
            h = deepcopy(host)
            h['name'] += '(' + neutralize_jinja2_syntax(account.username) + ')'  # To distinguish different accounts
            h['account'] = {
                'username': escape_jinja2_syntax(account.username),
                'full_username': escape_jinja2_syntax(account.full_username),
            }
            try:
                if not self.acquire_account_lock(account.id):
                    self.record_account_skip(asset, account, str(_(
                        'The account is being processed by another task; try again later'
                    )))
                    continue
                h, record = self.gen_account_inventory(account, asset, h, path_dir)
                h['check_conn_after_change'] = record.execution.snapshot.get('check_conn_after_change', True)
                account_secret_task_status.set_status(
                    account.id,
                    ChangeSecretAccountStatus.PROCESSING,
                    timeout=self.get_account_lock_expire(),
                    metadata={'execution_id': str(self.execution.id)}
                )
            except Exception as e:
                h['error'] = str(e)
                self.clear_account_queue_status(account.id)

            self.inventory_account_mapper[h['name']] = account
            self.found_account_ids.add(str(account.id))
            inventory_hosts.append(h)

        return inventory_hosts

    def get_runners(self) -> list[tuple[SuperPlaybookRunner, dict]]:
        runners = super().get_runners()
        # A directory account may still be running on another asset.
        skipped_ids = {item['account_id'] for item in self.result.get('skipped_accounts', [])}
        skipped_only = skipped_ids - self.found_account_ids
        # Preserve the task outcome for requested accounts that never ran.
        if skipped_only and self.status == Status.success:
            self.status = Status.failed
        for account_id in skipped_only:
            self.clear_account_queue_status(account_id)
        missing_account_ids = (
            set(map(str, self.account_ids)) - self.found_account_ids - skipped_ids
        )
        if not missing_account_ids:
            return runners

        # Some assets never reach the inventory callback (e.g. automation disabled).
        missing_accounts = {
            str(account.id): account
            for account in Account.objects.filter(
                id__in=missing_account_ids
            ).select_related('asset').only(
                'id', 'username', 'asset__name', 'asset__address'
            )
        }
        for account_id in sorted(missing_account_ids):
            self.clear_account_queue_status(account_id)
            account = missing_accounts.get(account_id)
            username = account.username if account else ''
            account_label = username or str(_(
                'Unable to resolve username (account ID: %(account_id)s)'
            ) % {'account_id': account_id})
            host_label = account_label
            if account:
                host_label = (
                    f'{self.format_asset_label(account.asset)} / {account_label}'
                )
            if username:
                host_label += f' (ID: {account_id})'
            error = str(_('The asset was not prepared for this task. Check the asset and platform automation settings.'))
            if not account:
                error = str(_('Account not found'))
            self.summary['fail_accounts'] += 1
            self.result['fail_accounts'].append({
                **self.get_asset_result_metadata(account.asset if account else None),
                'asset': str(account.asset) if account else '',
                'username': account_label,
                'account_id': account_id,
                'error': error,
            })
            self.print_inventory_host_error(host_label, error)
        return runners

    def print_summary(self) -> None:
        records = {str(record.id): record for record in self.name_record_mapper.values()}
        success, failed, unverified = self.get_record_result_counts(records.values())
        # Inventory errors can occur before a record is created.
        failed = max(failed, self.summary.get('fail_accounts', 0))
        skipped = self.summary.get('skipped_accounts', 0)
        self.print_result_summary(
            success, failed, unverified, total=success + failed + unverified + skipped,
            include_unverified=True, skipped=skipped,
        )

    @staticmethod
    def save_record(record):
        record.save(update_fields=['error', 'status', 'date_finished'])

    @staticmethod
    def get_account_lock_expire():
        total_timeout = int(
            getattr(settings, 'ANSIBLE_AUTOMATION_TOTAL_TIMEOUT', 21600)
            or 0
        )
        return max(total_timeout + 600, 3600) if total_timeout else 86400

    @transaction.atomic
    def acquire_account_lock(self, account_id):
        from accounts.models import ApplicationCredential
        from django.db.models import Q
        credentials = ApplicationCredential.objects.select_for_update().filter(
            Q(account_id=account_id) | Q(alternate_account_id=account_id),
            mode=ApplicationCredential.Mode.alternating_rotation,
        ).order_by('key')
        for credential in credentials:
            if credential.status == credential.Status.idle:
                continue
            rotation = credential.rotation_records.first()
            change_account_id = rotation.change_account_id if rotation else None
            if (change_account_id != account_id
                    and str(change_account_id) != str(account_id)) or (
                credential.change_execution_id != self.execution.id
            ):
                raise ValueError(_('This account belongs to an active credential policy rotation.'))
        account_id = str(account_id)
        if account_id in self.account_locks:
            return True

        lock = cache.lock(
            f'account-change-secret:{account_id}',
            expire=self.get_account_lock_expire(),
            id=str(self.execution.id),
            auto_renewal=False,
        )
        acquired = lock.acquire(blocking=False)
        if acquired:
            self.account_locks[account_id] = lock
        return acquired

    def release_account_lock(self, account_id):
        lock = self.account_locks.pop(str(account_id), None)
        if not lock:
            return
        try:
            lock.release()
        except Exception:
            logger.exception(
                'Release account change-secret lock failed: account=%s',
                account_id,
            )

    def release_all_account_locks(self):
        for account_id in list(self.account_locks):
            self.release_account_lock(account_id)

    def clear_account_queue_status(self, account_id):
        try:
            metadata = account_secret_task_status.get(account_id) or {}
            owner = str(metadata.get('execution_id') or '')
            if not owner or owner == str(self.execution.id):
                account_secret_task_status.clear(account_id)
        finally:
            self.release_account_lock(account_id)

    @staticmethod
    def get_inconclusive_probe(result):
        result = result or {}
        # BaseManager._on_host_success passes the current host's `ok` task
        # mapping, while some direct callers may pass the full host result.
        # Support both shapes so delegated ssh_ping results are not missed.
        ok_results = result.get('ok')
        if ok_results is None:
            ok_results = result
        for task_result in ok_results.values():
            probe_result = task_result.get('res', {})
            fact_probe = (
                probe_result.get('ansible_facts', {})
                .get('jms_credential_probe')
            )
            if fact_probe:
                probe_result = fact_probe
            if probe_result.get('auth_status') == 'unknown':
                return probe_result
        return None

    @staticmethod
    def should_sync_candidate(inconclusive_probe):
        if inconclusive_probe is None:
            return True

        # A connectivity probe can be inconclusive even after the change
        # module has authoritatively completed the remote update. This is
        # common for Windows AD accounts that may change their password but
        # are not allowed to log in through WinRM or RDP. Keep the verification
        # status as unverified, but synchronize the candidate so JumpServer
        # does not retain the now-stale old secret. Require an explicit probe
        # opt-in so other automation types retain the conservative default.
        return (
            inconclusive_probe.get('change_succeeded') is True
            and inconclusive_probe.get('sync_candidate') is True
        )

    def move_account_result(self, source_key, target_key, item):
        if source_key == target_key:
            return
        self.summary[source_key] = max(
            0, self.summary[source_key] - 1
        )
        try:
            self.result[source_key].remove(item)
        except ValueError:
            pass
        self.summary[target_key] += 1
        self.result[target_key].append(item)

    def persist_record_fallback(self, record):
        record.__class__.objects.filter(id=record.id).update(
            status=record.status,
            error=record.error,
            date_finished=record.date_finished,
        )

    def should_update_account_on_success(self, result):
        return True

    def on_host_success(self, host: str, result: dict) -> None:
        record = self.name_record_mapper.get(host)
        if not record:
            return
        inconclusive_probe = self.get_inconclusive_probe(result)
        if inconclusive_probe:
            record.status = ChangeSecretRecordStatusChoice.unverified.value
            reason_code = inconclusive_probe.get('reason_code', 'PROBE_ERROR')
            if reason_code == 'WINDOWS_PASSWORD_EXPIRATION_UNCONFIRMED':
                record.error = _(
                    'The password was verified, but the password expiration setting could not be confirmed.'
                )
            else:
                record.error = _(
                    'The remote secret may have changed, but the independent '
                    'credential verification was inconclusive: %(code)s'
                ) % {'code': reason_code}
        else:
            record.status = ChangeSecretRecordStatusChoice.success.value
            record.error = ''
        record.date_finished = timezone.now()

        account = record.account
        if not account:
            result_key = (
                'unverified_accounts'
                if inconclusive_probe
                else 'ok_accounts'
            )
            self.summary[result_key] += 1
            self.result[result_key].append({
                **self.get_asset_result_metadata(record.asset),
                "asset": str(record.asset),
                "username": record.comment or '',
            })
            super().on_host_success(host, result)
            try:
                self.save_record(record)
            except Exception:
                self.status = Status.error
                logger.exception(
                    'Save account result without local account failed: '
                    'record=%s host=%s',
                    getattr(record, 'id', None), host,
                )
                record.status = ChangeSecretRecordStatusChoice.unverified.value
            self.print_final_host_result(host, record)
            inventory_account = self.inventory_account_mapper.get(host)
            if inventory_account:
                self.clear_account_queue_status(inventory_account.id)
            return

        update_fields = ['date_updated', 'date_change_secret', 'change_secret_status']
        should_sync_candidate = self.should_sync_candidate(
            inconclusive_probe
        )
        if (
            hasattr(record, 'new_secret') and should_sync_candidate
            and (not account.follows_template or str(self.method_type()) == 'change_secret')
        ):
            if account.follows_template:
                # Detach together with the confirmed new credential. Failed or
                # unconfirmed changes must keep using the template credential.
                account.follow_template = False
                update_fields.append('follow_template')
            account.secret = record.new_secret
            update_fields.insert(0, 'secret')
        account.date_updated = timezone.now()
        account.date_change_secret = timezone.now()
        account.change_secret_status = record.status

        result_key = (
            'unverified_accounts'
            if inconclusive_probe
            else 'ok_accounts'
        )
        result_item = {
            **self.get_asset_result_metadata(account.asset),
            "asset": str(account.asset),
            "username": account.username,
        }
        self.summary[result_key] += 1
        self.result[result_key].append(result_item)
        super().on_host_success(host, result)

        with safe_atomic_db_connection():
            try:
                with transaction.atomic():
                    if self.should_update_account_on_success(result):
                        account.save(update_fields=update_fields)
                    self.save_record(record)
            except Exception as error:
                logger.exception(
                    'Save account success result failed: account=%s, record=%s, host=%s',
                    account.id, getattr(record, 'id', None), host
                )
                self.status = Status.error
                record.status = (
                    ChangeSecretRecordStatusChoice.unverified.value
                )
                record.error = _(
                    'The remote operation completed, but saving the local '
                    'account result failed: %(error)s'
                ) % {'error': str(error)}
                record.date_finished = timezone.now()
                account.change_secret_status = record.status
                target_key = 'unverified_accounts'
                self.move_account_result(
                    result_key, target_key, result_item
                )
                try:
                    self.persist_record_fallback(record)
                except Exception:
                    logger.exception(
                        'Fallback save account result failed: record=%s',
                        getattr(record, 'id', None),
                    )
            finally:
                self.clear_account_queue_status(account.id)
        self.print_final_host_result(host, record)

    def finalize_incomplete_record(self, record, error):
        if record.status != ChangeSecretRecordStatusChoice.pending.value:
            return

        status = ChangeSecretRecordStatusChoice.unverified.value
        record.status = status
        record.error = str(error)
        record.date_finished = timezone.now()

        account = record.account
        result_key = 'unverified_accounts'
        self.summary[result_key] += 1
        self.result[result_key].append(
            {
                **self.get_asset_result_metadata(record.asset),
                "asset": str(record.asset),
                "username": account.username if account else '',
            }
        )

        with safe_atomic_db_connection():
            try:
                with transaction.atomic():
                    self.save_record(record)
                    if account:
                        # QuerySet.update avoids Account.save and its remote
                        # vault write while keeping the account-level status
                        # consistent with the record.
                        Account.objects.filter(id=account.id).update(
                            change_secret_status=status
                        )
            except Exception:
                self.status = Status.error
                logger.exception(
                    'Save incomplete account result failed: record=%s',
                    getattr(record, 'id', None),
                )
                try:
                    self.persist_record_fallback(record)
                except Exception:
                    logger.exception(
                        'Fallback save incomplete account result failed: record=%s',
                        getattr(record, 'id', None),
                    )
            finally:
                if account:
                    self.clear_account_queue_status(account.id)

    def on_host_incomplete(self, host, error):
        record = self.name_record_mapper.get(host)
        if not record:
            return super().on_host_incomplete(host, error)
        if getattr(self, '_remote_change_not_started', False):
            return self.on_host_error(host, error, {})
        self.finalize_incomplete_record(record, error)

    def on_inventory_host_error(self, host, error):
        if host in self.name_record_mapper:
            return self.on_host_error(host, error, {})
        account = self.inventory_account_mapper.get(host)
        if account:
            self.summary['fail_accounts'] += 1
            self.result['fail_accounts'].append({
                **self.get_asset_result_metadata(account.asset),
                'asset': str(account.asset),
                'username': account.username,
                'error': str(error),
            })
            self.clear_account_queue_status(account.id)
            label = self._inventory_host_labels.get(host, host)
            self.print_inventory_host_error(label, error)
            return
        return super().on_inventory_host_error(host, error)

    def finalize_pending_records(self):
        seen = set()
        pending_records = []
        for record in self.name_record_mapper.values():
            record_id = str(record.id)
            if record_id in seen:
                continue
            seen.add(record_id)
            if record.status == ChangeSecretRecordStatusChoice.pending.value:
                pending_records.append(record)

        if not pending_records:
            return

        if self.status not in (Status.canceled, Status.error):
            self.status = Status.failed
        error = (
            self.interruption_reason
            or str(_("Task ended before the account received a final result"))
        )
        date_finished = timezone.now()
        grouped_records = {}
        for record in pending_records:
            status = ChangeSecretRecordStatusChoice.unverified.value
            group_key = (record.__class__, status)
            grouped_records.setdefault(group_key, []).append(record)

            record.status = status
            record.error = error
            record.date_finished = date_finished

            result_key = 'unverified_accounts'
            self.summary[result_key] += 1
            self.result[result_key].append(
                {
                    **self.get_asset_result_metadata(record.asset),
                    "asset": str(record.asset),
                    "username": (
                        record.account.username if record.account else ''
                    ),
                }
            )
            if record.account_id:
                self.clear_account_queue_status(record.account_id)

        # Records for batches that never started can be finalized in bulk.
        # Avoid saving every Account here: Account.save triggers an external
        # vault write, which would make canceling a 2,000-account task slow.
        account_ids = [
            record.account_id
            for record in pending_records
            if record.account_id
        ]
        Account.objects.filter(id__in=account_ids).update(
            change_secret_status=(
                ChangeSecretRecordStatusChoice.unverified.value
            )
        )
        for (model, status), records in grouped_records.items():
            record_ids = [record.id for record in records]
            model.objects.filter(
                id__in=record_ids,
                status=ChangeSecretRecordStatusChoice.pending.value,
            ).update(
                status=status,
                error=error,
                date_finished=date_finished,
            )

    def post_run(self):
        try:
            self.finalize_pending_records()
        except Exception:
            logger.exception(
                'Finalize pending account records failed: execution=%s',
                self.execution.id,
            )
            if self.status != Status.canceled:
                self.status = Status.error
        finally:
            try:
                super().post_run()
            finally:
                self.release_all_account_locks()

    def on_host_error(self, host, error, result):
        record = self.name_record_mapper.get(host)
        if not record:
            return
        if (self.execution.snapshot or {}).get('credential_rotation_id'):
            task = str(error or '').splitlines()[0].split(': ', 1)[0].strip().lower()
            if any(keyword in task for keyword in (
                    'check if ', 'whether the user exists', 'passwd lookup',
            )):
                self.summary['rotation_no_remote_change'] = True
        record.status = ChangeSecretRecordStatusChoice.failed.value
        record.date_finished = timezone.now()
        record.error = error
        account = record.account
        if not account:
            self.summary['fail_accounts'] += 1
            self.result['fail_accounts'].append({
                **self.get_asset_result_metadata(record.asset),
                "asset": str(record.asset),
                "username": record.comment or '',
                "error": str(error),
            })
            super().on_host_error(host, error, result)
            try:
                self.save_record(record)
            except Exception:
                self.status = Status.error
                logger.exception(
                    'Save failed account result without local account failed: '
                    'record=%s host=%s',
                    getattr(record, 'id', None), host,
                )
            inventory_account = self.inventory_account_mapper.get(host)
            if inventory_account:
                self.clear_account_queue_status(inventory_account.id)
            return
        account.date_updated = timezone.now()
        account.date_change_secret = timezone.now()
        account.change_secret_status = ChangeSecretRecordStatusChoice.failed

        self.summary['fail_accounts'] += 1
        self.result['fail_accounts'].append(
            {
                **self.get_asset_result_metadata(record.asset),
                "asset": str(record.asset),
                "username": record.account.username,
                "error": str(error),
            }
        )
        super().on_host_error(host, error, result)

        with safe_atomic_db_connection():
            try:
                with transaction.atomic():
                    account.save(
                        update_fields=[
                            'change_secret_status',
                            'date_change_secret',
                            'date_updated',
                        ]
                    )
                    self.save_record(record)
            except Exception:
                self.status = Status.error
                logger.exception(
                    'Save account failure result failed: account=%s, record=%s, host=%s',
                    account.id, getattr(record, 'id', None), host,
                )
                try:
                    self.persist_record_fallback(record)
                except Exception:
                    logger.exception(
                        'Fallback save account failure result failed: record=%s',
                        getattr(record, 'id', None),
                    )
            finally:
                self.clear_account_queue_status(account.id)
