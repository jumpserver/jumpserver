# -*- coding: utf-8 -*-
#
from collections.abc import Mapping

from django.utils.translation import gettext_lazy as _
from django.utils.text import format_lazy
from rest_framework import serializers

from audits.backends.db import OperateLogStore
from authentication.errors import const as auth_errors
from common.serializers.fields import LabeledChoiceField, ObjectRelatedField
from common.utils import reverse, i18n_trans
from common.utils.timezone import as_current_tz
from ops.celery import app
from ops.serializers.job import JobExecutionSerializer, JobSerializer
from orgs.mixins.serializers import BulkOrgResourceModelSerializer
from terminal.models import Session
from terminal.const import LoginFrom
from users.models import User
from . import models
from .const import (
    ActionChoices, OperateChoices,
    MFAChoices, LoginStatusChoices,
    LoginTypeChoices, ActivityChoices, USER_DEVICE_TYPE_CHOICES,
)


class ServiceAccessLogSerializer(serializers.ModelSerializer):
    source = serializers.ChoiceField(
        choices=[('SDK', _('SDK')), ('Agent', _('PAM Agent')),
                 ('Administrator', _('Administrator')), ('JumpServer', _('JumpServer'))],
        read_only=True, label=_('Source'),
    )
    result = serializers.ChoiceField(
        choices=[('success', _('Success')), ('failed', _('Failed'))],
        read_only=True, label=_('Result'),
    )

    class Meta:
        model = models.IntegrationApplicationLog
        fields_mini = ['id']
        fields_small = fields_mini + ['remote_addr', 'service', 'service_id', 'asset', 'account', 'datetime']
        fields = fields_small + [
            'asset_id', 'account_id', 'credential_id', 'credential_key', 'instance_id',
            'source', 'result', 'revision', 'summary',
        ]
        read_only_fields = fields
        extra_kwargs = {
            'id': {'label': _('ID')},
            'service': {'label': _('Application')},
            'service_id': {'label': _('Application ID')},
            'asset_id': {'label': _('Asset ID')},
            'account_id': {'label': format_lazy('{} ID', _('Account'))},
            'credential_id': {'label': _('Credential ID')},
            'instance_id': {'label': _('Instance ID')},
            'credential_key': {'label': _('Credential key')},
            'revision': {'label': _('Revision')},
            'summary': {'label': _('Detail')},
            'remote_addr': {'label': _('Remote Address')},
            'asset': {'label': _('Asset')}, 'account': {'label': _('Account')},
            'datetime': {'label': _('Datetime')},
        }


class JobLogSerializer(JobExecutionSerializer):
    creator_id = serializers.UUIDField(read_only=True, allow_null=True)

    class Meta:
        model = models.JobLog
        read_only_fields = [
            "id", "material", 'job_type', "time_cost", 'date_start',
            'date_finished', 'date_created',
            'is_finished', 'is_success', 'status',
            'task_id', 'creator_name', 'creator_id'
        ]
        fields = read_only_fields + []
        extra_kwargs = {
            "creator_name": {"label": _("Creator")},
        }


class JobsAuditSerializer(JobSerializer):
    summary = serializers.ReadOnlyField(label=_("Summary"))
    crontab = serializers.ReadOnlyField(label=_("Execution cycle"))
    is_periodic_display = serializers.BooleanField(
        read_only=True, source='is_periodic', label=_("Periodic execution")
    )

    class Meta(JobSerializer.Meta):
        read_only_fields = [
            "id", 'name', 'args', 'type', 'crontab', 'interval', 'date_last_run', 'summary', 'created_by',
            'is_periodic_display'
        ]
        fields = read_only_fields + ['is_periodic']

    def validate(self, attrs):
        allowed_fields = {'is_periodic'}
        submitted_fields = set(attrs.keys())
        invalid_fields = submitted_fields - allowed_fields
        if invalid_fields:
            raise serializers.ValidationError(
                _('Updating %(fields)s fields is not allowed') % {'fields': ', '.join(invalid_fields)}
            )
        return attrs


class FTPLogSerializer(serializers.ModelSerializer):
    operate = LabeledChoiceField(choices=OperateChoices.choices, label=_("Operate"))
    login_from = serializers.SerializerMethodField(label=_('Source'))

    def to_internal_value(self, data: object) -> dict[str, object]:
        if isinstance(data, Mapping):
            errors = {field: _('Unknown field') for field in data if field not in self.fields}
            if errors:
                raise serializers.ValidationError(errors)
        return super().to_internal_value(data)

    def get_login_from(self, obj):
        source = self.context.get('ftp_sources', {}).get(obj.pk)
        return {'value': source or '', 'label': dict(LoginFrom.choices).get(source, _('Unknown'))}

    class Meta:
        model = models.FTPLog
        fields_mini = ["id"]
        fields_small = fields_mini + [
            "user", "remote_addr", "asset", "account",
            "org_id", "operate", "filename", "date_start",
            "is_success", "has_file", "session", "login_from"
        ]
        fields = fields_small


class UserLoginLogSerializer(serializers.ModelSerializer):
    mfa = LabeledChoiceField(choices=MFAChoices.choices, label=_("MFA"))
    type = LabeledChoiceField(choices=LoginTypeChoices.choices, label=_("Login type"))
    status = LabeledChoiceField(choices=LoginStatusChoices.choices, label=_("Status"))
    city = serializers.ReadOnlyField(source='city_display', label=_("Login city"))
    reason_display = serializers.SerializerMethodField(label=_("Reason display"))

    @staticmethod
    def get_reason_display(log: models.UserLoginLog) -> str:
        return log.reason_display

    class Meta:
        model = models.UserLoginLog
        fields_mini = ["id"]
        fields_small = fields_mini + [
            "username", "type", "ip",
            "city", "user_agent", "mfa",
            "reason", "reason_display",
            "backend", "backend_display",
            "status", "datetime",
        ]
        fields = fields_small
        extra_kwargs = {
            "user_agent": {"label": _("User agent")},
            "backend_display": {"label": _("Auth backend display")},
        }


class MyLoginLogSerializer(UserLoginLogSerializer):
    reason = serializers.SerializerMethodField(label=_("Reason"))

    @staticmethod
    def _public_reason(log: models.UserLoginLog) -> str | None:
        if log.reason_code not in (auth_errors.reason_user_not_exist, auth_errors.reason_incorrect_password):
            return None
        params = log.reason_params
        if isinstance(params, dict) and 'times_try' in params and 'block_time' in params:
            return auth_errors.invalid_login_msg.format(**params)
        return str(auth_errors.reason_choices[auth_errors.reason_password_failed])

    @classmethod
    def get_reason(cls, log: models.UserLoginLog) -> str:
        return cls._public_reason(log) or log.reason

    @classmethod
    def get_reason_display(cls, log: models.UserLoginLog) -> str:
        return cls._public_reason(log) or log.reason_display


class OperateLogActionDetailSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.OperateLog
        fields = ('diff',)

    def to_representation(self, instance):
        diff = OperateLogStore.get_display_diff(instance)
        return {'diff': OperateLogStore.convert_diff_friendly(instance.resource_type, diff)}


class OperateLogSerializer(BulkOrgResourceModelSerializer):
    action = LabeledChoiceField(choices=ActionChoices.choices, label=_("Action"))
    resource = serializers.SerializerMethodField(label=_("Resource"))
    resource_type = serializers.SerializerMethodField(label=_('Resource Type'))

    class Meta:
        model = models.OperateLog
        fields_mini = ["id"]
        fields_small = fields_mini + [
            "user", "action", "resource_type",
            "resource", "remote_addr", "datetime",
            "org_id",
        ]
        fields = fields_small

    @staticmethod
    def get_resource_type(instance) -> str:
        return instance.resource_type_display

    @staticmethod
    def get_resource(instance) -> str:
        # Stored logs contain either the message ID or its English translation.
        if instance.resource_type in ('Celery Task Execution', 'Celery task execution'):
            task_name, separator, execution_id = instance.resource.rpartition(': ')
            if separator and execution_id:
                task = app.tasks.get(task_name)
                verbose_name = getattr(task, 'verbose_name', None)
                if verbose_name:
                    return f'{verbose_name}: {execution_id}'
        return i18n_trans(instance.resource)


class DiffFieldSerializer(serializers.JSONField):
    def get_attribute(self, instance):
        return OperateLogStore.get_display_diff(instance)

    def to_file_representation(self, value):
        return OperateLogStore.convert_diff_friendly(self._row.get('resource_type'), value)


class OperateLogFullSerializer(OperateLogSerializer):
    diff = DiffFieldSerializer(label=_("Diff"))

    class Meta(OperateLogSerializer.Meta):
        fields = OperateLogSerializer.Meta.fields + ['diff']


class OperateLogSyslogSerializer(OperateLogSerializer):
    diff = serializers.SerializerMethodField(label=_("Diff"))

    class Meta(OperateLogSerializer.Meta):
        fields = OperateLogSerializer.Meta.fields + ['diff']

    @staticmethod
    def get_diff(instance):
        diff = OperateLogStore.get_display_diff(instance)
        return OperateLogStore.convert_diff_friendly(instance.resource_type, diff)


class PasswordChangeLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.PasswordChangeLog
        fields = ("id", "user", "change_by", "remote_addr", "datetime")


class SessionAuditSerializer(serializers.ModelSerializer):
    class Meta:
        model = Session
        fields = "__all__"


class ActivityUnionLogSerializer(serializers.Serializer):
    id = serializers.CharField()
    timestamp = serializers.SerializerMethodField()
    detail_url = serializers.SerializerMethodField()
    content = serializers.SerializerMethodField()
    r_type = serializers.CharField(read_only=True)

    @staticmethod
    def get_timestamp(obj) -> str:
        return as_current_tz(obj['datetime']).strftime('%Y-%m-%d %H:%M:%S')

    @staticmethod
    def get_content(obj) -> str:
        if not obj['r_detail']:
            action = obj['r_action'].replace('_', ' ').capitalize()
            ctn = _('%s %s this resource') % (obj['r_user'], _(action).lower())
        else:
            ctn = i18n_trans(obj['r_detail'])
        return ctn

    @staticmethod
    def get_detail_url(obj) -> str:
        detail_url = ''
        detail_id, obj_type = obj['r_detail_id'], obj['r_type']
        if not detail_id:
            return detail_url

        if obj_type == ActivityChoices.operate_log:
            detail_url = '%s?%s' % (
                reverse(
                    'audits:operate-log-detail',
                    kwargs={'pk': obj['id']},
                ), 'type=action_detail')
        elif obj_type == ActivityChoices.task:
            detail_url = reverse(
                'ops:celery-task-log', kwargs={'pk': detail_id}
            )
        elif obj_type == ActivityChoices.login_log:
            detail_url = reverse(
                'audits:login-log-detail',
                kwargs={'pk': detail_id},
                api_to_ui=True, is_audit=True
            )
        return detail_url


class FileSerializer(serializers.Serializer):
    file = serializers.FileField(allow_empty_file=True)

    class Meta:
        ref_name = 'AuditFileSerializer'


class UserSessionSerializer(serializers.ModelSerializer):
    type = LabeledChoiceField(choices=USER_DEVICE_TYPE_CHOICES, label=_("Type"))
    is_locked = serializers.BooleanField(read_only=True, default=False, label=_("Locked"))
    user = ObjectRelatedField(required=False, queryset=User.objects, label=_('User'))
    date_expired = serializers.DateTimeField(format="%Y/%m/%d %H:%M:%S", label=_('Date expired'))
    is_current_user_session = serializers.SerializerMethodField()
    session_policy = serializers.JSONField(read_only=True, default=None, label=_('Session policy'))
    city = serializers.ReadOnlyField(source='city_display', label=_("Login city"))

    class Meta:
        model = models.UserSession
        fields_mini = ['id']
        fields_small = fields_mini + [
            'type', 'ip', 'city', 'user_agent', 'user', 'is_current_user_session',
            'backend', 'backend_display', 'is_active', 'is_locked', 'date_created', 'date_expired', 'session_policy'
        ]
        fields = fields_small
        extra_kwargs = {
            "backend_display": {"label": _("Auth backend display")},
        }

    def get_is_current_user_session(self, obj) -> bool:
        request = self.context.get('request')
        if not request:
            return False
        if isinstance(obj, dict):
            if obj['type'] == 'C':
                session = getattr(request, 'client_login_session', None)
                return session is not None and session.pk == obj['id']
            return request.session.session_key == obj['key']
        return request.session.session_key == obj.key
