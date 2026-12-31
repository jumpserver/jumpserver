# -*- coding: utf-8 -*-
#
from collections import defaultdict
from collections.abc import Iterable
from itertools import batched
from uuid import UUID

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError
from django.db.models import OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Coalesce
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.fields import empty

from accounts.const import Source
from accounts.models import AccountTemplate, Account
from assets.models import Asset, DirectoryService, Node
from common.serializers import ResourceLabelsMixin
from common.serializers.fields import BitChoicesField, ObjectRelatedField
from orgs.mixins.serializers import BulkOrgResourceModelSerializer
from perms.account_alias import normalize_permission_accounts
from perms.models import ActionChoices, AssetPermission
from perms.utils.expire_soon_notice import sync_expire_soon_notice
from users.models import User, UserGroup

__all__ = ["AssetPermissionSerializer", "ActionChoicesField", "AssetPermissionListSerializer"]

ACCOUNT_BATCH_SIZE = 500


class ActionChoicesField(BitChoicesField):
    def __init__(self, **kwargs):
        super().__init__(choice_cls=ActionChoices, **kwargs)

    def to_file_representation(self, value):
        return [v['value'] for v in value]

    def to_file_internal_value(self, data):
        return data

    @property
    def default(self):
        if self._default is empty:
            return self._default
        return self.to_representation(self._default)

    @default.setter
    def default(self, value):
        self._default = value


class PermAccountsSerializer(serializers.ListField):
    child = serializers.CharField(trim_whitespace=False)

    def __init__(self, **kwargs):
        kwargs.setdefault('help_text', self.get_render_help_text())
        super().__init__(**kwargs)

    def get_render_help_text(self):
        return _('Account usernames, not account IDs. '
                 'Format ["@virtual", "root", "%template_id"], '
                 'virtual choices: @ALL, @SPEC, @USER, @ANON, @INPUT')


class PermProtocolsSerializer(serializers.ListField):
    def get_render_help_text(self):
        return _('Protocols, format ["ssh", "rdp", "vnc"] or ["all"]')


class AssetPermissionSerializer(ResourceLabelsMixin, BulkOrgResourceModelSerializer):
    users = ObjectRelatedField(queryset=User.objects, many=True, required=False, label=_('Users'))
    user_groups = ObjectRelatedField(
        queryset=UserGroup.objects, many=True, required=False, label=_('Groups')
    )
    assets = ObjectRelatedField(queryset=Asset.objects, many=True, required=False, label=_('Assets'))
    nodes = ObjectRelatedField(queryset=Node.objects, many=True, required=False, label=_('Nodes'))
    users_amount = serializers.IntegerField(read_only=True, label=_("Users amount"))
    user_groups_amount = serializers.IntegerField(read_only=True, label=_("Groups amount"))
    assets_amount = serializers.IntegerField(read_only=True, label=_("Assets amount"))
    nodes_amount = serializers.IntegerField(read_only=True, label=_("Nodes amount"))
    actions = ActionChoicesField(required=False, allow_null=True, label=_("Action"))
    is_valid = serializers.BooleanField(read_only=True, label=_("Is valid"))
    is_expired = serializers.BooleanField(read_only=True, label=_("Is expired"))
    accounts = PermAccountsSerializer(label=_("Accounts"), required=False)
    protocols = PermProtocolsSerializer(label=_("Protocols"), required=False, allow_empty=False)

    template_accounts = AccountTemplate.objects.none()

    class Meta:
        model = AssetPermission
        fields_mini = ["id", "name"]
        relation_count_fields = {
            'users_amount': 'users',
            'user_groups_amount': 'user_groups',
            'assets_amount': 'assets',
            'nodes_amount': 'nodes',
        }
        amount_fields = list(relation_count_fields)
        fields_generic = [
            "accounts", "protocols", "actions",
            "created_by", "date_created", "date_start", "date_expired", "is_active",
            "is_expired", "is_valid", "comment", "from_ticket",
            "expire_soon_notice_minutes", "expire_soon_notice_at",
        ]
        fields_small = fields_mini + fields_generic
        fields_m2m = ["users", "user_groups", "assets", "nodes", "labels"] + amount_fields
        fields = fields_mini + fields_m2m + fields_generic
        read_only_fields = [
            "created_by", "date_created", "from_ticket", "expire_soon_notice_at",
        ]
        extra_kwargs = {
            "actions": {"label": _("Action"), },
            "is_expired": {"label": _("Is expired")},
            "is_valid": {"label": _("Is valid")},
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.set_actions_field()

    def set_actions_field(self):
        actions = self.fields.get("actions")
        if not actions:
            return
        actions.default = ActionChoices.all()

    @staticmethod
    def get_all_assets(nodes: Iterable[Node], assets: Iterable[Asset]) -> QuerySet[Asset]:
        node_assets = Node.get_nodes_all_assets(*nodes, distinct=False).values('pk')
        return Asset.objects.filter(Q(pk__in=[asset.pk for asset in assets]) | Q(pk__in=node_assets))

    @staticmethod
    def _su_from_ids(
            assets: tuple[Asset, ...], templates: list[AccountTemplate],
    ) -> dict[tuple[UUID, AccountTemplate], UUID]:
        sources = {template.su_from for template in templates if template.su_from}
        if not sources:
            return {}

        enabled = Asset.objects.filter(pk__in=[asset.pk for asset in assets], platform__su_enabled=True)
        directories = DirectoryService.objects.filter(assets=OuterRef(OuterRef('pk'))).values('pk')
        result = {}
        for source in sources:
            # Match Asset.find_account in the database (including its collation):
            # the asset's own account wins, then the first directory account by PK.
            accounts = Account.objects.filter(username=source.username).order_by('pk')
            if source.secret_type:
                accounts = accounts.filter(secret_type=source.secret_type)
            local = accounts.filter(asset_id=OuterRef('pk')).values('pk')[:1]
            directory = accounts.filter(asset_id__in=directories).values('pk')[:1]
            matches = enabled.annotate(matched=Coalesce(Subquery(local), Subquery(directory)))
            for asset_id, account_id in matches.values_list('pk', 'matched'):
                if account_id is not None:
                    result[asset_id, source] = account_id
        return result

    def create_accounts(self, assets: Iterable[Asset]) -> None:
        templates = list(self.template_accounts)
        if not templates:
            return
        account_objs = []
        account_attribute = [
            'name', 'username', 'secret_type', 'secret',
            'privileged', 'is_active', 'org_id'
        ]
        for batch in batched(assets, ACCOUNT_BATCH_SIZE):
            names = defaultdict(set)
            credentials = defaultdict(set)
            existing = Account.objects.filter(asset_id__in=[asset.pk for asset in batch])
            for asset_id, name, username, kind in existing.values_list('asset_id', 'name', 'username', 'secret_type'):
                names[asset_id].add(name)
                credentials[asset_id].add((username, kind))
            su_from = self._su_from_ids(batch, templates)
            for asset in batch:
                for template in templates:
                    pair = (template.username, template.secret_type)
                    if pair in credentials[asset.pk] or template.name in names[asset.pk]:
                        continue
                    account_data = {key: getattr(template, key) for key in account_attribute}
                    account_objs.append(Account(
                        asset=asset, su_from_id=su_from.get((asset.pk, template.su_from)) if template.su_from else None,
                        source=Source.TEMPLATE, source_id=str(template.id), **account_data,
                    ))

        if account_objs:
            try:
                Account.objects.bulk_create(account_objs, batch_size=ACCOUNT_BATCH_SIZE)
            except IntegrityError:
                raise serializers.ValidationError(
                    _('Please ensure that the selected account templates use the same username.'))

    def create_account_through_template(self, nodes: Iterable[Node], assets: Iterable[Asset]) -> None:
        if not self.template_accounts:
            return
        if self.instance:
            assets = assets or self.instance.assets.all()
            nodes = nodes or self.instance.nodes.all()
        queryset = self.get_all_assets(nodes, assets)
        self.create_accounts(queryset.iterator(chunk_size=ACCOUNT_BATCH_SIZE))

    def validate_accounts(self, usernames: Iterable[str]) -> list[str]:
        template_ids = []
        account_usernames = []
        for index, username in enumerate(usernames):
            if username.startswith('%'):
                try:
                    template_id = serializers.UUIDField().run_validation(username[1:])
                except serializers.ValidationError as exc:
                    raise serializers.ValidationError({index: exc.detail}) from exc
                template_ids.append(template_id)
            else:
                account_usernames.append(username)
        # Only the source account's identity is needed to resolve su_from.
        self.template_accounts = (
            AccountTemplate.objects.filter(id__in=template_ids)
            .select_related('su_from').defer('su_from___secret', 'su_from__push_params', 'su_from__password_rules')
        )
        template_usernames = [template.username for template in self.template_accounts]
        return normalize_permission_accounts(account_usernames + template_usernames)

    @classmethod
    def setup_eager_loading(cls, queryset):
        """Perform necessary eager loading of data."""
        queryset = queryset.prefetch_related(
            "users", "user_groups", "assets", "nodes",
        )
        return queryset

    @staticmethod
    def perform_display_create(instance, **kwargs):
        # 用户
        users_to_set = User.objects.filter(
            Q(name__in=kwargs.get("users_display")) |
            Q(username__in=kwargs.get("users_display"))
        ).distinct()
        instance.users.add(*users_to_set)
        # 用户组
        user_groups_to_set = UserGroup.objects.filter(
            name__in=kwargs.get("user_groups_display")
        ).distinct()
        instance.user_groups.add(*user_groups_to_set)
        # 资产
        assets_to_set = Asset.objects.filter(
            Q(address__in=kwargs.get("assets_display")) |
            Q(name__in=kwargs.get("assets_display"))
        ).distinct()
        instance.assets.add(*assets_to_set)
        # 节点
        nodes_to_set = Node.objects.filter(
            full_value__in=kwargs.get("nodes_display")
        ).distinct()
        instance.nodes.add(*nodes_to_set)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if self.instance is None:
            attrs.setdefault(
                'date_start', AssetPermission._meta.get_field('date_start').get_default()
            )
            attrs.setdefault(
                'date_expired', AssetPermission._meta.get_field('date_expired').get_default()
            )
        try:
            sync_expire_soon_notice(self.instance, attrs)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.message_dict) from exc
        self.create_account_through_template(
            attrs.get("nodes", []),
            attrs.get("assets", [])
        )
        return attrs

    def create(self, validated_data):
        display = {
            "users_display": validated_data.pop("users_display", ""),
            "user_groups_display": validated_data.pop("user_groups_display", ""),
            "assets_display": validated_data.pop("assets_display", ""),
            "nodes_display": validated_data.pop("nodes_display", ""),
        }
        instance = super().create(validated_data)
        self.perform_display_create(instance, **display)
        return instance


class AssetPermissionListSerializer(AssetPermissionSerializer):
    class Meta(AssetPermissionSerializer.Meta):
        fields = [
            item for item in (
                AssetPermissionSerializer.Meta.fields + AssetPermissionSerializer.Meta.amount_fields
            ) if item not in ["users", "assets", "nodes", "user_groups"]
        ]

    @classmethod
    def setup_eager_loading(cls, queryset):
        # 重写父类的方法，列表时不需要预加载 m2m 关系，避免性能问题
        return queryset
