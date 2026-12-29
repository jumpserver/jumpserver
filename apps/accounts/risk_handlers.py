from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy as _
from rest_framework.serializers import ValidationError

from accounts.const import AutomationTypes, Source
from accounts.permissions import check_risk_action_permissions
from accounts.models import (
    GatheredAccount,
    AccountRisk,
    SecretType,
    AutomationExecution,
    RiskChoice, Account
)
from common.const import ConfirmOrIgnore
from common.utils import random_string
from ops.ansible.execution import is_ansible_executor_configured

TYPE_CHOICES = [
    ("ignore", _("Ignored")),
    ("reopen", _("Reopen")),
    ("close", _("Close")),
    ("disable_remote", _("Disable remote")),
    ("delete_remote", _("Delete remote")),
    ("delete_account", _("Delete account")),
    ("delete_both", _("Delete remote")),
    ("add_account", _("Add account")),
    ("change_password_add", _("Change password and Add")),
    ("change_password", _("Change secret")),
]


class RiskHandler:
    def __init__(self, asset, username, request=None, risk=""):
        self.asset = asset
        self.username = username
        self.request = request
        self.risk = risk

    @transaction.atomic
    def handle(self, tp: str, risk: str | None = "") -> AccountRisk | None:
        check_risk_action_permissions(self.request, tp)
        self.risk = risk
        attr = f"handle_{tp}"

        if not hasattr(self, attr):
            raise ValidationError(gettext('Invalid risk type: %(type)s') % {'type': tp})

        if tp in ('add_account', 'change_password_add') and not risk:
            # Discovery runs can skip risk analysis. The discovery record, not a
            # risk, tells us whether this account was still on the asset.
            discovered = (
                GatheredAccount.objects.select_for_update()
                .filter(asset=self.asset, username=self.username)
                .only('remote_present', 'present', 'status').order_by('pk').first()
            )
            if discovered is None:
                raise ValidationError(gettext('Account not found'))
            if not discovered.remote_present:
                raise ValidationError(gettext('The last discovery did not find this account on the asset.'))
            if discovered.present:
                raise ValidationError(gettext('Account already exists'))
            if discovered.status != ConfirmOrIgnore.pending:
                raise ValidationError(gettext('The record was already handled by another task.'))
            self.risk = RiskChoice.new_found

        account = getattr(self, attr)()
        return self.update_risk_if_need(tp, account)

    def update_risk_if_need(self, tp: str, account: Account | None = None) -> AccountRisk | None:
        r = self.get_risk()
        if not r:
            return None
        if account is not None and r.risk == RiskChoice.new_found:
            r.account = account
        if tp == "ignore":
            status = ConfirmOrIgnore.ignored
        elif tp == "reopen":
            status = ConfirmOrIgnore.pending
        else:
            status = ConfirmOrIgnore.confirmed
        r.details.append({**self.process_detail, "action": tp, "status": status})
        r.status = status
        r.save()
        return r

    def get_risk(self):
        r = AccountRisk.objects.filter(asset=self.asset, username=self.username)
        if self.risk:
            r = r.filter(risk=self.risk)
        return r.first()

    def handle_ignore(self):
        (GatheredAccount.objects
         .filter(asset=self.asset, username=self.username)
         .update(status=ConfirmOrIgnore.ignored))

    def handle_reopen(self):
        pass

    def handle_delete_account(self):
        Account.objects.filter(asset=self.asset, username=self.username).delete()
        GatheredAccount.objects.filter(asset=self.asset, username=self.username).delete()

    def handle_close(self):
        pass

    def handle_review(self):
        pass

    @property
    def process_detail(self):
        detail = {
            "datetime": timezone.now().isoformat(),
            "type": "process",
            "processor": str(self.request.user),
        }
        if self.request and self.request.data and self.request.data.get('comment'):
            detail['comment'] = self.request.data['comment']
        return detail

    def handle_add_account(self) -> Account:
        data = {
            "username": self.username,
            "name": self.username,
            "secret_type": SecretType.PASSWORD,
            "source": Source.DISCOVERY,
        }
        account, __ = self.asset.accounts.get_or_create(defaults=data, username=self.username)
        GatheredAccount.objects.filter(asset=self.asset, username=self.username).update(
            present=True, status=ConfirmOrIgnore.confirmed
        )
        return account

    def handle_disable_remote(self):
        pass

    def handle_delete_remote(self):
        self._handle_delete(delete="remote")

    @staticmethod
    def start_execution(execution):
        execution.save()
        execution.start()

        if execution.status != "success":
            msg = _("Execution failed: {}").format(execution.status)
            raise ValidationError(msg)

    @staticmethod
    def check_executor() -> None:
        if not is_ansible_executor_configured():
            raise ValidationError(gettext(
                'Check the Ansible executor address, SSH private key and known_hosts file.'
            ))

    def _handle_delete(self, delete: str = "both") -> None:
        self.check_executor()
        asset = self.asset
        execution = AutomationExecution()
        execution.snapshot = {
            "assets": [str(asset.id)],
            "accounts": [{"asset": str(asset.id), "username": self.username}],
            "type": "remove_account",
            "name": "Remove remote account: {}@{}".format(self.username, asset.name),
            "delete": delete,
            "risk": self.risk
        }
        self.start_execution(execution)

    def handle_delete_both(self):
        self._handle_delete(delete="both")

    def handle_change_password(self):
        asset = self.asset
        execution = AutomationExecution()
        account = self.asset.accounts.filter(username=self.username, secret_type=SecretType.PASSWORD).first()

        if not account:
            raise ValidationError(gettext("Account not found"))

        execution.snapshot = {
            "assets": [str(asset.id)],
            "accounts": [str(account.id)],
            "type": AutomationTypes.change_secret,
            "secret_type": "password",
            "secret_strategy": "random",
            "name": "Change account password: {}@{}".format(self.username, asset.name),
        }
        self.start_execution(execution)

    def handle_change_password_add(self) -> Account:
        self.check_executor()
        asset = self.asset
        secret_type = SecretType.PASSWORD
        secret = random_string(30)
        account_data = {
            "username": self.username,
            "name": f'{self.username}-{secret_type}',
            "secret_type": SecretType.PASSWORD,
            "source": Source.DISCOVERY,
            "asset": asset,
            "secret": secret
        }
        account, _ = self.asset.accounts.get_or_create(defaults=account_data, username=self.username)
        execution = AutomationExecution()
        execution.snapshot = {
            "assets": [str(asset.id)],
            "accounts": [str(account.id)],
            "type": AutomationTypes.push_account,
            "secret_type": secret_type,
            'nodes': [],
            'org_id': self.asset.org_id,
            "secret_strategy": "random",
            "secret": secret,
            'ssh_key_change_strategy': 'set_jms',
            'check_conn_after_change': True,
            "name": "Push account password: {}@{}".format(self.username, asset.name),
        }
        self.start_execution(execution)

        (
            GatheredAccount.objects
            .filter(asset=self.asset, username=self.username)
            .update(present=True, status=ConfirmOrIgnore.confirmed)
        )
        return account
