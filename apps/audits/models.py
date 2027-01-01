import os
import uuid
from datetime import date, datetime, time, timedelta
from functools import lru_cache

from django.apps import apps
from django.conf import settings
from django.core.files import File
from django.db import models, transaction
from django.db.models import Q, CharField, F, Value
from django.db.models.functions import Cast, Coalesce, Concat
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy as _, override

from common.db.encoder import ModelJSONFieldEncoder
from common.db.fields import CaseSensitiveCharField
from common.sessions.cache import user_session_manager
from common.utils import lazyproperty, i18n_trans, get_ip_city
from common.utils.timezone import make_current_aware
from ops.models import JobExecution
from orgs.mixins.models import OrgModelMixin, Organization
from orgs.utils import current_org
from terminal.models import default_storage
from tickets.models import Ticket
from .const import (
    OperateChoices,
    ActionChoices,
    ActorTypeChoices,
    ActivityChoices,
    LoginTypeChoices,
    MFAChoices,
    LoginStatusChoices,
)

__all__ = [
    "JobLog",
    "TicketAudit",
    "FTPLog",
    "OperateLog",
    "UserSession",
    "ActivityLog",
    "UserLoginLog",
    "PasswordChangeLog",
    "IntegrationApplicationLog",
]


def _get_city_display(ip, city='') -> str:
    try:
        return get_ip_city(ip) or (gettext(city) if city else '')
    except Exception:
        return gettext(city) if city else ''


@lru_cache(maxsize=1)
def get_english_resource_type_names():
    # Operation logs may store the English translation of a model's verbose name
    # instead of its msgid (for example, "Operation Log" vs "Operate log").
    with override('en'):
        return {
            str(model._meta.verbose_name): model._meta.verbose_name_raw
            for model in apps.get_models()
        }


class JobLog(JobExecution):
    @property
    def creator_name(self) -> str | None:
        return self.creator_display or getattr(self.creator, 'name', None)

    class Meta:
        proxy = True
        verbose_name = _("Job audit log")


class TicketAudit(Ticket):
    class Meta:
        proxy = True
        default_permissions = ('view',)
        verbose_name = _("Ticket audit")


class FTPLog(OrgModelMixin):
    upload_to = 'FTP_FILES'

    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    user = models.CharField(max_length=128, verbose_name=_("User"))
    remote_addr = models.CharField(
        max_length=128, verbose_name=_("Remote addr"), blank=True, null=True
    )
    asset = models.CharField(max_length=768, verbose_name=_("Asset"), db_index=True)
    account = models.CharField(max_length=128, verbose_name=_("Account"), db_index=True)
    operate = models.CharField(
        max_length=16, verbose_name=_("Operate"), choices=OperateChoices.choices
    )
    filename = models.CharField(max_length=1024, verbose_name=_("Filename"))
    is_success = models.BooleanField(default=True, verbose_name=_("Success"))
    date_start = models.DateTimeField(default=timezone.now, editable=False, blank=True, verbose_name=_("Date start"))
    has_file = models.BooleanField(default=False, verbose_name=_("Can Download"))
    session = models.CharField(max_length=36, verbose_name=_("Session"), default=uuid.uuid4)

    class Meta:
        verbose_name = _("File transfer log")
        indexes = [
            models.Index(fields=['date_start', 'org_id'], name='idx_date_start_org'),
        ]

    def __str__(self):
        return "{0.id} of {0.user} to {0.asset}".format(self)

    @property
    def filepath(self):
        return os.path.join(self.upload_to, self.date_start.strftime('%Y-%m-%d'), str(self.id))

    def _store_local_file(self, file: File) -> None:
        # The upload view holds the log's row lock. A rolled-back transaction
        # can leave a complete file behind without setting has_file.
        path = self.filepath
        if default_storage.exists(path):
            with default_storage.open(path, 'rb') as existing:
                if any(existing.read(len(chunk)) != chunk for chunk in file.chunks()) or existing.read(1):
                    raise FileExistsError('Conflicting FTP file content')
            return

        # Publish only a complete file at the path used by downloads and archival.
        temporary = f'{path}.{uuid.uuid4().hex}.tmp'
        try:
            temporary = default_storage.save(temporary, file)
            os.replace(default_storage.path(temporary), default_storage.path(path))
        except Exception:
            default_storage.delete(temporary)
            raise

    def save_file_to_storage(self, file: File) -> tuple[str, None] | tuple[None, OSError]:
        try:
            self._store_local_file(file)
        except OSError as e:
            return None, e

        if settings.SERVER_REPLAY_STORAGE:
            from .tasks import upload_ftp_file_to_external_storage
            transaction.on_commit(
                lambda: upload_ftp_file_to_external_storage.delay(str(self.id), file.name),
                robust=True,
            )
        return self.filepath, None


class OperateLog(OrgModelMixin):
    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    user = models.CharField(max_length=128, verbose_name=_("User"))
    actor_type = models.CharField(
        max_length=32, choices=ActorTypeChoices.choices,
        default=ActorTypeChoices.user, db_default=ActorTypeChoices.user,
        verbose_name=_("Actor type"),
    )
    action = models.CharField(
        max_length=16, choices=ActionChoices.choices, verbose_name=_("Action")
    )
    resource_type = models.CharField(max_length=64, verbose_name=_("Resource Type"))
    resource = models.CharField(max_length=128, verbose_name=_("Resource"))
    resource_id = models.CharField(
        max_length=128, blank=True, default='', db_index=True,
        verbose_name=_("Resource")
    )
    remote_addr = models.CharField(max_length=128, verbose_name=_("Remote addr"), blank=True, null=True)
    datetime = models.DateTimeField(auto_now=True, verbose_name=_('Datetime'), db_index=True)
    diff = models.JSONField(default=dict, encoder=ModelJSONFieldEncoder, null=True)

    def __str__(self):
        return "<{}> {} <{}>".format(self.user, self.action, self.resource)

    @lazyproperty
    def resource_type_display(self):
        translated = gettext(self.resource_type)
        if translated != self.resource_type:
            return translated
        msgid = get_english_resource_type_names().get(self.resource_type, self.resource_type)
        return gettext(msgid)

    def save(self, *args, **kwargs):
        if current_org.is_root() and not self.org_id:
            self.org_id = Organization.ROOT_ID
        return super(OperateLog, self).save(*args, **kwargs)

    @classmethod
    def from_dict(cls, d):
        self = cls()
        for k, v in d.items():
            setattr(self, k, v)
        return self

    @classmethod
    def from_multi_dict(cls, l):
        operate_logs = []
        for d in l:
            operate_log = cls.from_dict(d)
            operate_logs.append(operate_log)
        return operate_logs

    class Meta:
        verbose_name = _("Operate log")
        ordering = ('-datetime',)


class ActivityLog(OrgModelMixin):
    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    type = models.CharField(
        choices=ActivityChoices.choices, max_length=2,
        null=True, default=None, verbose_name=_("Activity type"),
    )
    resource_id = models.CharField(
        max_length=36, blank=True, default='',
        db_index=True, verbose_name=_("Resource")
    )
    datetime = models.DateTimeField(
        auto_now=True, verbose_name=_('Datetime'), db_index=True
    )
    # 日志的描述信息
    detail = models.TextField(default='', blank=True, verbose_name=_('Detail'))
    # 详情ID, 结合 type 来使用, (实例ID 和 CeleryTaskID)
    detail_id = models.CharField(
        max_length=36, default=None, null=True, verbose_name=_('Detail ID')
    )

    class Meta:
        verbose_name = _("Activity log")
        ordering = ('-datetime',)

    def __str__(self):
        detail = i18n_trans(self.detail)
        return "{} {}".format(detail, self.resource_id)

    def save(self, *args, **kwargs):
        if current_org.is_root() and not self.org_id:
            self.org_id = Organization.ROOT_ID
        return super(ActivityLog, self).save(*args, **kwargs)


def user_display_expression():
    return Concat(
        Coalesce(Cast(F('name'), CharField()), Value('None')),
        Value('('),
        Coalesce(Cast(F('username'), CharField()), Value('None')),
        Value(')'),
        output_field=CharField(),
    )


class PasswordChangeLog(models.Model):
    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    # User displays contain name(username): 128 + 128 + 2 characters.
    user = models.CharField(max_length=258, verbose_name=_("User"))
    change_by = models.CharField(max_length=258, verbose_name=_("Change by"))
    remote_addr = models.CharField(
        max_length=128, verbose_name=_("Remote addr"), blank=True, null=True
    )
    datetime = models.DateTimeField(auto_now=True, verbose_name=_("Datetime"), db_index=True)

    def __str__(self):
        return "{} change {}'s password".format(self.change_by, self.user)

    class Meta:
        verbose_name = _("Password change log")

    @staticmethod
    def filter_queryset_by_org(queryset):
        if not current_org.is_root():
            users = (
                current_org.get_members()
                .annotate(user_display=user_display_expression())
                .values_list('user_display', flat=True)
            )
            queryset = queryset.filter(
                user__in=[str(user) for user in users]
            )
        return queryset


class UserLoginLog(models.Model):
    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    username = CaseSensitiveCharField(max_length=128, verbose_name=_("Username"))
    type = models.CharField(
        choices=LoginTypeChoices.choices, max_length=2, verbose_name=_("Login type")
    )
    ip = models.GenericIPAddressField(verbose_name=_("Login IP"))
    city = models.CharField(
        max_length=254, blank=True, null=True, verbose_name=_("Login city")
    )
    user_agent = models.CharField(
        max_length=254, blank=True, null=True, verbose_name=_("User agent")
    )
    mfa = models.SmallIntegerField(
        default=MFAChoices.unknown, choices=MFAChoices.choices, verbose_name=_("MFA")
    )
    reason = models.CharField(
        default="", max_length=128, blank=True, verbose_name=_("Reason")
    )
    reason_code = models.CharField(
        default='', max_length=64, blank=True, verbose_name=_("Reason code")
    )
    reason_params = models.JSONField(
        default=dict, blank=True, verbose_name=_("Reason params")
    )
    status = models.BooleanField(
        default=LoginStatusChoices.success,
        choices=LoginStatusChoices.choices,
        verbose_name=_("Status"),
    )
    datetime = models.DateTimeField(default=timezone.now, verbose_name=_("Login Date"), db_index=True)
    backend = models.CharField(
        max_length=32, default="", verbose_name=_("Auth backend")
    )

    def __str__(self):
        return '%s(%s)' % (self.username, self.city)

    @property
    def backend_display(self) -> str:
        return gettext(self.backend)

    @lazyproperty
    def city_display(self) -> str:
        return _get_city_display(self.ip, self.city)

    @classmethod
    def get_login_logs(cls, date_from=None, date_to=None, user=None, keyword=None):
        login_logs = cls.objects.all()
        if date_from and date_to:
            tz = timezone.get_current_timezone()

            def _to_date(value):
                if isinstance(value, datetime):
                    if timezone.is_aware(value):
                        value = timezone.localtime(value, tz)
                    return value.date()
                if isinstance(value, date):
                    return value
                return date.fromisoformat(str(value))

            start = make_current_aware(datetime.combine(_to_date(date_from), time.min), tz)
            end = make_current_aware(
                datetime.combine(_to_date(date_to) + timedelta(days=1), time.min),
                tz,
            )
            login_logs = login_logs.filter(
                datetime__gte=start, datetime__lt=end
            )
        if user:
            login_logs = login_logs.filter(username=user)
        if keyword:
            login_logs = login_logs.filter(
                Q(ip__contains=keyword)
                | Q(city__contains=keyword)
                | Q(username__contains=keyword)
            )
        if not current_org.is_root():
            username_list = current_org.get_members().values_list("username", flat=True)
            login_logs = login_logs.filter(username__in=username_list)
        return login_logs

    @property
    def reason_display(self) -> str:
        from authentication.errors import (
            reason_choices, reason_template_choices, old_reason_choices,
            reason_invalid_login, reason_incorrect_password, reason_user_not_exist,
        )

        template = reason_template_choices.get(self.reason_code)
        if template:
            reason_params = self.reason_params
            if not isinstance(reason_params, dict):
                reason_params = {}
            if self.reason_code == reason_invalid_login and getattr(self, '_show_audit_reason', False):
                audit_reason = reason_params.get('audit_reason')
                if audit_reason in (reason_user_not_exist, reason_incorrect_password):
                    return str(reason_choices[audit_reason])
            try:
                return template.format(**reason_params)
            except (AttributeError, KeyError, IndexError, TypeError, ValueError):
                pass

        reason = reason_choices.get(self.reason_code)
        if reason:
            return reason

        reason = reason_choices.get(self.reason)
        if reason:
            return reason
        reason = old_reason_choices.get(self.reason, self.reason)
        return reason

    @staticmethod
    def filter_queryset_by_org(queryset):
        from audits.utils import construct_userlogin_usernames
        if current_org.is_root() or not settings.XPACK_ENABLED:
            return queryset
        user_queryset = current_org.get_members()
        users = construct_userlogin_usernames(user_queryset)
        return queryset.filter(username__in=users)

    class Meta:
        ordering = ["-datetime", "username"]
        verbose_name = _("User login log")
        indexes = [
            models.Index(fields=['username', 'datetime'], name='login_log_username_date_idx'),
            models.Index(
                fields=['username', 'status', 'city', 'datetime'],
                name='login_log_username_city_idx',
            ),
        ]


class UserSession(models.Model):
    _OPERATE_LOG_ACTION = {'delete': ActionChoices.finished}

    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    ip = models.GenericIPAddressField(verbose_name=_("Login IP"))
    key = models.CharField(max_length=128, verbose_name=_("Session key"))
    city = models.CharField(max_length=254, blank=True, null=True, verbose_name=_("Login city"))
    user_agent = models.CharField(max_length=254, blank=True, null=True, verbose_name=_("User agent"))
    type = models.CharField(choices=LoginTypeChoices.choices, max_length=2, verbose_name=_("Login type"))
    backend = models.CharField(max_length=32, default="", verbose_name=_("Auth backend"))
    date_created = models.DateTimeField(null=True, blank=True, verbose_name=_('Login date'))
    user = models.ForeignKey(
        'users.User', verbose_name=_('User'), related_name='sessions', on_delete=models.CASCADE
    )

    def __str__(self):
        return '%s(%s)' % (self.user, self.ip)

    @lazyproperty
    def city_display(self) -> str:
        return _get_city_display(self.ip, self.city)

    @property
    def backend_display(self) -> str:
        return gettext(self.backend)

    @property
    def is_active(self) -> bool:
        return user_session_manager.check_active(self.key)

    @property
    def date_expired(self) -> datetime:
        from common.sessions import session_expiry
        return session_expiry(self.key)

    @classmethod
    def clear_expired_sessions(cls):
        keys = user_session_manager.get_keys()
        expired = cls.objects.exclude(key__in=keys)
        matched = expired.count()
        _, deleted = expired.delete()
        return matched, deleted.get(cls._meta.label, 0)

    class Meta:
        ordering = ['-date_created']
        verbose_name = _('User session')
        permissions = [
            ('offline_usersession', _('Offline user session')),
        ]


class IntegrationApplicationLog(models.Model):
    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    remote_addr = models.GenericIPAddressField(null=True, verbose_name=_("Remote addr"))
    service = models.CharField(max_length=128, verbose_name=_("Application"))
    service_id = models.UUIDField(verbose_name=_("Application ID"))
    asset = models.CharField(max_length=128, verbose_name=_("Asset"))
    account = models.CharField(max_length=128, verbose_name=_("Account"))
    datetime = models.DateTimeField(auto_now=True, verbose_name=_("Datetime"))
    org_id = models.CharField(max_length=36, blank=True, default='', db_index=True)
    asset_id = models.UUIDField(null=True, blank=True)
    account_id = models.UUIDField(null=True, blank=True)
    credential_id = models.UUIDField(null=True, blank=True)
    credential_key = models.CharField(max_length=64, blank=True, default='')
    instance_id = models.CharField(max_length=128, blank=True, default='')
    source = models.CharField(max_length=16, blank=True, default='')
    result = models.CharField(max_length=16, default='success')
    revision = models.PositiveIntegerField(null=True, blank=True)
    summary = models.CharField(max_length=512, blank=True, default='')

    class Meta:
        verbose_name = _('Integration application log')
