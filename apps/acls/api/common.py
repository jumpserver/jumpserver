from django.db.models import Q
from django.utils.translation import gettext_lazy as _, pgettext_lazy
from django_filters import rest_framework as drf_filters

from common.drf.filters import BaseFilterSet, ResourceFilter
from common.utils import is_uuid


class ACLUserFilterMixin(BaseFilterSet):
    users = ResourceFilter(
        method='filter_user', label=_('User name, username or ID'),
        display_labels={
            'name': pgettext_lazy('Search field', 'User name'),
            'username': _('Username'),
            'id': _('User ID'),
        },
    )

    @staticmethod
    def filter_user(queryset, name, value):
        from users.models import User
        if not value:
            return queryset
        if is_uuid(value):
            user = User.objects.filter(id=value).first()
        else:
            q = Q(name=value) | Q(username=value)
            user = User.objects.filter(q).first()
        if not user:
            return queryset.none()
        q = queryset.model.users.get_filter_q(user)
        return queryset.filter(q).distinct()


class ACLUserAssetFilterMixin(ACLUserFilterMixin):
    assets = ResourceFilter(
        method='filter_asset', label=_('Asset name, address or ID'),
        display_labels={
            'name': _('Asset name'),
            'address': _('Asset address'),
            'id': _('Asset ID'),
        },
    )

    @staticmethod
    def filter_asset(queryset, name, value):
        from assets.models import Asset
        if not value:
            return queryset

        if is_uuid(value):
            asset = Asset.objects.filter(id=value).first()
        else:
            q = Q(name=value) | Q(address=value)
            asset = Asset.objects.filter(q).first()
        if not asset:
            return queryset.none()

        q = queryset.model.assets.get_filter_q(asset)
        return queryset.filter(q).distinct()
