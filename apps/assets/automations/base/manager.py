import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from collections import defaultdict
from collections.abc import Callable
from contextlib import closing
from socket import gethostname
from typing import Any, TYPE_CHECKING

import yaml
from celery import current_task
from celery.worker import state as celery_worker_state
from django.conf import settings
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import gettext as _, gettext_noop

from assets.automations.methods import automation_params_serializer, validate_automation_choices
from common.const import Status
from common.db.utils import safe_atomic_db_connection
from common.tasks import deliver_mail, get_email_connection
from common.utils import get_logger, lazyproperty, is_openssh_format_key, ssh_pubkey_gen
from ops.ansible import JMSInventory, DefaultCallback, SuperPlaybookRunner, escape_jinja2_syntax
from ops.ansible.interface import interface
from ops.celery.decorator import cancellable_task
from users.utils import activate_user_language

if TYPE_CHECKING:
    from assets.models import PlatformAutomation
    from assets.models.automations import AutomationExecution
    from ops.ansible.runner import AdHocRunner, PlaybookRunner, UploadFileRunner
    from users.models import User

logger = get_logger(__name__)

BULK_SIZE = 80
RUNTIME_DIR_UNSAFE_CHARS = re.compile(r'[\s/\\:<>|"?*\x00-\x1f]+')
AUTOMATION_LOG_COLORS = {
    'info': '\033[36m',
    'progress': '\033[33m',
    'success': '\033[32m',
    'error': '\033[31m',
}
AUTOMATION_LOG_COLOR_RESET = '\033[0m'
ANSI_ESCAPE_PATTERN = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
AUTHENTICATION_ERRORS = (
    'authentication failed', 'invalid/incorrect password', 'credentials rejected', 'logon failure',
    'permission denied (publickey', 'permission denied (password', 'permission denied (keyboard-interactive',
)


def safe_runtime_dir_name(name):
    dir_name = RUNTIME_DIR_UNSAFE_CHARS.sub('_', str(name or '')).strip('_')
    return dir_name or 'automation'


def print_automation_log(message, level='info'):
    color = AUTOMATION_LOG_COLORS.get(level, AUTOMATION_LOG_COLORS['info'])
    print(f'{color}{message}{AUTOMATION_LOG_COLOR_RESET}')


class SSHTunnelManager:
    def __init__(self, *args, **kwargs):
        self.gateway_servers = dict()
        self.gateway_errors = dict()

    @staticmethod
    def file_to_json(path):
        with open(path, "r") as f:
            d = json.load(f)
        return d

    @staticmethod
    def json_to_file(path, data):
        with open(path, "w") as f:
            json.dump(data, f, indent=4, sort_keys=True)

    def local_gateway_prepare(
        self, runner: 'AdHocRunner | PlaybookRunner | UploadFileRunner',
        cancel_callback: Callable[[], bool] | None = None,
    ) -> bool:
        info = self.file_to_json(runner.inventory)
        servers, not_valid = [], []
        servers_by_target = {}
        failed_targets = set()
        failed_target_errors = {}
        host_errors = {}
        gateway_proxy_host = None
        for k, host in info["all"]["hosts"].items():
            if cancel_callback and cancel_callback():
                self.gateway_servers[runner.id] = servers
                return False
            jms_asset, jms_gateway = host.get("jms_asset"), host.get("jms_gateway")
            if not jms_gateway:
                continue
            if gateway_proxy_host is None:
                gateway_proxy_host = interface.get_gateway_proxy_host()

            target_key = (
                str(jms_gateway.get("address")),
                str(jms_gateway.get("port")),
                str(jms_gateway.get("username")),
                str(jms_gateway.get("secret") or ""),
                str(jms_gateway.get("private_key_path") or ""),
                str(jms_asset.get("address")),
                str(jms_asset.get("port")),
                gateway_proxy_host,
            )
            if target_key in failed_targets:
                not_valid.append(k)
                host_errors[k] = failed_target_errors[target_key]
                continue

            try:
                server = servers_by_target.get(target_key)
                if server is None:
                    from libs.ansible.modules_utils.ssh_tunnel import TimeoutSSHTunnelForwarder

                    server = TimeoutSSHTunnelForwarder(
                        (jms_gateway["address"], jms_gateway["port"]),
                        ssh_username=jms_gateway["username"],
                        ssh_password=jms_gateway["secret"],
                        ssh_pkey=jms_gateway["private_key_path"],
                        connect_timeout=settings.SSH_GATEWAY_CONNECT_TIMEOUT,
                        remote_bind_address=(jms_asset["address"], jms_asset["port"]),
                        local_bind_address=(
                            '0.0.0.0' if gateway_proxy_host != '127.0.0.1' else '127.0.0.1',
                            0,
                        ),
                    )
                    server.start()
                    servers_by_target[target_key] = server
                    servers.append(server)
            except Exception as e:
                err_msg = "Gateway is not active: %s" % jms_asset.get("name", "")
                failed_targets.add(target_key)
                failed_target_errors[target_key] = f'{err_msg}: {e}'
                host_errors[k] = failed_target_errors[target_key]
                not_valid.append(k)
            else:
                local_bind_port = server.local_bind_port

                host["ansible_host"] = jms_asset["address"] = host["login_host"] = (
                    gateway_proxy_host
                )
                host["ansible_port"] = jms_asset["port"] = host["login_port"] = (
                    local_bind_port
                )

        # 网域不可连接的，就不继续执行此资源的后续任务了
        for a in set(not_valid):
            info["all"]["hosts"].pop(a)
        self.json_to_file(runner.inventory, info)
        self.gateway_servers[runner.id] = servers
        self.gateway_errors[runner.id] = host_errors
        return True

    def get_gateway_errors(self, runner):
        return self.gateway_errors.get(runner.id, {})

    def local_gateway_clean(self, runner):
        servers = self.gateway_servers.pop(runner.id, [])
        self.gateway_errors.pop(runner.id, None)
        for s in servers:
            try:
                s.stop(force=True)
            except Exception:
                pass


class PlaybookCallback(DefaultCallback):
    STAGE_MAPPERS = {
        'ping': (1, gettext_noop("Testing connectivity and credentials")),
        'verify_account': (1, gettext_noop("Verifying account credentials")),
        'gather_facts': (1, gettext_noop("Collecting asset information")),
        'gather_accounts': (1, gettext_noop("Collecting account information")),
    }

    def __init__(self, task_type='', task_id=None):
        super().__init__()
        self.task_type = str(task_type)
        self.announced_hosts = set()
        self.current_stage = 0
        self.ansible_task_id = task_id
        self.ansible_log = None

    def open_ansible_log(self):
        if not self.ansible_log and self.ansible_task_id:
            from ops.ansible.utils import get_ansible_task_log_path
            log_path = get_ansible_task_log_path(self.ansible_task_id)
            self.ansible_log = open(
                log_path, 'a', encoding='utf-8', buffering=1
            )

    def write_ansible_output(self, output):
        if not output:
            return
        self.open_ansible_log()
        if not self.ansible_log:
            return
        output = str(output)
        self.ansible_log.write(output)
        if not output.endswith(('\n', '\r')):
            self.ansible_log.write('\n')
        self.ansible_log.flush()

    def event_handler(self, data, **kwargs):
        self.write_ansible_output(self.format_task_output(data))
        return super().event_handler(data, **kwargs)

    def close(self):
        if self.ansible_log and not self.ansible_log.closed:
            self.ansible_log.close()

    def get_stage(self, task):
        task = str(task or '').lower()
        if self.task_type in ('change_secret', 'push_account'):
            if 'verify' in task or 'verification' in task:
                return 3, _("Verifying the new credentials")
            if (
                    'lookup' in task
                    or 'whether the user exists' in task
                    or task.startswith('check if ')
            ):
                return 1, _("Checking the target account")
            return 2, _("Updating the account credentials")
        if self.task_type == 'remove_account':
            if 'remove account' in task or 'rename user home' in task:
                return 2, _("Removing the account")
            return 1, _("Checking account removal conditions")
        stages = self.STAGE_MAPPERS.get(self.task_type)
        if stages:
            stage, label = stages
            return stage, _(label)
        return 1, _("Executing automation")

    def runner_on_start(
            self, event_data, host=None, task=None, **kwargs
    ):
        super().runner_on_start(
            event_data, host=host, task=task, **kwargs
        )
        stage, stage_label = self.get_stage(task)
        if stage > self.current_stage:
            self.current_stage = stage
            print_automation_log(
                _("Stage: %(stage)s") % {'stage': stage_label},
                'progress',
            )
        if host and host not in self.announced_hosts:
            self.announced_hosts.add(host)
            print_automation_log(
                _("• %(host)s: processing") % {'host': host},
                'progress',
            )

    def playbook_on_stats(self, event_data, **kwargs):
        super().playbook_on_stats(event_data, **kwargs)


class BaseManager:
    def __init__(self, execution):
        self.execution = execution
        self.time_start = time.time()
        self.summary = defaultdict(int)
        self.result = defaultdict(list)
        self.duration = 0
        self.status = Status.success
        self._verification_pending_only = False

    def get_assets_group_by_platform(self):
        return self.execution.all_assets_group_by_platform()

    @staticmethod
    def get_asset_result_metadata(asset):
        """Snapshot asset identity for reports without querying live assets later."""
        return {
            'asset_id': str(asset.id) if asset else '',
            'asset_name': asset.name if asset else '',
            'asset_address': asset.address if asset else '',
        }

    @staticmethod
    def print_log(message, level='info'):
        print_automation_log(message, level)

    def pre_run(self):
        date_start = timezone.now()
        self.execution.date_start = date_start
        self.execution.status = Status.running
        self.execution.save(update_fields=["date_start", "status"])

        automation = self.execution.automation
        if automation:
            automation.last_execution_date = date_start
            automation.save(update_fields=['last_execution_date'])

    def update_execution(self):
        self.duration = round(time.time() - self.time_start, 2)
        self.execution.date_finished = timezone.now()
        self.execution.duration = self.duration
        self.execution.summary = self.summary
        self.execution.result = self.result
        self.execution.status = self.status
        self.execution.save()

    def print_summary(self):
        success = self.summary.get("ok_assets", 0)
        failed = (
            self.summary.get("fail_assets", 0)
            + self.summary.get("error_assets", 0)
        )
        self.print_result_summary(success, failed, total=success + failed)

    def print_result_summary(
            self, success: int = 0, failed: int = 0, unverified: int = 0, total: int | None = None,
            include_unverified: bool = False, skipped: int = 0,
    ) -> None:
        result = [_("Successful: %(count)s") % {'count': success}]
        if include_unverified or unverified:
            result.append(
                _("Needs verification: %(count)s") % {
                    'count': unverified,
                }
            )
        result.append(_("Failed: %(count)s") % {'count': failed})
        if skipped:
            result.append(_("Skipped: %(count)s") % {'count': skipped})
        if total is not None:
            result.append(_("Total: %(count)s") % {'count': total})
        execution_failed = (
            self.status == Status.failed and not self._verification_pending_only
        )
        final_level = (
            'error'
            if failed or self.status == Status.error or execution_failed
            else 'progress'
            if unverified or self.status == Status.canceled
            else 'success'
        )
        self.print_log(_("Task execution completed"), final_level)
        self.print_log(
            _("Result: %(result)s") % {'result': '  |  '.join(result)},
            final_level,
        )
        self.print_log(_("Duration: %(duration)s seconds") % {
            'duration': self.duration,
        }, 'info')

    def get_report_template(self):
        raise NotImplementedError

    def get_report_subject(self) -> str:
        name = self.execution.snapshot.get("name") or getattr(self.execution.automation, "name", "")
        return _("Task: {} finished").format(name)

    def get_report_context(self, *, user: "User | None" = None) -> dict[str, Any]:
        return {
            "execution": self.execution,
            "summary": self.execution.summary,
            "result": self.execution.result
        }

    def send_report_if_need(self) -> None:
        recipients = self.execution.recipients
        if not recipients:
            return

        from premailer import transform

        with closing(get_email_connection()) as connection:
            for user in recipients:
                with activate_user_language(user):
                    report = self.gen_report()
                    report = transform(report, cssutils_logging_level="CRITICAL")
                    subject = self.get_report_subject()
                    sent = deliver_mail(
                        subject, report, [user.email], html_message=report, connection=connection,
                    )
                result = _('Success') if sent else _('Failed')
                self.print_log(f"{_('Send')} {user.email}: {result}", 'success' if sent else 'error')

    def gen_report(self, *, user: "User | None" = None) -> str:
        template_path = self.get_report_template()
        context = self.get_report_context(user=user)
        data = render_to_string(template_path, context)
        return data

    def post_run(self):
        with safe_atomic_db_connection():
            self.update_execution()
            self.print_summary()
            self.send_report_if_need()

    def run(self, *args, **kwargs):
        self.pre_run()
        try:
            self.do_run(*args, **kwargs)
        except Exception as e:
            logging.exception(e)
            self.status = Status.error
            error_text = ANSI_ESCAPE_PATTERN.sub('', str(e)).strip()
            reason = (
                error_text.splitlines()[0]
                if error_text else str(_("Unknown error"))
            )[:240]
            self.print_log(_("Operation failed: %(reason)s") % {
                'reason': reason,
            }, 'error')
        finally:
            self.post_run()

    def do_run(self, *args, **kwargs):
        raise NotImplementedError

    @staticmethod
    def json_dumps(data):
        return json.dumps(data, indent=4, sort_keys=True)


class PlaybookPrepareMixin:
    bulk_size = BULK_SIZE
    ansible_account_policy = "privileged_first"
    ansible_account_prefer = "root,Administrator"

    summary: dict
    result: dict
    params: dict
    execution: "AutomationExecution"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.reload_method_id_meta_mapper()
        # 根据执行方式就行分组, 不同资产的改密、推送等操作可能会使用不同的执行方式
        # 然后根据执行方式分组, 再根据 bulk_size 分组, 生成不同的 playbook
        self.playbooks = []

    def reload_method_id_meta_mapper(self, reload=False):
        from assets.const import AllTypes

        methods = AllTypes.reload_automation_methods() if reload else \
            self.platform_automation_methods
        # example: {'gather_fact_windows': {'id': 'gather_fact_windows', 'name': '', 'method': 'gather_fact', ...} }
        self.method_id_meta_mapper = {
            method["id"]: method
            for method in methods
            if method["method"] == self.__class__.method_type()
        }

    @classmethod
    def method_type(cls):
        raise NotImplementedError

    def get_params(self, automation: 'PlatformAutomation | None', method_type: str) -> dict:
        method_attr = "{}_method".format(method_type)
        method_params = "{}_params".format(method_type)
        method_id = getattr(automation, method_attr)
        automation_params = getattr(automation, method_params)
        method = self.method_id_meta_mapper[method_id]
        serializer = automation_params_serializer(method)

        if serializer is None:
            return {}

        data = self.params.get(method_id)
        if not data:
            data = automation_params.get(method_id, {})
        elif method.get('merge_platform_params') and isinstance(data, dict):
            # A task can override just one option without resetting other platform settings.
            defaults = automation_params.get(method_id)
            if isinstance(defaults, dict):
                data = {**defaults, **data}
        instance = serializer(data)
        validate_automation_choices(instance, data)
        params = instance.data

        # JSON inventory cannot preserve Ansible unsafe wrappers. Escape after
        # serialization so task parameters and platform defaults stay literal.
        return {key: escape_jinja2_syntax(value) for key, value in params.items()}

    @property
    def platform_automation_methods(self):
        from assets.const import AllTypes
        return AllTypes.get_automation_methods()

    def prepare_runtime_dir(self):
        ansible_dir = settings.ANSIBLE_DIR
        task_name = self.execution.snapshot["name"]
        dir_name = "{}_{}".format(safe_runtime_dir_name(task_name), self.execution.id)
        path = os.path.join(
            ansible_dir,
            "automations",
            self.execution.snapshot["type"],
            dir_name,
            timezone.now().strftime("%Y%m%d_%H%M%S"),
        )
        if not os.path.exists(path):
            os.makedirs(path, exist_ok=True, mode=0o700)
        else:
            os.chmod(path, 0o700)
        return path

    def host_callback(self, host: dict, automation: 'PlatformAutomation | None' = None, **kwargs: Any) -> dict:
        self.ensure_unique_inventory_host(host, kwargs.get('asset'))
        host = self.convert_cert_to_file(host, kwargs.get("path_dir"))
        if automation is not None and not host.get("error"):
            try:
                host["params"] = self.get_params(automation, self.method_type())
            except ValidationError as exc:
                host["error"] = exc.messages[0]
        return host

    @staticmethod
    def ensure_unique_inventory_host(host, asset):
        asset_id = getattr(asset, 'id', None)
        name = host.get('name')
        if not (asset_id and name):
            return host
        suffix = f'__{asset_id}'
        if not str(name).endswith(suffix):
            host['name'] = f'{name}{suffix}'
        return host

    @staticmethod
    def write_cert_to_file(filename, content):
        with open(filename, "w") as f:
            f.write(content)
        os.chmod(filename, 0o600)
        return filename

    def convert_cert_to_file(self, host: dict[str, Any], path_dir: str | None) -> dict[str, Any]:
        if not path_dir:
            return host

        asset = host.get("jms_asset", {})
        secret_info = asset.get("secret_info", {})
        cert_fields = ("ca_cert", "client_key", "client_cert")
        filtered = [field for field in cert_fields if secret_info.get(field)]
        if not filtered:
            return host

        # All assets in a batch share path_dir and Ansible reads the files only after inventory generation.
        cert_root = os.path.join(path_dir, "certs")
        os.makedirs(cert_root, mode=0o700, exist_ok=True)
        asset_id = safe_runtime_dir_name(asset.get("id"))
        cert_dir = tempfile.mkdtemp(prefix=f"{asset_id}-", dir=cert_root)

        client_cert = secret_info.get("client_cert")
        client_key = secret_info.get("client_key")
        for field in filtered:
            secret_info[field] = self.write_cert_to_file(os.path.join(cert_dir, field), secret_info[field])

        if client_cert and client_key:
            combined = "{}\n{}".format(
                client_cert.rstrip("\n"),
                client_key.lstrip("\n"),
            )
            secret_info["client_cert_key"] = self.write_cert_to_file(
                os.path.join(cert_dir, "client_cert_key.pem"),
                combined,
            )
        return host

    @staticmethod
    def generate_public_key(private_key):
        return ssh_pubkey_gen(private_key=private_key, hostname=gethostname())

    @staticmethod
    def generate_private_key_path(secret, path_dir):
        key_name = "." + hashlib.md5(secret.encode("utf-8")).hexdigest()
        key_path = os.path.join(path_dir, key_name)

        if not os.path.exists(key_path):
            # https://github.com/ansible/ansible-runner/issues/544
            # ssh requires OpenSSH format keys to have a full ending newline.
            # It does not require this for old-style PEM keys.
            with open(key_path, "w") as f:
                f.write(secret)
                if is_openssh_format_key(secret.encode("utf-8")):
                    f.write("\n")
            os.chmod(key_path, 0o400)
        return key_path

    def generate_inventory(self, platformed_assets, inventory_path, protocol):
        inventory = JMSInventory(
            assets=platformed_assets,
            account_prefer=self.ansible_account_prefer,
            account_policy=self.ansible_account_policy,
            host_callback=self.host_callback,
            exclude_localhost=True,
            task_type=self.__class__.method_type(),
            protocol=protocol,
            account_selector=self.get_inventory_account_selector(),
        )
        inventory.write_to_file(inventory_path)
        inventory_hosts = self.get_inventory_hosts(inventory_path)
        asset_details = self.result.setdefault('asset_details', {})
        for host, detail in {
            **inventory_hosts,
            **inventory.exclude_host_details,
        }.items():
            asset = detail.get('jms_asset') or {}
            if not asset.get('id'):
                continue
            # Keep only display metadata, never credentials from the inventory.
            asset_details[host] = {
                'asset_id': str(asset['id']),
                'asset_name': asset.get('name', ''),
                'asset_address': asset.get('origin_address') or asset.get('address', ''),
            }
        if str(self.method_type()) in ('ping', 'verify_account'):
            from .account_results import account_snapshot
            account_details = self.result.setdefault('account_details', {})
            for host, detail in inventory_hosts.items():
                snapshot = account_snapshot(detail, str(self.method_type()))
                if snapshot:
                    account_details[host] = snapshot
        self._inventory_host_labels = {
            host: self.format_inventory_host_label(host, detail)
            for host, detail in inventory.exclude_host_details.items()
        }
        return dict(inventory.exclude_hosts)

    def get_inventory_account_selector(self):
        return None

    @lazyproperty
    def runtime_dir(self):
        return self.prepare_runtime_dir()

    @staticmethod
    def generate_playbook(method, sub_playbook_dir):
        method_playbook_dir_path = method["dir"]
        sub_playbook_path = os.path.join(sub_playbook_dir, "project", "main.yml")
        shutil.copytree(method_playbook_dir_path, os.path.dirname(sub_playbook_path))
        if not os.path.exists(sub_playbook_path):
            return None

        with open(sub_playbook_path, "r") as f:
            plays = yaml.safe_load(f)
        for play in plays:
            play["hosts"] = "all"

        with open(sub_playbook_path, "w") as f:
            yaml.safe_dump(plays, f)
        return sub_playbook_path

    def check_automation_enabled(self, platform, assets):
        automation = getattr(platform, 'automation', None)
        if not (automation and getattr(automation, 'ansible_enabled', False)):
            self.on_assets_not_ansible_enabled(assets)
            return False

        automation = platform.automation

        method_type = self.__class__.method_type()
        enabled_attr = "{}_enabled".format(method_type)
        method_attr = "{}_method".format(method_type)
        method_enabled = getattr(automation, enabled_attr, False)
        method_id = getattr(automation, method_attr, None)

        if not (method_enabled and method_id):
            self.on_assets_not_method_enabled(assets, method_type)
            return False

        # Platform packages can be uploaded by a web process after this worker
        # has started. Refresh the process-local method cache on a miss so the
        # worker can discover the newly persisted package without a restart.
        if method_id not in self.method_id_meta_mapper:
            self.reload_method_id_meta_mapper(reload=True)
        if method_id not in self.method_id_meta_mapper:
            self.on_assets_method_unavailable(assets, method_id)
            return False
        return True

    def on_assets_not_ansible_enabled(self, assets):
        self.summary["error_assets"] += len(assets)
        self.result["error_assets"].extend([str(asset) for asset in assets])
        for asset in assets:
            self.print_log(_("✗ %(asset)s: automation is not configured for its platform") % {
                'asset': self.format_asset_label(asset),
            }, 'error')

    def on_assets_not_method_enabled(self, assets, method_type):
        self.summary["error_assets"] += len(assets)
        self.result["error_assets"].extend([str(asset) for asset in assets])
        for asset in assets:
            self.print_log(_("✗ %(asset)s: this automation is not enabled") % {
                'asset': self.format_asset_label(asset),
            }, 'error')

    def on_assets_method_unavailable(self, assets, method_id):
        self.summary["error_assets"] += len(assets)
        self.result["error_assets"].extend([str(asset) for asset in assets])
        for asset in assets:
            self.print_log(_(
                "✗ %(asset)s: automation method is unavailable: %(method)s"
            ) % {
                'asset': asset,
                'method': method_id,
            }, 'error')

    def on_playbook_not_found(self, assets):
        self.summary["error_assets"] += len(assets)
        self.result["error_assets"].extend([str(asset) for asset in assets])
        for asset in assets:
            self.print_log(_("✗ %(asset)s: unable to prepare this automation") % {
                'asset': self.format_asset_label(asset),
            }, 'error')


class BasePlaybookManager(PlaybookPrepareMixin, BaseManager):
    bulk_size = BULK_SIZE
    ansible_account_policy = "privileged_first"
    ansible_account_prefer = ""

    def __init__(self, execution):
        super().__init__(execution)
        params = execution.snapshot.get("params", {})
        self.params = params if isinstance(params, dict) else {}
        self.host_success_callbacks = []
        self.interruption_reason = ''
        self.task_timed_out = False
        self._runner_monitor_last_log = {}
        self._runner_host_labels = {}
        self._active_host_labels = {}
        self._inventory_host_labels = {}

    def get_assets_group_by_platform(self):
        groups = super().get_assets_group_by_platform()
        asset_details = self.result.setdefault('asset_details', {})
        for assets in groups.values():
            for asset in assets:
                asset_details[str(asset)] = self.get_asset_result_metadata(asset)
        return groups

    def get_task_display_name(self):
        labels = {
            'ping': _("Test asset connectivity"),
            'gather_facts': _("Gather asset information"),
            'change_secret': _("Change account secret"),
            'push_account': _("Push account"),
            'verify_account': _("Verify account credentials"),
            'gather_accounts': _("Gather accounts"),
            'remove_account': _("Remove account"),
        }
        task_type = str(self.method_type())
        return labels.get(task_type, self.execution.snapshot.get("name", ""))

    def get_target_summary(self):
        count = len(set(map(
            str, self.execution.snapshot.get('assets', [])
        )))
        return _("Targets: %(assets)s asset(s)") % {'assets': count}

    def get_host_success_log(self, host):
        result_labels = {
            'ping': _("connection and authentication succeeded"),
            'gather_facts': _("asset information collected"),
            'verify_account': _("credential verification succeeded"),
            'gather_accounts': _("account information collected"),
            'remove_account': _("account removed"),
        }
        result = result_labels.get(str(self.method_type()), _("completed"))
        return _("✓ %(host)s: %(result)s") % {
            'host': host,
            'result': result,
        }, 'success'

    @staticmethod
    def get_error_step(error):
        first_line = str(error or '').splitlines()[0]
        task = first_line.split(': ', 1)[0].strip().lower()
        step_mappers = (
            (('verify ', 'verification'), _("verifying the new credential")),
            (('check if ', 'whether the user exists', 'passwd lookup'),
             _("checking the target account")),
            (('add ', 'create '), _("creating the target account")),
            (('sudo setting', 'sudo privilege'),
             _("configuring sudo privileges")),
            (('ssh key', 'authorized key'), _("updating the SSH key")),
            (('change ', 'password'), _("changing the target credential")),
            (('save ', 'record '), _("saving the execution result")),
        )
        for keywords, label in step_mappers:
            if any(keyword in task for keyword in keywords):
                return str(label), task
        return str(_("executing the automation step")), task

    @classmethod
    def get_user_error_message(cls, error: object) -> str:
        error = ANSI_ESCAPE_PATTERN.sub('', str(error or '')).strip()
        normalized = error.lower()
        identity = re.search(
            r'([^\s@]+)@([^\s:]+):\s*permission denied',
            error,
            re.IGNORECASE,
        )
        if identity or any(item in normalized for item in AUTHENTICATION_ERRORS):
            step, task = cls.get_error_step(error)
            if 'verify ' in task or 'verification' in task:
                return _(
                    "%(step)s failed: the new credential was rejected; "
                    "the remote credential may already have changed, "
                    "verify it before retrying"
                ) % {'step': step}

            if identity:
                account, target = identity.groups()
                return _(
                    "%(step)s failed: %(target)s rejected the execution "
                    "account %(account)s; the credential change was not "
                    "reached, check the execution credential or reduce "
                    "concurrent connections and retry"
                ) % {
                    'step': step,
                    'target': target,
                    'account': account,
                }
            return _(
                "%(step)s failed: authentication was rejected; check the "
                "execution or target account credential"
            ) % {'step': step}
        connection_error = cls.get_connection_error_message(normalized)
        if connection_error:
            return connection_error
        if any(item in normalized for item in (
                'bad password', 'password quality',
                'password does not meet', 'password is too short',
                'password policy',
        )):
            return _(
                "The target system rejected the new credential because it does not meet the password policy"
            )
        if 'permission denied' in normalized:
            step, __ = cls.get_error_step(error)
            return _(
                "%(step)s failed: the execution account has insufficient permissions on the target system"
            ) % {'step': step}
        if any(item in normalized for item in (
                'account not found', 'user does not exist',
                'not found or inactive',
        )):
            return _("The target account was not found or is inactive")
        if 'already being processed' in normalized:
            return _(
                "The account is being processed by another task; try again later"
            )

        first_line = error.splitlines()[0] if error else str(_("Unknown error"))
        if ': ' in first_line:
            first_line = first_line.split(': ', 1)[1]
        if len(first_line) > 240:
            first_line = first_line[:237] + '...'
        return _("Operation failed: %(reason)s") % {'reason': first_line}

    @staticmethod
    def get_connection_error_message(normalized: str) -> str | None:
        if any(item in normalized for item in (
                'could not resolve hostname', 'name or service not known',
                'temporary failure in name resolution', 'nodename nor servname',
        )):
            return _(
                "Unable to resolve the asset address; check DNS or the asset address"
            )
        if any(item in normalized for item in (
                'host key verification failed',
                'remote host identification has changed',
        )):
            return _(
                "SSH host key verification failed; verify that the asset host key changed as expected"
            )
        # PyMongo includes the server selection timeout alongside the TLS failure.
        if any(item in normalized for item in (
                'certificate_verify_failed', 'certificate verify failed',
                'certificate verification failed', 'sslcertverificationerror',
        )):
            return _(
                "TLS certificate verification failed. Check the CA certificate, "
                "server certificate chain, and hostname."
            )
        if re.search(r'(?<![\w])(?:timed out|timeout)(?![\w])', normalized):
            return _(
                "Connection timed out; check the network, port, or gateway"
            )
        if any(item in normalized for item in (
                'connection refused', 'no route to host',
                'unable to connect', 'unreachable',
        )):
            return _(
                "Unable to connect; check the network, port, and service"
            )
        if any(item in normalized for item in (
                'connection reset', 'connection closed',
                'broken pipe', 'kex_exchange_identification',
        )):
            return _(
                "The SSH connection was interrupted; check connection limits, security policies, or network stability"
            )
        if any(item in normalized for item in (
                'sudo password is required', 'missing sudo password',
                'incorrect sudo password', 'become password',
        )):
            return _(
                "Privilege escalation failed; check the sudo or become configuration of the execution account"
            )
        return None

    @classmethod
    def method_type(cls):
        raise NotImplementedError

    def get_runners_by_platform(self, platform, _assets, _index):
        sub_dir = "{}_{}".format(platform.name, _index)
        playbook_dir = os.path.join(self.runtime_dir, sub_dir)
        inventory_path = os.path.join(self.runtime_dir, sub_dir, "hosts.json")

        method_id = getattr(
            platform.automation,
            "{}_method".format(self.__class__.method_type()),
        )
        method = self.method_id_meta_mapper.get(method_id)

        protocol = method.get("protocol")
        inventory_errors = self.generate_inventory(
            _assets, inventory_path, protocol
        )
        for host, error in inventory_errors.items():
            self.on_inventory_host_error(host, error)
        with open(inventory_path, "r") as f:
            inventory_data = json.load(f)
            if not inventory_data["all"].get("hosts"):
                return None, None

        playbook_path = self.generate_playbook(method, playbook_dir)
        if not playbook_path:
            self.on_playbook_not_found(_assets)
            return None, None

        runner = SuperPlaybookRunner(
            inventory_path,
            playbook_path,
            self.runtime_dir,
            callback=PlaybookCallback(
                self.method_type(),
                self.execution.snapshot.get('celery_task_id')
                or self.execution.id,
            ),
        )
        return runner, inventory_path

    def get_runners(self):
        assets_group_by_platform = self.get_assets_group_by_platform()

        runners = []
        available_asset_ids = {
            str(asset.id)
            for assets in assets_group_by_platform.values()
            for asset in assets
        }
        requested_asset_ids = {
            str(asset_id)
            for asset_id in self.execution.snapshot.get("assets", [])
        }
        missing_asset_ids = requested_asset_ids - available_asset_ids
        self.summary["total_assets"] += len(missing_asset_ids)
        for asset_id in sorted(missing_asset_ids):
            self.result.setdefault('asset_details', {})[asset_id] = {
                'asset_id': asset_id,
                'asset_name': '',
                'asset_address': '',
            }
            self.on_inventory_host_error(
                asset_id, _("Asset not found or inactive")
            )

        for platform, assets in assets_group_by_platform.items():
            self.summary["total_assets"] += len(assets)
            if not assets:
                continue

            if not self.check_automation_enabled(platform, assets):
                continue

            # 避免一个任务太大，分批执行
            assets_bulked = [
                assets[i: i + self.bulk_size]
                for i in range(0, len(assets), self.bulk_size)
            ]
            for i, _assets in enumerate(assets_bulked, start=1):
                runner, inventory_path = self.get_runners_by_platform(
                    platform, _assets, i
                )

                if not runner or not inventory_path:
                    continue
                
                runners.append(
                    (
                        runner,
                        {
                            "assets": _assets,
                            "inventory": inventory_path,
                            "platform": platform,
                        },
                    )
                )
        return runners

    def on_host_success(self, host, result):
        self.summary["ok_assets"] += 1
        self.result["ok_assets"].append(host)
        label = self.get_host_display_label(host)
        message, level = self.get_host_success_log(label)
        if message:
            self.print_log(message, level)

        for cb in self.host_success_callbacks:
            cb(host, result)

    def on_host_error(self, host: str, error: object, result: dict | str) -> None:
        self._record_host_error(host, self.get_user_error_message(error), str(error))

    def _record_host_error(self, host: str, message: str, error: str | None = None) -> None:
        self.summary["fail_assets"] += 1
        self.result["fail_assets"].append((host, error if error is not None else message))
        self.print_log(_("✗ %(host)s: %(error)s") % {
            'host': self.get_host_display_label(host),
            'error': message,
        }, 'error')

    def _on_host_success(self, host, result, hosts):
        self.on_host_success(host, result.get("ok", ""))

    def _on_host_error(self, host, result, hosts):
        error = hosts.get(host, "")
        detail = result.get("failures", "") or result.get("dark", "")
        self.on_host_error(host, error, detail)

    def on_host_incomplete(self, host, error):
        self.on_host_error(host, error, {})

    def on_inventory_host_error(self, host, error):
        self.summary["fail_assets"] += 1
        self.result["fail_assets"].append((host, str(error)))
        self.print_inventory_host_error(
            self._inventory_host_labels.get(host, host), error
        )

    def print_inventory_host_error(self, host, error):
        self.print_log(_("✗ %(host)s: unable to prepare (%(error)s)") % {
            'host': host,
            'error': self.get_user_error_message(error),
        }, 'error')

    def post_run(self):
        try:
            has_failed_results = any(
                self.summary.get(key, 0) > 0
                for key in ("fail_assets", "fail_accounts")
            )
            has_unverified_results = self.summary.get("unverified_accounts", 0) > 0
            # Pending verification must still block success, but should not
            # color the summary as an execution failure. Preserve real errors.
            self._verification_pending_only = (
                self.status == Status.success
                and has_unverified_results and not has_failed_results
            )
            if self.status not in (Status.canceled, Status.error) and (
                has_failed_results or has_unverified_results
            ):
                self.status = Status.failed
            super().post_run()
        finally:
            self.delete_runtime_dir()

    def on_runner_success(self, runner: SuperPlaybookRunner, cb: DefaultCallback) -> None:
        if str(self.method_type()) in ('change_secret', 'push_account'):
            self.print_log(_("Stage: Saving execution results"), 'progress')
        summary = cb.summary
        host_results = cb.host_results
        for state, hosts in summary.items():
            # 错误行为为，host 是 dict， ok 时是 list

            if state == "ok":
                handler = self._on_host_success
            elif state == "skipped":
                continue
            else:
                handler = self._on_host_error

            for host in hosts:
                result = host_results.get(host) or {}
                handler(host, result, hosts)

    @staticmethod
    def is_celery_task_revoked():
        try:
            task_id = current_task.request.id
        except Exception:
            return False
        return bool(task_id and task_id in celery_worker_state.revoked)

    @staticmethod
    def get_inventory_hosts(inventory_path):
        try:
            with open(inventory_path, 'r') as inventory_file:
                inventory = json.load(inventory_file)
        except (OSError, ValueError, TypeError):
            return {}
        return inventory.get('all', {}).get('hosts', {})

    @classmethod
    def get_inventory_host_names(cls, inventory_path):
        return list(cls.get_inventory_hosts(inventory_path).keys())

    @staticmethod
    def format_asset_label(asset):
        name = getattr(asset, 'name', None) or str(asset)
        address = getattr(asset, 'address', None)
        if address and str(address) not in str(name):
            return f'{name}[{address}]'
        return str(name)

    @staticmethod
    def format_inventory_host_label(host, detail):
        if not isinstance(detail, dict):
            return str(host)

        asset = detail.get('jms_asset') or {}
        if not isinstance(asset, dict):
            asset = {}
        account = detail.get('account') or detail.get('jms_account') or {}
        if not isinstance(account, dict):
            account = {}

        asset_name = asset.get('name')
        address = asset.get('address') or detail.get('ansible_host')
        username = account.get('username') or account.get('full_username')

        label = str(asset_name or host)
        if address and str(address) not in label:
            label = f'{label}[{address}]'
        if username and (asset_name or str(username) not in label):
            label = f'{label} / {username}'
        return label

    def get_host_display_label(self, host):
        return (
            self._active_host_labels.get(host)
            or self._inventory_host_labels.get(host)
            or str(host)
        )

    def cache_runner_host_labels(self, runner, inventory_path):
        labels = {}
        for host, detail in self.get_inventory_hosts(inventory_path).items():
            labels[host] = self.format_inventory_host_label(
                host, detail
            )
        self._runner_host_labels[str(runner.id)] = labels
        return labels

    @staticmethod
    def format_execution_account_label(username, auth, account=None):
        if not username:
            return ''
        label = str(username)
        if account and 'privileged' in account:
            label = _(
                "%(name)s (username: %(username)s, privileged: %(privileged)s)"
            ) % {
                'name': account.get('name') or username,
                'username': username,
                'privileged': _("Yes") if account['privileged'] else _("No"),
            }
        login = auth.get('ansible_user')
        become = auth.get('ansible_become_user')
        if auth.get('ansible_become') and login and become:
            return _(
                "%(account)s (login: %(login)s, %(method)s → %(become)s)"
            ) % {
                'account': label,
                'login': login,
                'method': auth.get('ansible_become_method') or 'sudo',
                'become': become,
            }
        return label

    def get_execution_account_label(self, detail):
        # `account` is the operation's target; `jms_account` is the account
        # selected to execute it. Only identity fields belong in the log.
        account = detail.get('jms_account') or {}
        username = account.get('username') or detail.get('ansible_user')
        return self.format_execution_account_label(username, detail, account)

    def announce_runner_targets(self, runner, inventory_path):
        labels = self.cache_runner_host_labels(runner, inventory_path)
        self._active_host_labels = labels
        inventory_hosts = self.get_inventory_hosts(inventory_path)
        callback = getattr(runner, 'cb', None)
        announced_hosts = getattr(callback, 'announced_hosts', None)
        if announced_hosts is not None:
            announced_hosts.update(inventory_hosts)

        for host, detail in inventory_hosts.items():
            asset = detail.get('jms_asset') if isinstance(detail, dict) else None
            if not isinstance(asset, dict):
                continue
            account = self.get_execution_account_label(detail)
            if account:
                message = _(
                    "• %(host)s: processing; execution account: %(account)s"
                ) % {'host': labels[host], 'account': account}
            else:
                message = _("• %(host)s: processing") % {'host': labels[host]}
            self.print_log(message, 'progress')
        return labels

    @staticmethod
    def configure_runner_environment(runner):
        task_timeout = int(
            getattr(settings, 'ANSIBLE_AUTOMATION_TASK_TIMEOUT', 300)
            or 0
        )
        if task_timeout > 0:
            runner.envs.setdefault(
                'ANSIBLE_TASK_TIMEOUT', str(task_timeout)
            )

        gateway_timeout = int(
            getattr(settings, 'SSH_GATEWAY_CONNECT_TIMEOUT', 30) or 0
        )
        runner.envs.setdefault(
            'JMS_SSH_GATEWAY_CONNECT_TIMEOUT', str(gateway_timeout)
        )

        remote_client_debug = bool(
            getattr(settings, 'JMS_REMOTE_CLIENT_DEBUG', False)
        )
        runner.envs.setdefault(
            'JMS_REMOTE_CLIENT_DEBUG',
            '1' if remote_client_debug else '0',
        )

    def is_task_deadline_exceeded(self):
        task_timeout = int(
            getattr(settings, 'ANSIBLE_AUTOMATION_TOTAL_TIMEOUT', 21600)
            or 0
        )
        return (
            task_timeout > 0
            and time.time() - self.time_start >= task_timeout
        )

    def mark_task_timed_out(self):
        if self.task_timed_out:
            return
        task_timeout = int(
            getattr(settings, 'ANSIBLE_AUTOMATION_TOTAL_TIMEOUT', 21600)
            or 0
        )
        self.task_timed_out = True
        self.interruption_reason = str(_(
            "Automation task exceeded the maximum runtime of "
            "%(seconds)s seconds"
        )) % {'seconds': task_timeout}
        self.print_log(self.interruption_reason, 'error')

    def get_waiting_host_groups(
            self, runner, minimum_elapsed=0
    ):
        cb = getattr(runner, 'cb', None)
        if not cb or not hasattr(cb, 'get_running_hosts'):
            return {}

        labels = self._runner_host_labels.get(str(runner.id), {})
        groups = defaultdict(list)
        for host, detail in cb.get_running_hosts().items():
            elapsed = detail.get('elapsed', 0)
            if elapsed < minimum_elapsed:
                continue
            task = detail.get('task') or str(_("Unknown task"))
            label = labels.get(host, str(host))
            groups[task].append((label, elapsed))
        return groups

    @staticmethod
    def format_waiting_host_groups(groups, limit=20):
        messages = []
        for task, hosts in groups.items():
            hosts = sorted(hosts, key=lambda item: item[1], reverse=True)
            shown = hosts[:limit]
            host_text = ', '.join(
                f'{host} ({elapsed}s)' for host, elapsed in shown
            )
            hidden = len(hosts) - len(shown)
            if hidden:
                host_text += str(
                    _(" and %(count)s more")
                ) % {'count': hidden}
            messages.append(f'[{task}] {host_text}')
        return '; '.join(messages)

    def record_stalled_hosts(self, groups):
        if not groups:
            return
        tasks = {
            task: [
                {'host': host, 'waiting_seconds': elapsed}
                for host, elapsed in hosts
            ]
            for task, hosts in groups.items()
        }
        self.result['stalled_hosts'].append({
            'batch': self.summary.get('current_batch'),
            'date': timezone.now().isoformat(),
            'tasks': tasks,
        })

    def persist_waiting_progress(self, groups):
        waiting_hosts = []
        waiting_tasks = {}
        for task, hosts in groups.items():
            labels = [host for host, __ in hosts]
            waiting_hosts.extend(labels)
            waiting_tasks[task] = labels
        self.summary['waiting_hosts'] = waiting_hosts
        self.summary['waiting_tasks'] = waiting_tasks
        self.execution.summary = dict(self.summary)
        try:
            with safe_atomic_db_connection():
                self.execution.save(update_fields=['summary'])
        except Exception:
            logger.exception(
                'Save waiting host progress failed: execution=%s',
                self.execution.id,
            )

    def log_waiting_hosts(self, runner):
        interval = int(
            getattr(settings, 'ANSIBLE_STALL_LOG_INTERVAL', 60) or 0
        )
        if interval <= 0:
            return

        groups = self.get_waiting_host_groups(
            runner, minimum_elapsed=interval
        )
        if not groups:
            return

        runner_id = str(runner.id)
        now = time.monotonic()
        last_log = self._runner_monitor_last_log.get(runner_id, 0)
        if now - last_log < interval:
            return
        self._runner_monitor_last_log[runner_id] = now

        detail = self.format_waiting_host_groups(groups)
        count = sum(len(hosts) for hosts in groups.values())
        self.print_log(str(_(
            "Still processing %(count)s target(s): %(detail)s"
        )) % {'count': count, 'detail': detail}, 'progress')
        self.persist_waiting_progress(groups)

    def should_cancel_runner(self, runner):
        if self.is_celery_task_revoked():
            self.interruption_reason = str(_("Task canceled by user"))
            return True
        if self.is_task_deadline_exceeded():
            self.mark_task_timed_out()
            return True
        self.log_waiting_hosts(runner)
        return False

    def get_runner_kwargs(self, kwargs, runner):
        run_kwargs = dict(kwargs)
        run_kwargs["clean_workspace"] = False

        job_timeout = int(
            getattr(settings, 'ANSIBLE_RUNNER_JOB_TIMEOUT', 1800) or 0
        )
        if job_timeout > 0:
            run_kwargs.setdefault('timeout', job_timeout)

        idle_timeout = int(
            getattr(settings, 'ANSIBLE_RUNNER_IDLE_TIMEOUT', 900) or 0
        )
        runner_settings = dict(run_kwargs.get('settings') or {})
        if idle_timeout > 0:
            runner_settings.setdefault('idle_timeout', idle_timeout)
        if runner_settings:
            run_kwargs['settings'] = runner_settings

        # Celery uses a threads pool in JumpServer. Threads cannot be force
        # killed reliably, so let ansible-runner poll the worker revoked set
        # and terminate its subprocess cooperatively.
        run_kwargs.setdefault(
            'cancel_callback',
            lambda: self.should_cancel_runner(runner),
        )
        return run_kwargs

    def save_connectivity_records(self):
        if self.execution.type in ('ping', 'verify_account'):
            from accounts.automations.connectivity import save_connectivity_records
            save_connectivity_records(self.execution)

    def update_execution(self):
        super().update_execution()
        self.save_connectivity_records()

    def update_batch_progress(self, completed, total, current=None):
        self.summary['completed_batches'] = completed
        self.summary['total_batches'] = total
        self.summary.pop('waiting_hosts', None)
        self.summary.pop('waiting_tasks', None)
        if current is not None:
            self.summary['current_batch'] = current
        else:
            self.summary.pop('current_batch', None)

        self.execution.summary = dict(self.summary)
        self.execution.result = dict(self.result)
        try:
            with safe_atomic_db_connection():
                self.execution.save(update_fields=['summary', 'result'])
                self.save_connectivity_records()
        except Exception:
            logger.exception(
                'Save automation batch progress failed: execution=%s',
                self.execution.id,
            )

    def on_runner_incomplete(
            self, runner, error, inventory=None, assets=None, **kwargs
    ):
        self.interruption_reason = str(error)
        hosts = self.get_inventory_host_names(inventory)
        if hosts:
            cb = getattr(runner, 'cb', None)
            failed_hosts = set()
            if cb:
                for result_key in ('failures', 'dark'):
                    for host, tasks in cb.result.get(
                            result_key, {}
                    ).items():
                        failed_hosts.add(host)
                        task_errors = [
                            detail.get('stderr')
                            or (detail.get('res') or {}).get('msg')
                            or str(error)
                            for detail in tasks.values()
                        ]
                        host_error = '; '.join(
                            item for item in task_errors if item
                        ) or str(error)
                        self.on_host_error(
                            host, host_error, tasks
                        )
            for host in hosts:
                if host in failed_hosts:
                    continue
                self.on_host_incomplete(host, error)
        else:
            assets = assets or []
            self.summary["fail_assets"] += len(assets)
            self.result["fail_assets"].extend(
                [(str(asset), str(error)) for asset in assets]
            )

    @staticmethod
    def _is_nonfatal_runner_timeout(error):
        error_text = str(error)
        return (
            "pexpect.exceptions.TIMEOUT" in error_text
        )

    def on_runner_failed(self, runner, e, assets=None, **kwargs):
        assets = assets or []
        if self._is_nonfatal_runner_timeout(e):
            cb = getattr(runner, "cb", None)
            if cb:
                summary = getattr(cb, "summary", None)
                has_host_summary = any(
                    bool((summary or {}).get(key))
                    for key in ("ok", "failures", "dark", "skipped")
                )
                if not has_host_summary and hasattr(cb, "playbook_on_stats"):
                    try:
                        cb.playbook_on_stats({})
                    except Exception as rebuild_err:
                        print("summary rebuild failed: {}".format(rebuild_err))
                with safe_atomic_db_connection():
                    self.on_runner_success(runner, cb)
                print("Runner timeout but playbook exited normally, ignore fail mark")
            return True

        waiting = self.get_waiting_host_groups(runner)
        waiting_detail = self.format_waiting_host_groups(waiting)
        self.record_stalled_hosts(waiting)
        error = str(e)
        if waiting_detail:
            error = '{}; {}: {}'.format(
                error, str(_("Hosts still waiting")), waiting_detail
            )

        self.status = (
            Status.error if self.task_timed_out else Status.failed
        )
        self.on_runner_incomplete(
            runner, error, assets=assets, **kwargs
        )
        self.print_log(
            _("Batch execution failed: %(error)s") % {'error': error},
            'error',
        )
        return False

    def delete_runtime_dir(self):
        if settings.DEBUG_DEV:
            return
        runtime_dir = self.__dict__.get('runtime_dir')
        if runtime_dir:
            shutil.rmtree(runtime_dir, ignore_errors=True)

    @cancellable_task()
    def do_run(self, *args: Any, **kwargs: Any) -> None:
        self.print_log(
            _("Task: %(task)s") % {'task': self.get_task_display_name()},
            'info',
        )
        self.print_log(self.get_target_summary(), 'info')
        self.print_log(_("Stage: Preparing execution"), 'progress')
        runners = self.get_runners()
        if len(runners) > 1:
            self.print_log(
                _("Task will run in %(count)s batches") % {
                    'count': len(runners),
                }, 'progress'
            )
        elif len(runners) == 1:
            self.print_log(_("Targets are ready; starting execution"), 'progress')
        else:
            self.print_log(_("No eligible targets were found"), 'progress')

        total_runners = len(runners)
        if total_runners:
            self.update_batch_progress(0, total_runners, current=1)

        for i, runner_info in enumerate(runners, start=1):
            if self.is_celery_task_revoked():
                self.status = Status.canceled
                self.interruption_reason = str(_("Task canceled by user"))
                break
            if self.is_task_deadline_exceeded():
                self.mark_task_timed_out()
                self.status = Status.error
                break

            if total_runners > 1:
                self.print_log(_("Processing batch %(current)s of %(total)s") % {
                    'current': i,
                    'total': total_runners,
                }, 'progress')

            runner, info = runner_info
            ssh_tunnel = SSHTunnelManager()
            self.announce_runner_targets(runner, info.get('inventory'))
            self.configure_runner_environment(runner)

            platform = info.get('platform')
            platform_name = getattr(platform, 'name', '')
            batch_heading = '\n### Ansible {}/{}'.format(i, total_runners)
            if platform_name:
                batch_heading += ' [{}]'.format(platform_name)
            runner.cb.write_ansible_output(batch_heading + '\n')

            try:
                gateway_ready = ssh_tunnel.local_gateway_prepare(
                    runner,
                    cancel_callback=lambda: self.should_cancel_runner(runner),
                )
                if not gateway_ready:
                    self.status = (
                        Status.error
                        if self.task_timed_out
                        else Status.canceled
                    )
                    break
                for host, error in ssh_tunnel.get_gateway_errors(
                        runner
                ).items():
                    self.on_host_error(host, error, {})
                cb = runner.run(**self.get_runner_kwargs(kwargs, runner))
                runner_interrupted = (
                    not cb.finished
                    or cb.status in (
                        Status.canceled,
                        'timeout',
                        'unknown',
                        'running',
                    )
                )
                if runner_interrupted:
                    reason = (
                        self.interruption_reason
                        or str(_(
                            "Ansible runner stopped before completing "
                            "the batch: %(status)s"
                        )) % {'status': cb.status}
                    )
                    waiting = self.get_waiting_host_groups(runner)
                    waiting_detail = self.format_waiting_host_groups(
                        waiting
                    )
                    self.record_stalled_hosts(waiting)
                    if waiting_detail:
                        reason = '{}; {}: {}'.format(
                            reason,
                            str(_("Hosts still waiting")),
                            waiting_detail,
                        )
                    self.print_log(_("Batch did not complete: %(reason)s") % {
                        'reason': reason,
                    }, 'error')
                    self.on_runner_incomplete(runner, reason, **info)
                    if cb.status == Status.canceled:
                        self.status = (
                            Status.error
                            if self.task_timed_out
                            else Status.canceled
                        )
                        break
                    self.status = Status.failed
                else:
                    with safe_atomic_db_connection():
                        self.on_runner_success(runner, cb)
            except Exception as e:
                self.on_runner_failed(runner, e, **info)
            finally:
                # All outcomes have consumed the events. The prepared runners
                # stay in the batch list, so drop their raw module responses.
                runner.cb.result.clear()
                ssh_tunnel.local_gateway_clean(runner)

            next_batch = i + 1 if i < total_runners else None
            self.update_batch_progress(i, total_runners, current=next_batch)
