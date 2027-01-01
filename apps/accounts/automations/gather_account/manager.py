import re
from collections import defaultdict
from datetime import datetime, timezone as dt_timezone
from itertools import batched
from typing import Any, TYPE_CHECKING

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from accounts.const import AutomationTypes
from accounts.models import GatheredAccount, Account, AccountRisk, RiskChoice
from accounts.utils import is_account_username_valid
from assets.automations.base.manager import AUTHENTICATION_ERRORS, BasePlaybookManager
from assets.automations.base.report import INVENTORY_ASSET_ID
from assets.models import Asset
from common.const import ConfirmOrIgnore, Status
from common.db.utils import safe_atomic_db_connection
from common.utils import get_logger
from notifications.webhooks import triggers
from common.utils.strings import get_text_diff
from orgs.utils import tmp_to_org
from .filter import GatherAccountsFilter
from ..base.manager import AccountBasePlaybookManager

if TYPE_CHECKING:
    from users.models import User

logger = get_logger(__name__)

GATHER_AUTHENTICATION_ERRORS = AUTHENTICATION_ERRORS + (
    'permission denied (', 'access denied for user', 'login failed for user',
    'invalid_credentials', 'ldap bind failed',
)

risk_items = [
    "authorized_keys",
    "sudoers",
    "groups",
]
common_risk_items = [
    "address_last_login",
    "date_last_login",
    "date_password_change",
    "date_password_expired",
    "detail"
]
diff_items = risk_items + common_risk_items


def format_datetime(value: Any) -> Any:
    if isinstance(value, timezone.datetime):
        if timezone.is_aware(value):
            value = timezone.localtime(value)
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return value


def datetime_instant(value: Any) -> Any:
    if isinstance(value, datetime) and timezone.is_aware(value):
        return value.astimezone(dt_timezone.utc)
    return value


def get_items_diff(ori_account, d):
    if hasattr(ori_account, "_diff"):
        return ori_account._diff

    diff = {}
    for item in diff_items:
        get_item_diff(item, ori_account, d, diff)
    ori_account._diff = diff
    return diff


def get_item_diff(item: str, ori_account: Any, d: dict, diff: dict) -> None:
    detail = getattr(ori_account, 'detail', {})
    new_detail = d.get('detail', {})
    ori = getattr(ori_account, item, None) or detail.get(item)
    new = d.get(item, "") or new_detail.get(item)
    if not ori and not new:
        return

    if datetime_instant(new) != datetime_instant(ori):
        diff[item] = get_text_diff(str(format_datetime(ori)), str(format_datetime(new)))


class AnalyseAccountRisk:
    long_time = timezone.timedelta(days=90)
    risk_types = [
        RiskChoice.long_time_no_login,
        RiskChoice.new_found,
        RiskChoice.account_deleted,
        RiskChoice.group_changed,
        RiskChoice.sudo_changed,
        RiskChoice.authorized_keys_changed,
        RiskChoice.password_expired,
        RiskChoice.long_time_password,
    ]
    datetime_check_items = [
        {
            "field": "date_last_login",
            "risk": RiskChoice.long_time_no_login,
            "delta": long_time,
        },
        {
            "field": "date_password_change",
            "risk": RiskChoice.long_time_password,
            "delta": long_time,
        },
        {
            "field": "date_password_expired",
            "risk": RiskChoice.password_expired,
            "delta": timezone.timedelta(seconds=1),
        },
    ]

    def __init__(self, check_risk=True, asset_ids=()):
        self.check_risk = check_risk
        self.now = timezone.now()
        self.risks = {}
        self.pending_creates = {}
        self.pending_updates = {}
        self.pending_delete_ids = set()
        if self.check_risk:
            self.load_risks(asset_ids)

    @staticmethod
    def get_key(asset_id, username, risk):
        return str(asset_id), username, str(risk)

    def load_risks(self, asset_ids):
        risks = AccountRisk.objects.filter(
            asset_id__in=asset_ids,
            risk__in=[str(risk) for risk in self.risk_types],
        )
        self.risks = {
            self.get_key(risk.asset_id, risk.username, risk.risk): risk
            for risk in risks
        }

    @staticmethod
    def append_detail(risk, detail):
        details = risk.details or []
        details.append(detail)
        if len(details) > 10:
            details = [*details[:5], *details[-5:]]
        risk.details = details

    def record_risk(self, data, append_if_pending=False):
        if not self.check_risk:
            return

        data = dict(data)
        detail = data.pop('detail', {})
        detail['datetime'] = self.now.isoformat()
        asset = data.get('asset')
        asset_id = data.get('asset_id') or asset.id
        key = self.get_key(asset_id, data['username'], data['risk'])
        found = self.risks.get(key)

        if found is None:
            found = AccountRisk(**data, details=[detail])
            self.risks[key] = found
            self.pending_creates[key] = found
            return

        changed = False
        if found.status != ConfirmOrIgnore.pending:
            found.status = ConfirmOrIgnore.pending
            self.append_detail(found, detail)
            changed = True
        elif append_if_pending:
            self.append_detail(found, detail)
            changed = True

        for field in ('account', 'gathered_account'):
            value = data.get(field)
            if value is None:
                continue
            if getattr(found, f'{field}_id') == value.id:
                continue
            setattr(found, field, value)
            changed = True

        self.pending_delete_ids.discard(found.id)
        if changed and key not in self.pending_creates:
            self.pending_updates[found.id] = found

    def resolve_risk(self, asset_id, username, risk):
        if not self.check_risk:
            return

        key = self.get_key(asset_id, username, risk)
        found = self.risks.pop(key, None)
        if found is None:
            return
        if self.pending_creates.pop(key, None) is not None:
            return
        self.pending_updates.pop(found.id, None)
        self.pending_delete_ids.add(found.id)

    def flush(self):
        if not self.check_risk:
            return

        to_create = list(self.pending_creates.values())
        to_update = [
            risk for risk in self.pending_updates.values()
            if risk.id not in self.pending_delete_ids
        ]
        with transaction.atomic():
            if self.pending_delete_ids:
                AccountRisk.objects.filter(
                    id__in=self.pending_delete_ids
                ).delete()
            if to_create:
                AccountRisk.objects.bulk_create(
                    to_create, ignore_conflicts=True
                )
            if to_update:
                AccountRisk.objects.bulk_update(
                    to_update,
                    ['account', 'gathered_account', 'details', 'status'],
                )
            if to_create:
                triggers.account_risks_detected(to_create)

        self.pending_creates.clear()
        self.pending_updates.clear()
        self.pending_delete_ids.clear()

    def _analyse_item_changed(self, ori_ga, d):
        diff = get_items_diff(ori_ga, d)
        if not diff:
            return

        risks = []
        for k, v in diff.items():
            if k not in risk_items:
                continue
            risks.append(
                dict(
                    asset_id=str(ori_ga.asset_id),
                    username=ori_ga.username,
                    gathered_account=ori_ga,
                    risk=k + "_changed",
                    detail={"diff": v},
                )
            )
        for risk in risks:
            self.record_risk(risk, append_if_pending=True)

    def _analyse_datetime_changed(self, ori_account, d, asset, username):
        basic = {"asset_id": str(asset.id), "username": username}

        risks = []
        for item in self.datetime_check_items:
            field = item["field"]
            risk = item["risk"]
            delta = item["delta"]

            date = d.get(field)
            if not date:
                continue

            # 服务器收集的时间和数据库时间一致，不进行比较，无法检测风险 不太对，先注释
            # pre_date = ori_account and getattr(ori_account, field)
            # if pre_date == date:
            #     continue

            if date < self.now - delta:
                risks.append(dict(
                    **basic,
                    risk=risk,
                    detail={"date": date.isoformat()},
                ))
            else:
                self.resolve_risk(asset.id, username, risk)

        for risk in risks:
            self.record_risk(risk)

    def lost_accounts(self, asset, lost_users):
        if not self.check_risk:
            return
        for user in lost_users:
            self.record_risk(dict(
                asset_id=str(asset.id),
                username=user,
                risk=RiskChoice.account_deleted,
                detail={},
            ))

    def analyse_risk(self, asset, ga, d, sys_found):
        if not self.check_risk:
            return

        self.resolve_risk(asset.id, d['username'], RiskChoice.account_deleted)
        if ga:
            self._analyse_item_changed(ga, d)
        if not sys_found:
            basic = {"asset": asset, "username": d["username"], 'gathered_account': ga}
            self.record_risk(dict(
                **basic,
                risk=RiskChoice.new_found,
                detail={},
            ))
        else:
            self.resolve_risk(asset.id, d['username'], RiskChoice.new_found)
        self._analyse_datetime_changed(ga, d, asset, d["username"])


class GatherAccountsManager(AccountBasePlaybookManager):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.host_asset_mapper = {}
        self.asset_account_info = {}
        self.asset_usernames_mapper = defaultdict(set)
        self.ori_asset_usernames = defaultdict(set)
        self.ori_gathered_accounts: dict[str, dict[str, GatheredAccount]] = defaultdict(dict)
        self.is_sync_account = self.execution.snapshot.get("is_sync_account")
        self.check_risk = self.execution.snapshot.get("check_risk", False)
        self.risk_analyser = None

    @classmethod
    def method_type(cls):
        return AutomationTypes.gather_accounts

    def print_summary(self) -> None:
        level = "error" if self.status in (Status.failed, Status.error) or self.summary.get("fail_assets") else "success"
        self.print_log(_("Task execution completed"), level)
        self.print_log(_(
            "Assets: %(ok_assets)s successful  |  %(fail_assets)s failed  |  %(error_assets)s unsupported"
        ) % self.summary, level)
        self.print_log(_(
            "Accounts: %(gathered_accounts)s gathered  |  %(new_accounts)s new  |  "
            "%(rediscovered_accounts)s rediscovered  |  %(lost_accounts)s lost this run"
        ) % self.summary, "info")
        self.print_log(_("Duration: %(duration)s seconds") % {"duration": self.duration}, "info")

    def host_callback(self, host, asset=None, **kwargs):
        super().host_callback(host, asset=asset, **kwargs)
        self.host_asset_mapper[host["name"]] = asset
        return host

    def _filter_success_result(self, tp, result, method_id=None):
        result = GatherAccountsFilter(tp).run(
            self.method_id_meta_mapper, result, method_id=method_id
        )
        return result

    def get_target_summary(self) -> str:
        # Discovery targets assets. The number of accounts is not known yet.
        if self.execution.snapshot.get("nodes"):
            count = len(set(map(str, self.execution.get_all_asset_ids())))
            return _("Targets: %(assets)s asset(s)") % {"assets": count}
        return BasePlaybookManager.get_target_summary(self)

    def get_host_success_log(self, host: str) -> tuple[None, None]:
        # The collection result already includes the asset and account count.
        return None, None

    def on_host_error(self, host: str, error: object, result: dict | str) -> None:
        if not isinstance(result, dict) or not result:
            return super().on_host_error(host, error, result)
        message = ' '.join(self._task_error_message(task, detail) for task, detail in result.items())
        self._record_host_error(host, message, str(error))

    @classmethod
    def _task_error_message(cls, task: str, detail: dict) -> str:
        # Ansible errors may echo commands or connection arguments. Use them
        # for classification only, never print the raw module response.
        response = detail['res']
        if response.get('_ansible_no_log') or 'censored' in response:
            return _("Account collection failed. Ansible has hidden the task output.")
        reason = response.get('reason_code') or ''
        rc = detail['rc']
        error = f"{detail['stderr']} {reason}".lower()
        if any(key in error for key in GATHER_AUTHENTICATION_ERRORS):
            message = _("Authentication failed. Check the execution account credentials.")
        elif 'permission denied' in error or 'insufficient_access_rights' in error:
            message = _("The execution account does not have permission to collect accounts.")
        elif connection_error := cls.get_connection_error_message(error):
            message = connection_error
        elif response.get('unreachable') or rc == 255:
            message = _("Unable to connect; check the network, port, and service")
        else:
            message = _("Account collection failed. Check the Ansible log for details.")
        context = [repr(task)[1:-1]] if task else []
        if isinstance(reason, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{1,63}', reason):
            context.append(reason)
        if isinstance(rc, int) and rc:
            context.append(f"rc={rc}")
        return f"[{', '.join(context)}] {message}" if context else message

    @staticmethod
    def _get_gathered_info(result: dict | str) -> tuple[dict, Any]:
        if not isinstance(result, dict):
            return {}, None
        tasks = result.get('ok')
        if tasks is None:
            tasks = result
        if not isinstance(tasks, dict):
            return {}, None
        for detail in reversed(tasks.values()):
            if not isinstance(detail, dict):
                continue
            response = detail.get('res') or {}
            facts = response.get('ansible_facts')
            if isinstance(facts, dict) and 'info' in facts:
                return response, facts['info']

        # Older/custom methods publish the final value through a debug task.
        response = (tasks.get('debug') or {}).get('res') or {}
        return response, response.get('info')

    def _collect_asset_account_info(self, asset: Asset, info: dict | list) -> None:
        method_id = getattr(
            getattr(asset.platform, 'automation', None), 'gather_accounts_method', None
        )
        # The POSIX filter pops fields. Keep the original Ansible event intact.
        result = self._filter_success_result(asset.type, info.copy(), method_id=method_id)
        accounts = []
        usernames = []
        for username, fields in result.items():
            # Reject template syntax before logging or persisting remote names.
            if not isinstance(username, str) or not is_account_username_valid(username):
                logger.warning("Drop gathered account with illegal username: asset=%s", asset.id)
                continue
            accounts.append({"asset": asset, "username": username, "remote_present": True, **fields})
            usernames.append(username)
        self.asset_account_info[asset] = accounts
        if usernames:
            self.asset_usernames_mapper[str(asset.id)].update(usernames)

    def _log_accounts(self, host: str, usernames: set[str]) -> None:
        label = self.get_host_display_label(host)
        prefix = _("✓ %(host)s: collected %(count)s account(s)") % {
            'host': label, 'count': len(usernames),
        }
        if not usernames:
            self.print_log(prefix, 'success')
        for group in batched(sorted(usernames), 50):
            # Quote each name so commas and terminal control characters stay literal.
            self.print_log(f"{prefix}: {', '.join(map(repr, group))}", 'success')
            prefix = f'  {label}'

    def on_host_success(self, host: str, result: dict | str) -> None:
        response, info = self._get_gathered_info(result)
        asset = self.host_asset_mapper.get(host)
        if not asset or not info:
            message = _("No account data was returned. Check the collection method and the Ansible log.")
            return self._record_host_error(host, message)

        try:
            self._collect_asset_account_info(asset, info)
        except Exception as error:
            logger.error("Cannot parse account data for asset %s (%s)", asset.id, type(error).__name__)
            message = _("Unable to parse account data. Check the output format of the collection method.")
            return self._record_host_error(host, message)

        if not response.get('_ansible_no_log') and 'censored' not in response:
            self._log_accounts(host, self.asset_usernames_mapper.get(str(asset.id), set()))
        super().on_host_success(host, result)

    def prefetch_origin_account_usernames(self) -> None:
        """
        提起查出来，避免每次 sql 查询
        :return:
        """
        assets = self.asset_usernames_mapper.keys()
        accounts = Account.objects.filter(asset__in=assets).values_list(
            "asset", "username"
        )

        for asset_id, username in accounts:
            self.ori_asset_usernames[str(asset_id)].add(username)

        ga_accounts = GatheredAccount.objects.filter(asset__in=assets)
        for account in ga_accounts:
            self.ori_gathered_accounts[str(account.asset_id)][account.username] = account

    def update_gather_accounts_status(self, asset: Asset) -> None:
        """
        远端账号，收集中的账号，vault 中的账号。
        要根据账号新增见啥，标识 收集账号的状态, 让管理员关注

        远端账号 -> 收集账号 -> 特权账号
        """
        remote_users = self.asset_usernames_mapper[str(asset.id)]
        ori_users = self.ori_asset_usernames[str(asset.id)]
        previous = self.ori_gathered_accounts[str(asset.id)]
        ori_ga_users = previous.keys()

        queryset = GatheredAccount.objects.filter(asset=asset).exclude(
            status=ConfirmOrIgnore.ignored
        )

        # Db2 catalog views cannot enumerate OS/LDAP users (including users
        # authorized solely through a directory group). Absence is not deletion.
        lost_users = ori_ga_users - remote_users if asset.type != 'db2' else set()

        # Report transitions only. Risk analysis still needs every absent account.
        changes = {
            "new_accounts": remote_users - ori_ga_users,
            "rediscovered_accounts": {
                name for name, account in previous.items()
                if not account.remote_present and account.status != ConfirmOrIgnore.ignored and name in remote_users
            },
            "lost_accounts": {
                name for name in lost_users
                if previous[name].remote_present and previous[name].status != ConfirmOrIgnore.ignored
            },
        }
        for key, usernames in changes.items():
            self.summary[key] += len(usernames)
            if usernames:
                metadata = {**self.get_asset_result_metadata(asset), "asset": str(asset)}
                self.result[key].extend({**metadata, "username": name} for name in sorted(usernames))

        if lost_users:
            queryset.filter(username__in=lost_users).update(
                status=ConfirmOrIgnore.pending, remote_present=False
            )
            self.risk_analyser.lost_accounts(asset, lost_users)

        # 收集的账号 比 账号列表多的, 有可能是账号中删掉了, 但这时候状态已经是 confirm 了
        # 标识状态为 待处理, 让管理员去确认
        ga_added_users = ori_ga_users - ori_users
        if ga_added_users:
            queryset.filter(username__in=ga_added_users).update(status=ConfirmOrIgnore.pending)

        # 收集的账号 比 账号列表少的
        # 这个好像不不用对比，原始情况就这样

        # 远端账号 比 账号列表少的
        # 创建收集账号，标识 remote_present=False, 状态待处理

        # 远端账号 比 账号列表多的
        # 正常情况, 不用处理，因为远端账号会创建到收集账号，收集账号再去对比

        # 不过这个好像也处理一下 status，因为已存在，这是状态应该是确认
        (
            queryset.filter(username__in=ori_users)
            .exclude(status=ConfirmOrIgnore.confirmed)
            .update(status=ConfirmOrIgnore.confirmed)
        )

        # 远端存在的账号，标识为已存在
        (
            queryset.filter(username__in=remote_users, remote_present=False).update(
                remote_present=True
            )
        )

        # 资产上没有的，标识为为存在
        (
            queryset.exclude(username__in=ori_users)
            .filter(present=True)
            .update(present=False)
        )
        (
            queryset.filter(username__in=ori_users)
            .filter(present=False)
            .update(present=True)
        )

    def create_gathered_account(self, d: dict) -> GatheredAccount:
        ga = GatheredAccount()
        for k, v in d.items():
            setattr(ga, k, v)

        return ga

    def update_gathered_account(self, ori_account: GatheredAccount, d: dict) -> GatheredAccount | None:
        diff = get_items_diff(ori_account, d)
        if not diff:
            return
        for k in diff:
            if k not in common_risk_items:
                continue
            v = d.get(k)
            setattr(ori_account, k, v)
        return ori_account

    def _save_account_batch(self, asset: Asset, batch: tuple[dict, ...]) -> list[GatheredAccount]:
        accounts = []
        to_create = []
        to_update = []
        for data in batch:
            account = self.ori_gathered_accounts[str(asset.id)].get(data["username"])
            if account is None:
                account = self.create_gathered_account(data)
                to_create.append(account)
            elif self.update_gathered_account(account, data) is not None:
                to_update.append(account)
            accounts.append(account)

        if to_create:
            with safe_atomic_db_connection():
                GatheredAccount.objects.bulk_create(to_create, ignore_conflicts=True)
                if self.check_risk:
                    # A concurrent gather can win the unique (asset, username)
                    # insert. Risks must refer to the persisted row's UUID.
                    persisted = GatheredAccount.objects.filter(asset=asset).order_by()
                    ids = dict(persisted.filter(
                        username__in=[a.username for a in to_create],
                    ).values_list('username', 'pk'))
                    for account in to_create:
                        if account.username not in ids:
                            # A case-insensitive database may store a different spelling.
                            ids[account.username] = persisted.values_list('pk', flat=True).get(username=account.username)
                        account.pk = ids[account.username]
        if to_update:
            with safe_atomic_db_connection():
                GatheredAccount.objects.bulk_update(to_update, common_risk_items)
        return accounts

    def do_run(self, *args: Any, **kwargs: Any) -> None:
        super().do_run(*args, **kwargs)
        # Snapshot only validated usernames, once after all playbook batches.
        gathered = [
            {
                **self.get_asset_result_metadata(asset),
                "usernames": sorted(self.asset_usernames_mapper.get(str(asset.id), ())),
            }
            for asset in self.asset_account_info
        ]
        self.result["gathered_accounts"] = gathered
        self.summary["gathered_accounts"] = sum(len(row["usernames"]) for row in gathered)
        self.summary["rediscovered_accounts"] = 0

        self.prefetch_origin_account_usernames()
        self.risk_analyser = AnalyseAccountRisk(
            self.check_risk,
            asset_ids=self.asset_usernames_mapper.keys(),
        )

        for asset, accounts_data in self.asset_account_info.items():
            ori_users = self.ori_asset_usernames[str(asset.id)]
            with tmp_to_org(asset.org_id):
                for batch in batched(accounts_data, 50):
                    accounts = self._save_account_batch(asset, batch)
                    for account, data in zip(accounts, batch):
                        self.risk_analyser.analyse_risk(asset, account, data, data['username'] in ori_users)
                self.update_gather_accounts_status(asset)
                if self.is_sync_account:
                    gathered_accounts = GatheredAccount.objects.filter(asset=asset)
                    GatheredAccount.sync_accounts(gathered_accounts)
                    GatheredAccount.objects.filter(
                        asset=asset, username__in=ori_users, present=False
                    ).update(
                        present=True
                    )
                    for username in self.asset_usernames_mapper[str(asset.id)]:
                        self.risk_analyser.resolve_risk(
                            asset.id, username, RiskChoice.new_found
                        )
                self.risk_analyser.flush()

    def get_report_template(self):
        return "accounts/gather_account_report.html"

    def get_report_context(self, *, user: "User | None" = None) -> dict[str, Any]:
        context = super().get_report_context(user=user)
        result = context["result"] or {}
        # Old executions have only changes. Email reports have no viewing user.
        if "gathered_accounts" not in result or not user or not user.has_perm("accounts.view_gatheredaccount"):
            return context

        details = result.get("asset_details", {})

        def unavailable(host: str, status: str) -> dict[str, str]:
            asset = details.get(host, {})
            return {
                **asset,
                "asset_name": asset.get("asset_name") or INVENTORY_ASSET_ID.sub("", host, count=1),
                "status": status,
            }

        rows = list(result["gathered_accounts"])
        rows.extend(unavailable(host, "failed") for host, _ in result.get("fail_assets", []))
        rows.extend(unavailable(host, "unsupported") for host in result.get("error_assets", []))
        context["gathered_rows"] = rows
        context["change_count"] = sum(
            len(result.get(key, [])) for key in ("new_accounts", "rediscovered_accounts", "lost_accounts")
        )
        return context
