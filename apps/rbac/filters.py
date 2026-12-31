from django.utils.translation import gettext_lazy as _
from django_filters import rest_framework as filters

from common.drf.filters import BaseFilterSet
from rbac.models import Role, RoleBinding


class RoleBindingFilter(BaseFilterSet):
    user__name = filters.CharFilter(
        field_name="user__name", label=_("User name")
    )
    user__username = filters.CharFilter(
        field_name="user__username", label=_("Username")
    )
    role__name = filters.CharFilter(
        field_name="role__name", label=_("Role name")
    )

    class Meta:
        model = RoleBinding
        fields = [
            "id", "scope", "user", "user__name", "user__username",
            "role", "role__name", "org",
        ]


class RoleFilter(BaseFilterSet):
    name = filters.CharFilter(method='filter_name', label=_('Role name'))

    class Meta:
        model = Role
        fields = ('name', 'scope', 'builtin')
        fields_operator = {
            'name': ('icontains',),
        }

    @staticmethod
    def filter_name(queryset, name, value):
        builtin_ids = []
        for role in queryset.filter(builtin=True):
            if value in role.display_name:
                builtin_ids.append(role.id)
        if builtin_ids:
            builtin_qs = queryset.model.objects.filter(id__in=builtin_ids)
        else:
            builtin_qs = queryset.model.objects.none()
        queryset = queryset.filter(name__icontains=value)
        return queryset | builtin_qs
