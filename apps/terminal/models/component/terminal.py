import uuid
from collections.abc import Iterable
from itertools import batched

from django.conf import settings
from django.core.cache import cache
from django.db import models, router, transaction
from django.utils.translation import gettext_lazy as _

from common.const.signals import OP_LOG_SKIP_SIGNAL
from common.db.models import JMSBaseModel
from common.utils import get_logger, lazyproperty
from common.utils.mcp import get_mcp_authorization_server
from orgs.utils import tmp_to_root_org
from settings.models import get_chat_ai_config
from terminal.const import TerminalType as TypeChoices
from users.models import User
from .status import Status
from ..session import Session

logger = get_logger(__file__)


class TerminalStatusMixin:
    id: str
    type: str
    ALIVE_KEY = 'TERMINAL_ALIVE_{}'
    OFFLINE_NOTICE_KEY = 'TERMINAL_OFFLINE_NOTICE_{}'
    status_set: models.Manager

    @lazyproperty
    def last_stat(self):
        return Status.get_terminal_latest_stat(self)

    @lazyproperty
    def load(self):
        from ...utils import ComputeLoadUtil
        return ComputeLoadUtil.compute_load(self.last_stat, self.type)

    @property
    def is_alive(self):
        key = self.ALIVE_KEY.format(self.id)
        return cache.get(key, False)

    def set_alive(self, ttl: int = 60 * 3) -> None:
        key = self.ALIVE_KEY.format(self.id)
        cache.set(key, True, ttl)
        # 两次巡检之间恢复过心跳，下一次离线也应立即提醒。
        cache.delete(self.OFFLINE_NOTICE_KEY.format(self.id))


class StorageMixin:
    command_storage: str
    replay_storage: str

    def get_command_storage(self):
        from .storage import CommandStorage
        storage = CommandStorage.objects.filter(name=self.command_storage).first()
        return storage

    def get_command_storage_config(self):
        s = self.get_command_storage()
        if s:
            config = s.valid_config
        else:
            config = settings.DEFAULT_TERMINAL_COMMAND_STORAGE
        return config

    def get_command_storage_setting(self):
        config = self.get_command_storage_config()
        return {"TERMINAL_COMMAND_STORAGE": config}

    def get_replay_storage(self):
        from .storage import ReplayStorage
        storage = ReplayStorage.objects.filter(name=self.replay_storage).first()
        return storage

    def get_replay_storage_config(self):
        s = self.get_replay_storage()
        if s:
            config = s.config
        else:
            config = settings.DEFAULT_TERMINAL_REPLAY_STORAGE
        return config

    def get_replay_storage_setting(self):
        config = self.get_replay_storage_config()
        return {"TERMINAL_REPLAY_STORAGE": config}


class Terminal(StorageMixin, TerminalStatusMixin, JMSBaseModel):
    name = models.CharField(max_length=128, verbose_name=_('Name'))
    type = models.CharField(
        choices=TypeChoices.choices, default=TypeChoices.koko,
        max_length=64, verbose_name=_('type')
    )
    remote_addr = models.CharField(max_length=128, blank=True, verbose_name=_('Remote Address'))
    command_storage = models.CharField(max_length=128, verbose_name=_("Command storage"), default='default')
    replay_storage = models.CharField(max_length=128, verbose_name=_("Replay storage"), default='default')
    user = models.OneToOneField(User, related_name='terminal', verbose_name=_('Application User'), null=True,
                                on_delete=models.CASCADE)
    is_deleted = models.BooleanField(default=False)

    @property
    def is_active(self):
        user_active = self.user and self.user.is_active
        type_active = self.type in [TypeChoices.core, TypeChoices.celery]
        return user_active or type_active

    @is_active.setter
    def is_active(self, active):
        if self.user:
            self.user.is_active = active
            self.user.save()

    def get_online_sessions(self):
        with tmp_to_root_org():
            return Session.objects.filter(terminal=self, is_finished=False)

    def update_session_heartbeat(self, session_ids: list[uuid.UUID], amounts: dict[str, int]) -> None:
        with tmp_to_root_org():
            owned = Session.objects.filter(terminal=self)
        for batch in batched(session_ids, 150):
            current = list(owned.filter(pk__in=batch).values_list('pk', 'cmd_amount', 'is_finished'))
            # A delayed heartbeat can advance the total after orphan cleanup,
            # but must not mark a finished session as online again.
            active = [pk for pk, _, finished in current if not finished]
            if active:
                Session.set_sessions_active(active)
            changed = {
                pk: amount for pk, previous, _ in current
                if (amount := amounts.get(str(pk), -1)) > previous
            }
            if not changed:
                continue
            # A newer total may have committed since the batch read.
            total = models.Case(*(models.When(pk=pk, then=n) for pk, n in changed.items()))
            empty = [pk for pk, n in changed.items() if not n]
            owned.filter(pk__in=changed, cmd_amount__lt=total).update(
                cmd_amount=total,
                has_command=models.Case(models.When(pk__in=empty, then=False), default=True) if empty else True,
            )

    def get_online_session_count(self) -> int:
        return self.get_online_sessions().count()

    @staticmethod
    def get_online_session_counts(terminals: Iterable['Terminal']) -> dict[uuid.UUID, int]:
        # The database count spans organizations and can differ from the
        # last session_online value reported by the component.
        ids = [terminal.pk for terminal in terminals]
        with tmp_to_root_org():
            return dict(
                Session.objects.filter(terminal_id__in=ids, is_finished=False)
                .order_by().values('terminal_id').annotate(total=models.Count('*')).values_list('terminal_id', 'total')
            )

    @staticmethod
    def get_login_title_setting():
        from settings.utils import get_login_title
        return {'TERMINAL_HEADER_TITLE': get_login_title()}

    @staticmethod
    def get_xpack_license():
        return {
            'XPACK_LICENSE_IS_VALID': settings.XPACK_LICENSE_IS_VALID,
            'XPACK_LICENSE_CONTENT': settings.XPACK_LICENSE_CONTENT
        }

    @staticmethod
    def get_chat_ai_setting() -> dict[str, str | bool]:
        data = get_chat_ai_config()
        return {
            'CHAT_AI_ENABLED': settings.CHAT_AI_ENABLED,
            'CHAT_AI_PROVIDER': settings.CHAT_AI_PROVIDER,
            'CHAT_AI_BASE_URL': data['base_url'],
            'CHAT_AI_API_KEY': data['api_key'],
            'CHAT_AI_API_TYPE': data['api_type'],
            'CHAT_AI_IGNORE_VERIFY_CERTS': data['ignore_verify_certs'],
            'CHAT_AI_PROXY': data['proxy'],
            'CHAT_AI_MODEL': data['model'],
        }

    @property
    def config(self) -> dict:
        from terminal.utils.replay_pki import component_chain

        configs = {}
        for k in dir(settings):
            if not k.startswith('TERMINAL'):
                continue
            configs[k] = getattr(settings, k)
        configs['REPLAY_SIGNING_CERTIFICATE'] = component_chain()
        configs.update(self.get_command_storage_setting())
        configs.update(self.get_replay_storage_setting())
        configs.update(self.get_login_title_setting())
        if self.type == TypeChoices.kael:
            configs.update(self.get_chat_ai_setting())
        if self.type == TypeChoices.koko:
            configs.update(
                {
                    'MCP_ENABLED': settings.MCP_ENABLED,
                    'MCP_PUBLIC_URL': settings.MCP_PUBLIC_URL,
                    'MCP_AUTHORIZATION_SERVER': (
                        get_mcp_authorization_server() if settings.MCP_ENABLED else ''
                    ),
                }
            )
        configs.update(self.get_xpack_license())
        configs.update({
            'TERMINAL_ID': str(self.id),
            'SECURITY_MAX_IDLE_TIME': settings.SECURITY_MAX_IDLE_TIME,
            'SECURITY_SESSION_SHARE': settings.SECURITY_SESSION_SHARE,
            'FTP_FILE_MAX_STORE': settings.FTP_FILE_MAX_STORE,
            'SECURITY_MAX_SESSION_TIME': settings.SECURITY_MAX_SESSION_TIME,
        })
        return configs

    @property
    def service_account(self):
        return self.user

    def delete(self, using=None, keep_parents=False):
        using = using or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            service_account = self.user
            if service_account:
                if self.type == TypeChoices.koko:
                    # Keep the Koko row and protected Agent history when the
                    # service account's deletion follows its reverse relation.
                    type(self).objects.using(using).filter(pk=self.pk).update(user=None)
                setattr(service_account, OP_LOG_SKIP_SIGNAL, True)
                service_account.delete(using=using)
            self.name = self.name + '_' + uuid.uuid4().hex[:8]
            self.user = None
            self.is_deleted = True
            self.save(using=using)

    def __str__(self):
        status = "Active"
        if self.is_deleted:
            status = "Deleted"
        elif not self.is_active:
            status = "Disable"
        elif not self.is_alive:
            status = 'Offline'
        return '%s: %s' % (self.name, status)

    class Meta:
        db_table = "terminal"
        verbose_name = _("Terminal")
        permissions = (
            ('view_terminalconfig', _('Can view terminal config')),
        )
