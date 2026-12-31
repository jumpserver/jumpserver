from django.db.models import QuerySet, Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_filters import rest_framework as filters

from assets.const import AllTypes, Category
from assets.filters import AssetPlatformFilterMixin, ProtocolFilter
from assets.models import Node, Asset
from common.drf.filters import BaseFilterSet, ResourceFilter
from common.utils import get_object_or_none, is_uuid
from orgs.utils import current_org
from perms.account_alias import parse_account_filter_values
from perms.models import AssetPermission, AssetPermissionQuerySet
from perms.utils.permission_scope import filter_asset_permissions, filter_node_permissions
from perms.utils.permission_user_scope import filter_group_permissions, filter_user_permissions
from users.models import User, UserGroup
from users.tree import UNGROUPED_LABEL, get_ungrouped_users


class PermedAssetFilterSet(AssetPlatformFilterMixin, BaseFilterSet):
    user_name = filters.CharFilter(
        field_name='user_custom__name', label=_('Custom Name')
    )
    user_comment = filters.CharFilter(
        field_name='user_custom__comment', label=_('Custom Comment')
    )
    platform = ResourceFilter(
        method='filter_platform', label=_('Platform name or ID'),
        display_labels={'name': _('Platform name'), 'id': _('Platform ID')},
        id_type='integer',
    )
    type = filters.ChoiceFilter(
        field_name='platform__type', choices=AllTypes.choices(),
        label=_('Platform type')
    )
    category = filters.ChoiceFilter(
        field_name='platform__category', choices=Category.choices,
        label=_('Platform category')
    )
    protocols = ProtocolFilter()
    protocols__exact = ProtocolFilter(exact=True)
    zone__exact = filters.CharFilter(field_name='zone__name', lookup_expr='iexact')
    zone = ResourceFilter(
        method='filter_zone', label=_('Zone name or ID'),
        display_labels={'name': _('Zone name'), 'id': _('Zone ID')},
    )

    class Meta:
        model = Asset
        fields = [
            'id', 'name', 'address', 'platform', 'type', 'category', 'protocols',
            'zone', 'is_active', 'connectivity', 'comment', 'user_name', 'user_comment',
        ]
        fields_operator = {
            'platform': ('exact',),
            'category': ('in',),
            'protocols': ProtocolFilter.operators,
            'zone': ('icontains', 'exact'),
        }

    @staticmethod
    def filter_zone(queryset, name, value):
        if is_uuid(value):
            return queryset.filter(zone_id=value)
        return queryset.filter(zone__name__icontains=value)


class PermissionBaseFilter(BaseFilterSet):
    is_active = filters.BooleanFilter(label=_('Enabled'))
    is_valid = filters.BooleanFilter(
        method='do_nothing', label=_('Valid'),
        help_text=_('The rule is enabled and within its validity period. Its configuration may be incomplete.'),
    )
    is_expired = filters.BooleanFilter(
        method='filter_expired', label=_('Outside validity period'),
        help_text=_('The rule has not started yet or has already expired.'),
    )
    user_id = filters.UUIDFilter(method='do_nothing', label=_('User ID'))
    username = filters.CharFilter(method='do_nothing', label=_('Username'))
    user_group_id = filters.UUIDFilter(
        method='do_nothing', label=_('User group ID')
    )
    user_group = filters.CharFilter(
        field_name='user_groups__name', method='do_nothing',
        label=_('User group name')
    )
    inherited_help = _(
        'This scope applies to all user, asset and node filters. '
        'Grants can be inherited from user groups or parent nodes.'
    )
    all = filters.BooleanFilter(
        method='do_nothing', label=_('Include inherited grants'), help_text=inherited_help,
    )
    include_inherited = filters.BooleanFilter(
        method='do_nothing', label=_('Include inherited grants'), help_text=inherited_help,
    )

    class Meta:
        fields = (
            'user_id', 'username', 'user_group_id', 'user_group', 'name',
            'all', 'include_inherited', 'is_valid', 'is_expired',
        )

    @property
    def qs(self):
        qs = super().qs
        qs = self.filter_valid(qs)
        qs = self.filter_user(qs)
        qs = self.filter_user_group(qs)
        return qs

    @staticmethod
    def filter_expired(queryset, name, is_expired):
        now = timezone.now()
        if is_expired:
            queryset = queryset.filter(Q(date_start__gt=now) | Q(date_expired__lt=now))
        else:
            queryset = queryset.filter(Q(date_start__lt=now) & Q(date_expired__gt=now))
        return queryset

    def filter_valid(self, queryset):
        is_valid = self.get_query_param('is_valid')
        if is_valid is None:
            return queryset

        if is_valid:
            queryset = queryset.valid()
        else:
            queryset = queryset.invalid()
        return queryset

    def filter_user(self, queryset):
        is_query_all = self.get_query_param(
            'include_inherited', self.get_query_param('all', True)
        )
        user_id = self.get_query_param('user_id')
        username = self.get_query_param('username')

        if user_id:
            user = get_object_or_none(User, pk=user_id)
        elif username:
            user = get_object_or_none(User, username=username)
        else:
            return queryset
        if not user:
            return queryset.none()

        if not is_query_all:
            queryset = queryset.filter(users=user)
            return queryset
        groups = list(user.groups.all().values_list('id', flat=True))

        user_asset_perm_ids = AssetPermission.objects.filter(users=user).distinct().values_list('id', flat=True)
        group_asset_perm_ids = AssetPermission.objects.filter(user_groups__in=groups).distinct().values_list('id',
                                                                                                             flat=True)

        asset_perm_ids = {*user_asset_perm_ids, *group_asset_perm_ids}

        queryset = queryset.filter(
            id__in=asset_perm_ids
        ).distinct()
        return queryset

    def filter_user_group(self, queryset):
        user_group_id = self.get_query_param('user_group_id')
        user_group_name = self.get_query_param('user_group')

        if user_group_id:
            group = get_object_or_none(UserGroup, pk=user_group_id)
        elif user_group_name:
            group = get_object_or_none(UserGroup, name=user_group_name)
        else:
            return queryset
        if not group:
            return queryset.none()
        queryset = queryset.filter(user_groups=group)
        return queryset


class AssetPermissionFilter(PermissionBaseFilter):
    # Tree selection and normal search filters can target the same resource
    # type. Keep these parameters independent and out of the search metadata.
    permission_target = filters.ChoiceFilter(
        method='filter_tree_target', choices=(
            ('node', _('Node')), ('asset', _('Asset')), ('user', _('User')),
            ('user_group', _('User group')), ('ungrouped_users', UNGROUPED_LABEL),
        ),
    )
    permission_target_id = filters.UUIDFilter(method='do_nothing')
    permission_scope = filters.ChoiceFilter(
        method='do_nothing',
        choices=(('direct', _('Direct')), ('effective', _('Include inherited permissions')), ('total', _('Total'))),
    )
    ungrouped_users = filters.BooleanFilter(
        method='filter_ungrouped_users', label=UNGROUPED_LABEL
    )
    is_effective = filters.BooleanFilter(
        method='do_nothing', label=_('Effective'),
        help_text=_('The rule is valid and specifies who can access which assets and what actions they can perform.'),
    )
    node_id = filters.UUIDFilter(method='do_nothing', label=_('Node ID'))
    node_name = filters.CharFilter(
        method='do_nothing', label=_('Node name')
    )
    asset_id = filters.UUIDFilter(method='do_nothing', label=_('Asset ID'))
    asset_name = filters.CharFilter(
        field_name='assets__name', method='do_nothing',
        label=_('Asset name')
    )
    address = filters.CharFilter(method='do_nothing', label=_('Asset address'))
    accounts = filters.CharFilter(
        method='do_nothing', label=_('Authorized accounts'),
        help_text=_('Matches rules granting access to the specified accounts or to all accounts.'),
    )
    is_no_resource = filters.BooleanFilter(
        method='filter_no_resource', label=_('Incomplete rule'),
        help_text=_('The rule is missing users or groups, assets or nodes, or allowed actions.'),
    )

    class Meta:
        model = AssetPermission
        fields = (
            'id', 'name', 'all', 'include_inherited',
            'user_id', 'username', 'user_group_id', 'user_group', 'ungrouped_users',
            'node_id', 'node_name', 'asset_id', 'asset_name',
            'address', 'accounts',
            'is_active', 'is_valid', 'is_expired',
            'is_effective', 'is_no_resource', 'from_ticket',
        )
        fields_operator = {
            'accounts': ('in',),
        }
        # One switch affects all three lookups. Group lookups and the sidebar
        # permission_target have their own semantics and ignore this switch.
        filter_scopes = {
            'all': {
                'depends_on': ('username', 'user_id', 'asset_name', 'asset_id', 'address', 'node_name', 'node_id'),
                'aliases': ('include_inherited',),
                'default': True,
                'choices': ((True, _('Include inherited grants')), (False, _('Direct grants only'))),
            },
        }

    def filter_tree_target(
        self, queryset: QuerySet[AssetPermission], name: str, value: str,
    ) -> QuerySet[AssetPermission]:
        data = self.form.cleaned_data
        pk = data.get('permission_target_id')
        scope = data.get('permission_scope') or 'effective'
        if not pk:
            return queryset.none()
        if value == 'node':
            node = Node.objects.filter(pk=pk).only('pk', 'org_id', 'key').first()
            return filter_node_permissions(queryset, node, scope) if node else queryset.none()
        if value == 'asset':
            asset = Asset.objects.filter(pk=pk).only('pk', 'org_id').first()
            return filter_asset_permissions(queryset, asset, scope) if asset else queryset.none()
        if value == 'user_group':
            group = UserGroup.objects.filter(pk=pk).only('pk', 'org_id').first()
            return filter_group_permissions(queryset, group, scope) if group else queryset.none()
        if value == 'user':
            user = User.objects.filter(pk=pk).only('pk').first()
            return filter_user_permissions(queryset, user, scope) if user else queryset.none()
        if value == 'ungrouped_users' and str(pk) == str(current_org.id):
            return self.filter_ungrouped_users(queryset, name, True)
        return queryset.none()

    @staticmethod
    def filter_ungrouped_users(queryset, name, value):
        if not value:
            return queryset
        return queryset.filter(users__in=get_ungrouped_users()).distinct()

    @property
    def qs(self):
        qs = super().qs
        qs = self.filter_effective(qs)
        qs = self.filter_asset(qs)
        qs = self.filter_node(qs)
        qs = self.filter_accounts(qs)
        qs = qs.distinct()
        return qs

    def filter_accounts(self, queryset: AssetPermissionQuerySet) -> AssetPermissionQuerySet:
        accounts = self.get_query_param('accounts')
        if not accounts:
            return queryset
        parsed = parse_account_filter_values(accounts)
        if not parsed:
            return queryset
        return queryset.filter_by_accounts(parsed)

    def filter_node(self, queryset: QuerySet):
        is_query_all = self.get_query_param(
            'include_inherited', self.get_query_param('all', True)
        )
        node_id = self.get_query_param('node_id')
        node_name = self.get_query_param('node_name')
        if node_id:
            _nodes = Node.objects.filter(pk=node_id)
        elif node_name:
            _nodes = Node.objects.filter(value=node_name)
        else:
            return queryset
        node = _nodes.first()
        if node is None:
            return queryset.none()

        if not is_query_all:
            queryset = queryset.filter(nodes=node)
            return queryset
        nodeids = node.get_ancestors(with_self=True).values_list('id', flat=True)
        nodeids = list(nodeids)

        queryset = queryset.filter(nodes__in=nodeids)
        return queryset

    def filter_asset(self, queryset):
        is_query_all = self.get_query_param(
            'include_inherited', self.get_query_param('all', True)
        )
        asset_id = self.get_query_param('asset_id')
        asset_name = self.get_query_param('asset_name')
        address = self.get_query_param('address')

        if asset_id:
            assets = Asset.objects.filter(pk=asset_id)
        elif asset_name:
            assets = Asset.objects.filter(name=asset_name)
        elif address:
            assets = Asset.objects.filter(address=address)
        else:
            return queryset
        asset_ids = list(assets.values_list('id', flat=True))
        if not asset_ids:
            return queryset.none()

        if not is_query_all:
            queryset = queryset.filter(assets__in=asset_ids)
            return queryset
        inherit_all_node_keys = set()
        inherit_node_keys = set(assets.values_list('nodes__key', flat=True))

        for key in inherit_node_keys:
            ancestor_keys = Node.get_node_ancestor_keys(key, with_self=True)
            inherit_all_node_keys.update(ancestor_keys)

        inherit_all_node_ids = Node.objects.filter(key__in=inherit_all_node_keys).values_list('id', flat=True)
        inherit_all_node_ids = list(inherit_all_node_ids)

        qs1_ids = queryset.filter(assets__in=asset_ids).distinct().values_list('id', flat=True)
        qs2_ids = queryset.filter(nodes__in=inherit_all_node_ids).distinct().values_list('id', flat=True)
        qs_ids = list(qs1_ids) + list(qs2_ids)
        qs = queryset.filter(id__in=qs_ids)
        return qs

    @staticmethod
    def filter_no_resource(queryset, name, value):
        not_have_user_q = Q(users__isnull=True) & Q(user_groups__isnull=True)
        not_have_asset_q = Q(assets__isnull=True) & Q(nodes__isnull=True)
        not_have_action_q = Q(actions=0)
        q = not_have_user_q | not_have_asset_q | not_have_action_q

        if value:
            queryset = queryset.filter(q)
        else:
            queryset = queryset.exclude(q)
        return queryset

    def filter_effective(self, queryset):
        is_effective = self.get_query_param('is_effective')
        if is_effective is None:
            return queryset

        if is_effective:
            have_user_q = Q(users__isnull=False) | Q(user_groups__isnull=False)
            have_asset_q = Q(assets__isnull=False) | Q(nodes__isnull=False)
            have_action_q = Q(actions__gt=0)

            valid_ids = AssetPermission.objects.valid().values_list('pk', flat=True)
            queryset = queryset.filter(have_user_q & have_asset_q & have_action_q)
            queryset = queryset.filter(pk__in=valid_ids)
        else:
            not_have_user_q = Q(users__isnull=True) & Q(user_groups__isnull=True)
            not_have_asset_q = Q(assets__isnull=True) & Q(nodes__isnull=True)
            not_have_action_q = Q(actions=0)

            invalid_ids = AssetPermission.objects.invalid().values_list('pk', flat=True)
            condition_q = not_have_user_q | not_have_asset_q | not_have_action_q | Q(pk__in=invalid_ids)
            queryset = queryset.filter(condition_q)
        return queryset
