from django.apps import apps
from django.db.models import Q, QuerySet
from django.utils import translation
from django.utils.translation import gettext_lazy as _, pgettext_lazy

from django_filters import rest_framework as drf_filters
from rest_framework import filters
from rest_framework.exceptions import ValidationError
from common.drf.filters import BaseFilterSet, LookupFilterBackend, ResourceFilter
from common.sessions.cache import user_session_manager
from common.utils import is_uuid, is_ip_address
from ops.const import JobStatus
from ops.models import Job
from orgs.utils import current_org
from .auth_backends import get_auth_backend_choices
from .const import ActorTypeChoices, LoginTypeChoices, MFAChoices, USER_DEVICE_TYPE_CHOICES
from .models import (
    FTPLog, JobLog, OperateLog,
    PasswordChangeLog, UserLoginLog, UserSession,
)
from .ftp import FTP_CATEGORY_CHOICES, filter_ftp_category

__all__ = ['CurrentOrgMembersFilter']


class CurrentOrgMembersFilter(filters.BaseFilterBackend):
    def get_schema_operation_parameters(self, view):
        return [
            {
                'name': 'user',
                'in': 'query',
                'required': False,
                'description': 'user',
                'schema': {'type': 'string', 'title': 'user'},
            }
        ]

    def _get_user_list(self):
        users = current_org.get_members(exclude=('Auditor',))
        return users

    def filter_queryset(self, request, queryset, view):
        user_id = request.GET.get('user')
        if user_id:
            queryset = queryset.filter(user=user_id)
        else:
            queryset = queryset.filter(user__in=self._get_user_list())
        return queryset


class UserSessionFilterSet(BaseFilterSet):
    user = ResourceFilter(
        method='filter_user', label=_('User name, username or ID'),
        display_labels={
            'name': pgettext_lazy('Search field', 'User name'),
            'username': _('Username'),
            'id': _('User ID'),
        },
    )
    is_active = drf_filters.BooleanFilter(
        method='filter_is_active', label=_('Is active')
    )
    type = drf_filters.ChoiceFilter(
        choices=USER_DEVICE_TYPE_CHOICES, label=_('Login type')
    )
    backend = drf_filters.ChoiceFilter(
        choices=[*get_auth_backend_choices(), ('OAuth2', _('OAuth2'))], label=_('Auth backend')
    )

    @staticmethod
    def filter_user(queryset, name, value):
        query = (
            Q(user__name__icontains=value) |
            Q(user__username__icontains=value)
        )
        if is_uuid(value):
            query |= Q(user_id=value)
        return queryset.filter(query)

    @staticmethod
    def filter_is_active(queryset, name, is_active):
        keys = user_session_manager.get_active_keys()
        if is_active:
            queryset = queryset.filter(key__in=keys)
        else:
            queryset = queryset.exclude(key__in=keys)
        return queryset

    class Meta:
        model = UserSession
        fields = [
            'id', 'user', 'ip', 'city', 'type', 'backend',
            'user_agent', 'is_active',
        ]
        fields_operator = {
            'user': ('icontains',),
            'ip': ('exact', 'in'),
        }


class ClientUserSessionFilterSet(UserSessionFilterSet):
    city = drf_filters.CharFilter(lookup_expr='iexact', label=_('Login city'))

    @staticmethod
    def filter_is_active(queryset, name, is_active):
        return queryset.filter(is_active=is_active)

    class Meta(UserSessionFilterSet.Meta):
        from authentication.models import ClientLoginSession
        model = ClientLoginSession


class FTPLogFilterSet(BaseFilterSet):
    category = drf_filters.ChoiceFilter(
        choices=FTP_CATEGORY_CHOICES, method='filter_category', label=_('Operation type')
    )
    user = drf_filters.CharFilter(
        lookup_expr='iexact', label=_('User name')
    )
    actor_type = drf_filters.ChoiceFilter(
        choices=ActorTypeChoices.choices, label=_('Actor type')
    )
    asset = drf_filters.CharFilter(
        lookup_expr='iexact', label=_('Asset name')
    )
    account = drf_filters.CharFilter(
        lookup_expr='iexact', label=_('Account name')
    )
    remote_addr = drf_filters.CharFilter(
        lookup_expr='iexact', label=_('Remote address')
    )
    session = drf_filters.CharFilter(
        lookup_expr='exact', label=_('Session ID')
    )

    @staticmethod
    def filter_category(queryset, name, value):
        return filter_ftp_category(queryset, value)

    class Meta:
        model = FTPLog
        fields = [
            'id', 'user', 'asset', 'account', 'filename', 'remote_addr',
            'operate', 'is_success', 'session', 'category',
        ]
        fields_operator = {
            'session': ('exact', 'in'),
        }


class UserLoginLogFilterSet(BaseFilterSet):
    type = drf_filters.ChoiceFilter(
        choices=LoginTypeChoices.choices, label=_('Login type')
    )
    status = drf_filters.BooleanFilter(label=_('Status'))
    mfa = drf_filters.ChoiceFilter(
        choices=MFAChoices.choices, label=_('MFA')
    )
    backend = drf_filters.ChoiceFilter(
        choices=get_auth_backend_choices(), label=_('Auth backend')
    )

    def filter_queryset(self, queryset):
        for param in ('ip', 'ip!', 'ip__exact', 'ip__exact!', 'ip__in', 'ip__in!'):
            values = [self.data.get(param, '')]
            if hasattr(self.data, 'getlist'):
                values = self.data.getlist(param)
            if '__in' in param:
                values = LookupFilterBackend.split_csv_values(values)
            for value in values:
                if value and not is_ip_address(value):
                    msg = _('IP address invalid: `{}`').format(value)
                    raise ValidationError({'ip': msg})
        return super().filter_queryset(queryset)

    class Meta:
        model = UserLoginLog
        fields = [
            'id', 'username', 'ip', 'city', 'type', 'backend',
            'status', 'mfa', 'user_agent',
        ]
        fields_operator = {
            'ip': ('exact', 'in'),
        }


class PasswordChangeLogFilterSet(BaseFilterSet):
    user = drf_filters.CharFilter(
        lookup_expr='iexact', label=_('User name')
    )
    actor_type = drf_filters.ChoiceFilter(
        choices=ActorTypeChoices.choices, label=_('Actor type')
    )
    change_by = drf_filters.CharFilter(
        lookup_expr='iexact', label=_('Change by')
    )
    remote_addr = drf_filters.CharFilter(
        lookup_expr='iexact', label=_('Remote address')
    )

    class Meta:
        model = PasswordChangeLog
        fields = ['id', 'user', 'change_by', 'remote_addr']


class OperateLogFilterSet(BaseFilterSet):
    resource__icontains = drf_filters.CharFilter(field_name='resource', method='filter_resource')
    user = drf_filters.CharFilter(
        lookup_expr='iexact', label=_('User name')
    )
    actor_type = drf_filters.ChoiceFilter(
        choices=ActorTypeChoices.choices, label=_('Actor type')
    )
    remote_addr = drf_filters.CharFilter(
        lookup_expr='iexact', label=_('Remote address')
    )
    resource_type = drf_filters.CharFilter(
        method='filter_resource_type', label=_('Resource type')
    )

    @staticmethod
    def filter_resource(queryset, name, value):
        query = Q(resource__icontains=value)
        for raw in ('Export all', 'Export only selected items', 'Export filtered'):
            if value.casefold() in translation.gettext(raw).casefold():
                query |= Q(resource=raw)
        return queryset.filter(query)

    @staticmethod
    def filter_resource_type(queryset, name, resource_type):
        mapper = {str(m._meta.verbose_name): m._meta.verbose_name_raw for m in apps.get_models()}
        raw_type = mapper.get(resource_type, resource_type)
        # Logs may store the English translation rather than the msgid.
        with translation.override('en'):
            english_type = translation.gettext(raw_type)
        return queryset.filter(resource_type__in=[raw_type, english_type, resource_type])

    class Meta:
        model = OperateLog
        fields = [
            'id', 'user', 'actor_type', 'action', 'resource_type', 'resource',
            'remote_addr',
        ]
        fields_operator = {
            'resource_type': ('exact',),
        }


class JobLogFilterSet(BaseFilterSet):
    creator__name = drf_filters.CharFilter(
        method='filter_creator_name', label=_("Creator name")
    )
    status = drf_filters.ChoiceFilter(
        choices=JobStatus.choices, label=_("Status")
    )
    task_id = drf_filters.UUIDFilter(label=_("Task ID"))

    @staticmethod
    def filter_creator_name(queryset: QuerySet[JobLog], name: str, value: str) -> QuerySet[JobLog]:
        return queryset.filter(
            Q(creator_display=value) | Q(creator_display__startswith=f'{value}(') |
            Q(creator_display__endswith=f'({value})') | Q(creator__name=value)
        )

    class Meta:
        model = JobLog
        fields = [
            "id", "material", "job_type", "status",
            "task_id", "creator__name",
        ]


class JobsAuditFilterSet(BaseFilterSet):
    creator__name = drf_filters.CharFilter(
        field_name="creator__name", label=_("Creator name")
    )
    is_periodic_display = drf_filters.BooleanFilter(
        field_name="is_periodic", label=_("Periodic execution")
    )

    class Meta:
        model = Job
        fields = [
            "id", "name", "args", "type", "crontab", "interval",
            "creator__name", "is_periodic_display",
        ]
