from datetime import timedelta

from django.conf import settings
from django.db.models import Q, QuerySet
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy as _
from django_filters import rest_framework as filters
from rest_framework.exceptions import ValidationError

from common.drf.filters import BaseFilterSet, ResourceFilter
from common.utils import is_uuid, text_hmac_sha256
from rbac.models import Role, OrgRoleBinding, SystemRoleBinding
from users.models.user import User


class UserFilter(BaseFilterSet):
    is_active = filters.BooleanFilter(label=_('Enabled'))
    email = filters.CharFilter(method='filter_email', label=_('Email'))
    mfa_level = filters.TypedChoiceFilter(
        choices=User.MFA_LEVEL_CHOICES,
        coerce=int,
        method='filter_mfa_level',
    )
    groups = filters.CharFilter(
        field_name="groups__name", lookup_expr='iexact',
        label=_('User group name')
    )
    group_id = filters.UUIDFilter(
        field_name="groups__id", label=_('User group ID')
    )
    exclude_group_id = filters.UUIDFilter(
        field_name="groups__id", exclude=True,
        label=_('Exclude user group ID')
    )
    system_roles = ResourceFilter(
        method='filter_system_roles', label=_('System role name or ID'),
        display_labels={'name': _('System role name'), 'id': _('System role ID')},
    )
    org_roles = ResourceFilter(
        method='filter_org_roles', label=_('Org role name or ID'),
        display_labels={'name': _('Org role name'), 'id': _('Org role ID')},
    )
    is_expired = filters.BooleanFilter(
        method='filter_is_expired', label=_('Is expired')
    )
    is_valid = filters.BooleanFilter(
        method='filter_is_valid', label=_('Valid'),
        help_text=_('The user is enabled and has not expired.'),
    )
    is_password_expired = filters.BooleanFilter(
        method='filter_is_password_expired', label=_('Password expired')
    )
    is_long_time_no_login = filters.BooleanFilter(
        method='filter_long_time', label=_('Long time no login'),
        help_text=_('Includes users who have never logged in. The default period is 30 days.'),
    )
    is_never_login = filters.BooleanFilter(
        method='filter_is_never_login', label=_('Never login')
    )
    is_login_blocked = filters.BooleanFilter(
        method='filter_is_blocked', label=_('Login blocked'),
        help_text=_('Login is locked after failed password or MFA attempts.'),
    )

    class Meta:
        model = User
        fields = (
            'id', 'name', 'username', 'email',
            'system_roles', 'org_roles', 'groups', 'source',
            'mfa_level',
            'is_active', 'is_valid', 'is_expired', 'is_login_blocked',
            'group_id', 'exclude_group_id',
            'is_password_expired', 'is_long_time_no_login', 'is_never_login',
            'is_first_login',
            'ukey_sn',
        )
        filter_scopes = {
            'no_login_days': {
                'depends_on': ('is_long_time_no_login',),
                'when': True,
                'default': 30,
                'choices': tuple((days, format_lazy(_('{} days'), days)) for days in (30, 60, 90, 180)),
            },
        }

    def filter_email(self, queryset, name, value):
        q = Q(email_lookup=text_hmac_sha256(value))
        return queryset.filter(q)

    @staticmethod
    def filter_mfa_level(queryset, name, value):
        queryset = queryset.filter(**{name: value})
        if value != 0:
            return queryset

        force_level = settings.SECURITY_MFA_AUTH
        if force_level in [True, 1]:
            return queryset.none()
        if force_level == 2:
            admins = User.get_super_and_org_admins()
            return queryset.exclude(id__in=admins)
        return queryset

    def filter_is_blocked(self, queryset: QuerySet[User], name: str, value: bool) -> QuerySet[User]:
        from users.utils import LoginBlockUtil, MFABlockUtils

        usernames = set(LoginBlockUtil.get_blocked_usernames())
        usernames.update(MFABlockUtils.get_blocked_usernames())
        # Both lock types use lowercase cache keys, including for mixed-case LDAP usernames.
        queryset = queryset.alias(login_username=Lower('username'))
        if value:
            return queryset.filter(login_username__in=usernames)
        return queryset.exclude(login_username__in=usernames)

    def filter_is_password_expired(self, queryset: QuerySet[User], name: str, value: bool) -> QuerySet[User]:
        # Matches User.password_has_expired: only local users expire, after the admin or user interval.
        # Users without a date have nothing to compare, so they count as not expired.
        now = timezone.now()
        local = Q(source=User.Source.local)

        admins = User.get_super_and_org_admins()
        admins_cutoff = now - timedelta(days=int(settings.SECURITY_PASSWORD_EXPIRATION_TIME_ADMIN))
        admins_ids = admins.filter(local, date_password_last_updated__lt=admins_cutoff).values_list('id', flat=True)

        users = User.get_org_users(exclude_admins=True)
        users_cutoff = now - timedelta(days=int(settings.SECURITY_PASSWORD_EXPIRATION_TIME))
        users_ids = users.filter(local, date_password_last_updated__lt=users_cutoff).values_list('id', flat=True)

        expired = Q(id__in=admins_ids) | Q(id__in=users_ids)
        return queryset.filter(expired) if value else queryset.exclude(expired)

    def filter_long_time(self, queryset: QuerySet[User], name: str, value: bool) -> QuerySet[User]:
        if not value:
            return queryset

        raw_days = self.request.GET.get('no_login_days', 30) if self.request else 30
        try:
            no_login_days = max(int(raw_days), 0)
            cutoff_time = timezone.now() - timedelta(days=no_login_days)
        except (TypeError, ValueError, OverflowError):
            raise ValidationError({'no_login_days': [_('A valid integer is required.')]}) from None

        return queryset.filter(
            Q(last_login__lt=cutoff_time) |
            Q(last_login__isnull=True)
        )

    @staticmethod
    def filter_is_never_login(queryset, name, value):
        return queryset.filter(last_login__isnull=value)

    def filter_is_valid(self, queryset, name, value):
        if value:
            queryset = self.filter_is_expired(queryset, name, False).filter(is_active=True)
        else:
            q = Q(date_expired__lt=timezone.now()) | Q(is_active=False)
            queryset = queryset.filter(q)
        return queryset

    @staticmethod
    def filter_is_expired(queryset, name, value):
        now = timezone.now()
        if value:
            queryset = queryset.filter(date_expired__lt=now)
        else:
            queryset = queryset.filter(date_expired__gte=now)
        return queryset

    @staticmethod
    def _get_role(value):
        from rbac.builtin import BuiltinRole
        roles = BuiltinRole.get_roles()
        for role in roles.values():
            if gettext(role.name) == value:
                return role

        if is_uuid(value):
            return Role.objects.filter(id=value).first()
        else:
            return Role.objects.filter(name=value).first()

    def _filter_roles(self, queryset, value, scope):
        role = self._get_role(value)
        if not role:
            return queryset.none()

        rb_model = SystemRoleBinding if scope == Role.Scope.system.value else OrgRoleBinding
        user_ids = rb_model.objects.filter(role_id=role.id).values_list('user_id', flat=True)
        queryset = queryset.filter(id__in=user_ids).distinct()
        return queryset

    def filter_system_roles(self, queryset, name, value):
        queryset = self._filter_roles(queryset=queryset, value=value, scope=Role.Scope.system.value)
        return queryset

    def filter_org_roles(self, queryset, name, value):
        queryset = self._filter_roles(queryset=queryset, value=value, scope=Role.Scope.org.value)
        return queryset
