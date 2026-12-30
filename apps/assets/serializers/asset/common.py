# -*- coding: utf-8 -*-
#


from django.db.models import F, Q
from django.db.transaction import atomic
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.validators import UniqueTogetherValidator

from accounts.models import Account
from accounts.serializers import AccountSerializer
from assets.clickhouse import (
    CLICKHOUSE_HTTP_DEFAULT_PORT, CLICKHOUSE_HTTP_PROTOCOL,
)
from common.const import UUID_PATTERN
from common.serializers import (
    WritableNestedModelSerializer, SecretReadableMixin,
    AdaptedBulkListSerializer, CommonModelSerializer, MethodSerializer, ResourceLabelsMixin
)
from common.serializers.common import DictSerializer
from common.serializers.fields import LabeledChoiceField, ObjectRelatedField
from django.utils.translation import gettext
from labels.models import Label
from orgs.mixins.serializers import BulkOrgResourceModelSerializer
from orgs.models import Organization
from orgs.utils import current_org
from users.models import User
from ..automations.base import AssetReportTaskSerializer
from ...const import Category, AllTypes, DatabaseTypes, ExtraAddressType
from ...models import Asset, Node, Platform, Protocol, Host, Device, Database, Cloud, Web, Custom
from ...validators import parse_extra_address, validate_asset_address

__all__ = [
    'AssetSerializer', 'AssetSimpleSerializer', 'MiniAssetSerializer',
    'AssetTaskSerializer', 'AssetsTaskSerializer', 'AssetProtocolsSerializer',
    'AssetDetailSerializer', 'DetailMixin', 'AssetAccountSerializer',
    'AccountSecretSerializer', 'AssetProtocolsPermsSerializer', 'AssetLabelSerializer',
    'SyncPlatformProtocolsSerializer', 'AssetProtocolOptionsSerializer',
]


class SyncPlatformProtocolsSerializer(serializers.Serializer):
    platform_id = serializers.IntegerField()


class AssetProtocolOptionsSerializer(serializers.Serializer):
    assets = serializers.ListField(child=serializers.UUIDField(), default=list)
    nodes = serializers.ListField(child=serializers.UUIDField(), default=list)


class AssetProtocolsSerializer(serializers.ModelSerializer):
    port = serializers.IntegerField(required=True, allow_null=True, max_value=65535, min_value=0)

    def validate(self, attrs):
        if attrs.get('name') in (CLICKHOUSE_HTTP_PROTOCOL, 'svnc') and not attrs.get('port'):
            raise serializers.ValidationError({'port': _('Port must be between 1 and 65535.')})
        return attrs

    def get_render_help_text(self):
        if self.parent and self.parent.many:
            return _('Protocols, format is ["protocol/port"]')
        else:
            return _('Protocol, format is name/port')

    def to_file_representation(self, data):
        return '{name}/{port}'.format(**data)

    def to_file_internal_value(self, data):
        name, port = data.split('/')
        return {'name': name, 'port': port}

    class Meta:
        model = Protocol
        fields = ['name', 'port']


class AssetProtocolsPermsSerializer(AssetProtocolsSerializer):
    class Meta(AssetProtocolsSerializer.Meta):
        fields = AssetProtocolsSerializer.Meta.fields + ['public', 'setting']


class AssetLabelSerializer(serializers.ModelSerializer):
    class Meta:
        model = Label
        fields = ['id', 'name', 'value']
        extra_kwargs = {
            # 取消默认唯一键的校验
            'id': {'validators': []},
            'name': {'required': False},
            'value': {'required': False},
        }


class AssetPlatformSerializer(serializers.ModelSerializer):
    class Meta:
        model = Platform
        fields = ['id', 'name']
        extra_kwargs = {
            'name': {'required': False}
        }


class AssetAccountSerializer(AccountSerializer):
    add_org_fields = False
    asset = serializers.PrimaryKeyRelatedField(queryset=Asset.objects, required=False, write_only=True)
    clone_id = None

    def validate_push_now(self, value):
        request = self.context.get('request')
        if not request or not request.user.has_perm('accounts.push_account'):
            return False
        return value

    def to_internal_value(self, data):
        # 导入时，data有时为str
        if isinstance(data, str):
            return super().to_internal_value(data)

        clone_id = data.pop('id', None)
        ret = super().to_internal_value(data)
        self.clone_id = clone_id
        return ret

    def set_secret(self, attrs):
        _id = self.clone_id
        if not _id:
            return attrs

        account = Account.objects.get(id=_id)
        attrs['secret'] = account.secret
        return attrs

    def validate(self, attrs):
        attrs = super().validate(attrs)
        return self.set_secret(attrs)

    def get_render_help_text(self):
        return _('Accounts, format [{"name": "x", "username": "x", "secret": "x", "secret_type": "password"}]')

    class Meta(AccountSerializer.Meta):
        fields = [
            f for f in AccountSerializer.Meta.fields
            if f not in [
                'spec_info', 'connectivity', 'labels', 'created_by',
                'date_update', 'date_created'
            ]
        ]
        extra_kwargs = {
            **AccountSerializer.Meta.extra_kwargs,
        }


class AccountSecretSerializer(SecretReadableMixin, CommonModelSerializer):
    class Meta:
        model = Account
        fields = [
            'name', 'username', 'privileged', 'secret_type', 'secret',
        ]
        extra_kwargs = {
            'secret': {'write_only': False},
        }


class NodeDisplaySerializer(serializers.ListField):
    def get_render_help_text(self):
        return _('Node path, format ["/org_name/node_name"], if node not exist, will create it')

    def to_internal_value(self, data):
        return data

    def to_representation(self, data):
        return data


class AssetBulkListSerializer(AdaptedBulkListSerializer):
    @atomic
    def create(self, validated_data):
        assets = []
        for row, attrs in zip(self.initial_data, validated_data, strict=True):
            # Nested protocols are saved from the child serializer's original input.
            self.child.initial_data = row
            assets.append(self.child.create(attrs))
        return assets


class ExtraAddressesField(serializers.DictField):
    def to_internal_value(self, data: dict[str, object]) -> dict[str, str]:
        value = super().to_internal_value(data)
        result = {}
        for raw_address, address_type in value.items():
            address = str(parse_extra_address(raw_address))
            if address in result:
                raise serializers.ValidationError(_('Invalid address'))
            result[address] = ExtraAddressType.normalize(address_type)
        return result

    def to_representation(self, value: dict[str, object]) -> dict[str, str]:
        return {address: ExtraAddressType.normalize(kind) for address, kind in value.items()}


class AssetSerializer(BulkOrgResourceModelSerializer, ResourceLabelsMixin, WritableNestedModelSerializer):
    icon_url = serializers.ReadOnlyField()
    extra_addresses = ExtraAddressesField(
        label=_('Secondary addresses'), required=False,
        help_text=_(
            'Enter an IP address or domain name. Missing or unknown types default to Standard address. '
            'Connections use the primary address only.'
        ),
    )
    category = LabeledChoiceField(choices=Category.choices, read_only=True, label=_('Category'))
    type = LabeledChoiceField(choices=AllTypes.choices(), read_only=True, label=_('Type'))
    protocols = AssetProtocolsSerializer(many=True, required=False, label=_('Protocols'))
    accounts = AssetAccountSerializer(many=True, required=False, allow_null=True, write_only=True, label=_('Accounts'))
    nodes_display = NodeDisplaySerializer(read_only=False, required=False, label=_("Node path"))
    auto_config = serializers.DictField(read_only=True, label=_('Auto info'))
    platform = ObjectRelatedField(queryset=Platform.objects, required=True, label=_('Platform'),
                                  attrs=('id', 'name', 'type'))
    accounts_amount = serializers.IntegerField(read_only=True, label=_('Accounts amount'))
    owner = ObjectRelatedField(
        queryset=User.objects, required=False, allow_null=True,
        attrs=('id', 'name', 'username'), label=_('Asset owner'),
    )

    class Meta:
        model = Asset
        relation_count_fields = {
            'accounts_amount': 'accounts',
        }
        amount_fields = list(relation_count_fields)
        fields_fk = ['zone', 'platform']
        fields_mini = ['id', 'name', 'address', 'icon_url'] + fields_fk
        fields_small = fields_mini + ['owner', 'is_active', 'comment']
        fields_m2m = [
            'nodes', 'labels', 'protocols',
            'nodes_display', 'accounts',
            'directory_services',
        ]
        read_only_fields = amount_fields + [
            'category', 'type', 'connectivity', 'auto_config',
            'date_verified', 'date_last_login', 'created_by', 'date_created', 'date_updated',
        ]
        fields = fields_small + ['extra_addresses'] + fields_fk + fields_m2m + read_only_fields
        fields_unexport = ['auto_config', 'icon_url']
        extra_kwargs = {
            'auto_config': {'label': _('Auto info')},
            'name': {'label': _("Name"), 'initial': 'Asset name'},
            'address': {'label': _('Address')},
            'nodes_display': {'label': _('Node path')},
            'nodes': {'allow_empty': True, 'label': _("Nodes")},
            'directory_services': {
                'required': False,
                'allow_empty': True,
                'default': list, 'label': _("Directory service")
            },
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._init_field_choices()

    def get_unique_together_validators(self) -> list[UniqueTogetherValidator]:
        validators = super().get_unique_together_validators()
        # DRF uses the subclass queryset, but asset names are unique across all types in an org.
        for validator in validators:
            if validator.fields == ('org_id', 'name'):
                validator.queryset = Asset.objects.all()
        return validators

    def validate_address(self, value):
        validate_asset_address(value)
        return value

    def validate_owner(self, value):
        if value is None:
            return value
        org_id = getattr(self.instance, 'org_id', None) or current_org.id
        if org_id == Organization.ROOT_ID:
            raise serializers.ValidationError(_('Select an organization before assigning an asset owner.'))
        org = Organization.get_instance(org_id)
        if not value.is_valid or value.is_service_account or not User.get_org_users(org).filter(pk=value.pk).exists():
            raise serializers.ValidationError(_('The asset owner must be an active user in the asset organization.'))
        return value

    def to_internal_value(self, data):
        accounts = serializers.empty
        if isinstance(data, dict) and 'accounts' in data:
            data = data.copy()
            accounts = data.pop('accounts')

        validated_data = super().to_internal_value(data)
        request = self.context.get('request')
        can_add_account = request and request.user.has_perm('accounts.add_account')
        if accounts is not serializers.empty and can_add_account:
            # Accounts need the asset instance, so validate and save them after
            # the asset itself has been created or updated.
            validated_data['accounts'] = accounts
        return validated_data

    def update_or_create_reverse_relations(self, instance, reverse_relations):
        if 'protocols' in reverse_relations:
            # Protocol inputs have name/port only. Reuse this asset's SVNC rows across ordinary edits.
            endpoints = self.get_initial().get('protocols') or []
            svnc_rows = Protocol.objects.filter(asset=instance, name='svnc').order_by('pk').values_list(
                'pk', flat=True,
            ).iterator()
            for endpoint in endpoints:
                endpoint.pop('id', None)
                endpoint.pop('pk', None)
                if endpoint['name'] == 'svnc':
                    endpoint['pk'] = next(svnc_rows, None)
        super().update_or_create_reverse_relations(instance, reverse_relations)

    @staticmethod
    def _get_protocols_required_default(platform):
        platform_protocols = [
            p for p in platform.protocols.all()
            if p.name != 'svnc' or Platform.supports_svnc(platform.category, platform.type)
        ]
        protocols_default = [p for p in platform_protocols if p.default]
        protocols_required = [p for p in platform_protocols if p.required or p.primary]
        return protocols_required, protocols_default

    def _set_protocols_default(self):
        if not hasattr(self, 'initial_data'):
            return
        protocols = self.initial_data.get('protocols')
        if protocols is not None:
            return
        if getattr(self, 'instance', None):
            return

        platform = self._asset_platform
        protocols_required, protocols_default = self._get_protocols_required_default(platform)
        protocol_map = {str(protocol.id): protocol for protocol in protocols_required + protocols_default}
        protocols = list(protocol_map.values())
        protocols_data = [{'name': p.name, 'port': p.port} for p in protocols]
        if any(p.name == DatabaseTypes.CLICKHOUSE for p in protocols):
            protocols_data.append({
                'name': CLICKHOUSE_HTTP_PROTOCOL,
                'port': CLICKHOUSE_HTTP_DEFAULT_PORT,
            })
        self.initial_data['protocols'] = protocols_data

    def _init_field_choices(self):
        request = self.context.get('request')
        if not request:
            return
        category = request.path.strip('/').split('/')[-1].rstrip('s')
        field_category = self.fields.get('category')
        if not field_category:
            return
        field_category.choices = Category.filter_choices(category)
        field_type = self.fields.get('type')
        if not field_type:
            return
        field_type.choices = AllTypes.filter_choices(category)

    @classmethod
    def setup_eager_loading(cls, queryset):
        """ Perform necessary eager loading of data. """
        queryset = queryset.select_related('owner').prefetch_related('zone', 'nodes', 'protocols', 'directory_services') \
            .prefetch_related('platform', 'platform__automation') \
            .annotate(category=F("platform__category")) \
            .annotate(type=F("platform__type"))
        return queryset

    @staticmethod
    def perform_nodes_display_create(instance, nodes_display):
        if not nodes_display:
            return
        nodes_to_set = []
        for full_value in nodes_display:
            if not full_value.startswith('/'):
                full_value = '/' + instance.org.name + '/' + full_value
            node = Node.objects.filter(full_value=full_value).first()
            if node:
                nodes_to_set.append(node)
            else:
                node = Node.create_node_by_full_value(full_value)
            nodes_to_set.append(node)
        instance.nodes.set(nodes_to_set)

    @property
    def _asset_platform(self):
        platform_data = getattr(self, 'initial_data', {}).get('platform')
        if not platform_data and self.instance:
            platform = self.instance.platform
        else:
            try:
                platform = self.fields['platform'].to_internal_value(platform_data)
            except serializers.ValidationError as exc:
                raise serializers.ValidationError({gettext('Platform'): exc.detail})

        if not platform:
            raise serializers.ValidationError({gettext('Platform'): _("Platform not exist")})
        return platform

    def validate_zone(self, value):
        platform = self._asset_platform
        if platform.gateway_enabled:
            return value
        else:
            return None

    def validate_nodes(self, nodes):
        if nodes:
            return nodes
        nodes_display = self.initial_data.get('nodes_display')
        if nodes_display:
            return nodes
        default_node = Node.org_root()
        request = self.context.get('request')
        if not request:
            return [default_node]
        node_id = request.query_params.get('node_id')
        if not node_id:
            return [default_node]
        nodes = Node.objects.filter(id=node_id)
        return nodes

    def is_valid(self, raise_exception=False):
        self._set_protocols_default()
        return super().is_valid(raise_exception=raise_exception)

    def validate_protocols(self, protocols_data):
        # 目的是去重
        protocols_data_map = {p['name']: p for p in protocols_data}
        for p in protocols_data:
            port = p.get('port', 0)
            if port is None or port < 0 or port > 65535:
                error = p['name'] + ': ' + _("port out of range (0-65535)")
                raise serializers.ValidationError(error)

        platform = self._asset_platform
        if 'svnc' in protocols_data_map:
            existing = (isinstance(self.instance, Asset) and self.instance.platform_id == platform.pk
                        and self.instance.protocols.filter(name='svnc').exists())
            if not platform.allows_asset_svnc(platform.protocols.filter(name='svnc').first(),
                                              already_configured=existing):
                raise serializers.ValidationError(_('Enable SVNC on the asset platform first.'))
        if CLICKHOUSE_HTTP_PROTOCOL in protocols_data_map:
            if (DatabaseTypes.CLICKHOUSE not in protocols_data_map
                    or not platform.protocols.filter(name=DatabaseTypes.CLICKHOUSE).exists()):
                raise serializers.ValidationError(_("ClickHouse HTTP requires the ClickHouse Native protocol."))
            if sum(p['name'] == CLICKHOUSE_HTTP_PROTOCOL for p in protocols_data) > 1:
                raise serializers.ValidationError(_("Only one ClickHouse HTTP port is allowed."))

        protocols_required, __ = self._get_protocols_required_default(platform)
        protocols_not_found = [p.name for p in protocols_required if p.name not in protocols_data_map]
        if protocols_not_found:
            raise serializers.ValidationError({
                'protocols': _("Protocol is required: {}").format(', '.join(protocols_not_found))
            })
        return protocols_data_map.values()

    def validate_platform(self, platform_data):
        check_models = {Host, Device, Database, Cloud, Web, Custom}
        if self.Meta.model not in check_models:
            return platform_data
        model_name = self.Meta.model.__name__.lower()
        if model_name != platform_data.category:
            raise serializers.ValidationError({
                'platform': f"Platform does not match: {platform_data.name}"
            })
        return platform_data

    @staticmethod
    def update_account_su_from(accounts, include_su_from_accounts):
        if not include_su_from_accounts:
            return
        name_map = {account.name: account for account in accounts}
        username_secret_type_map = {
            (account.username, account.secret_type): account for account in accounts
        }

        for name, username_secret_type in include_su_from_accounts.items():
            account = name_map.get(name)
            if not account:
                continue
            su_from_account = username_secret_type_map.get(username_secret_type)
            if su_from_account:
                account.su_from = su_from_account
                account.save()

    @staticmethod
    def prepare_accounts_data(accounts_data, asset):
        from accounts.models import AccountTemplate
        if not accounts_data:
            return [], {}, []

        if not isinstance(accounts_data, (list, tuple)) or not all(
                isinstance(data, dict) for data in accounts_data
        ):
            raise serializers.ValidationError({'accounts': _("Invalid data")})

        prepared_data = []
        account_lookups = []
        su_from_name_username_secret_type_map = {}
        for raw_data in accounts_data:
            data = raw_data.copy()
            data['asset'] = asset.id
            name = data.get('name')
            su_from = data.pop('su_from', None)
            template_id = data.get('template', None)
            template = None
            if template_id:
                if isinstance(template_id, AccountTemplate):
                    template = template_id
                else:
                    template = AccountTemplate.objects.get(id=template_id)
                template.push_params = data.pop('push_params', {})
                data['params'] = template.push_params
                if template.su_from:
                    su_from_name_username_secret_type_map[template.name] = (
                        template.su_from.username, template.su_from.secret_type
                    )
            elif isinstance(su_from, dict):
                su_from = Account.objects.get(id=su_from.get('id'))
                su_from_name_username_secret_type_map[name] = (
                    su_from.username, su_from.secret_type
                )

            lookup_data = template or data
            account_lookups.append({
                'name': getattr(lookup_data, 'name', None) or data.get('name'),
                'username': getattr(lookup_data, 'username', None) or data.get('username'),
                'secret_type': (
                    getattr(lookup_data, 'secret_type', None) or
                    data.get('secret_type', 'password')
                ),
                'name_provided': bool(template or raw_data.get('name')),
            })
            prepared_data.append(data)

        return prepared_data, su_from_name_username_secret_type_map, account_lookups

    def accounts_create(self, accounts_data, asset):
        accounts_data, su_from_map, __ = self.prepare_accounts_data(accounts_data, asset)
        if not accounts_data:
            return

        s = AssetAccountSerializer(data=accounts_data, many=True, context=self.context)
        s.is_valid(raise_exception=True)
        accounts = s.save()
        self.update_account_su_from(accounts, su_from_map)

    def accounts_update(self, accounts_data, asset):
        accounts_data, su_from_map, account_lookups = self.prepare_accounts_data(
            accounts_data, asset
        )
        accounts = []
        for data, lookup in zip(accounts_data, account_lookups):
            filters = Q()
            if lookup['name']:
                filters |= Q(name=lookup['name'])
            if lookup['username']:
                filters |= Q(
                    username=lookup['username'],
                    secret_type=lookup['secret_type'],
                )

            account = asset.accounts.filter(filters).first() if filters else None
            if account and not lookup['name_provided']:
                data['name'] = account.name

            serializer = AssetAccountSerializer(
                instance=account,
                data=data,
                partial=account is not None,
                context=self.context,
            )
            serializer.is_valid(raise_exception=True)
            accounts.append(serializer.save())

        self.update_account_su_from(accounts, su_from_map)

    @atomic
    def create(self, validated_data):
        nodes_display = validated_data.pop('nodes_display', '')
        accounts_data = validated_data.pop('accounts', None)
        instance = super().create(validated_data)
        self.accounts_create(accounts_data, instance)
        self.perform_nodes_display_create(instance, nodes_display)
        return instance

    @staticmethod
    def sync_platform_protocols(instance, old_platform):
        platform = instance.platform

        if old_platform.pk == platform.pk:
            return

        platform_protocols = {p.name: p for p in platform.protocols.all()}
        if not platform.allows_asset_svnc(platform_protocols.get('svnc')):
            platform_protocols.pop('svnc', None)
        asset_protocols = Protocol.objects.filter(asset=instance)
        protocols = set(asset_protocols.values_list('name', flat=True))
        if 'svnc' in protocols and 'svnc' not in platform_protocols:
            asset_protocols.filter(name='svnc').delete()
        objs = [
            Protocol(name=p.name, port=p.port, asset_id=instance.pk)
            for p in platform_protocols.values() if p.auto_assign_to_assets and p.name not in protocols
        ]
        Protocol.objects.bulk_create(objs)

    @atomic
    def update(self, instance, validated_data):
        old_platform = instance.platform
        nodes_display = validated_data.pop('nodes_display', '')
        accounts_data = validated_data.pop('accounts', None)
        instance = super().update(instance, validated_data)
        self.sync_platform_protocols(instance, old_platform)
        self.accounts_update(accounts_data, instance)
        self.perform_nodes_display_create(instance, nodes_display)
        return instance


class DetailMixin(serializers.Serializer):
    accounts = AssetAccountSerializer(many=True, required=False, label=_('Accounts'))
    spec_info = MethodSerializer(label=_('Spec info'), read_only=True)
    gathered_info = MethodSerializer(label=_('Gathered info'), read_only=True)
    auto_config = serializers.DictField(read_only=True, label=_('Auto info'))

    @staticmethod
    def get_auto_config(obj) -> dict:
        return obj.auto_config

    @staticmethod
    def get_gathered_info(obj) -> dict:
        return obj.gathered_info

    @staticmethod
    def get_spec_info(obj) -> dict:
        return obj.spec_info

    def get_instance(self):
        request = self.context.get('request')
        if not self.instance and UUID_PATTERN.findall(request.path):
            pk = UUID_PATTERN.findall(request.path)[0]
            self.instance = Asset.objects.filter(id=pk).first()
        return self.instance

    def get_field_names(self, declared_fields, info):
        names = super().get_field_names(declared_fields, info)
        names.extend([
            'accounts', 'gathered_info', 'spec_info', 'auto_config',
        ])
        return names

    def get_category(self):
        request = self.context.get('request')
        if request.query_params.get('category'):
            category = request.query_params.get('category')
        else:
            instance = self.get_instance()
            category = instance.category if instance else 'host'
        return category

    def get_gathered_info_serializer(self):
        category = self.get_category()
        from .info.gathered import category_gathered_serializer_map
        serializer_cls = category_gathered_serializer_map.get(category, DictSerializer)
        return serializer_cls()

    def get_spec_info_serializer(self):
        category = self.get_category()
        from .info.spec import category_spec_serializer_map
        serializer_cls = category_spec_serializer_map.get(category, DictSerializer)
        return serializer_cls()


class AssetDetailSerializer(DetailMixin, AssetSerializer):
    pass


class MiniAssetSerializer(serializers.ModelSerializer):
    @classmethod
    def setup_eager_loading(cls, queryset):
        return queryset.select_related('platform')

    class Meta:
        model = Asset
        fields = AssetSerializer.Meta.fields_mini


class AssetSimpleSerializer(serializers.ModelSerializer):
    class Meta:
        model = Asset
        fields = [
            'id', 'name', 'address', 'port',
            'connectivity', 'date_verified'
        ]


class AssetsTaskSerializer(AssetReportTaskSerializer):
    ACTION_CHOICES = (
        ('refresh', 'refresh'),
        ('test', 'test'),
    )
    task = serializers.CharField(read_only=True)
    action = serializers.ChoiceField(choices=ACTION_CHOICES, write_only=True)
    assets = serializers.PrimaryKeyRelatedField(
        queryset=Asset.objects, required=False, allow_empty=True, many=True
    )


class AssetTaskSerializer(AssetsTaskSerializer):
    ACTION_CHOICES = tuple(list(AssetsTaskSerializer.ACTION_CHOICES) + [
        ('push_system_user', 'push_system_user'),
        ('test_system_user', 'test_system_user')
    ])
    action = serializers.ChoiceField(choices=ACTION_CHOICES, write_only=True)
    asset = serializers.PrimaryKeyRelatedField(
        queryset=Asset.objects, required=False, allow_empty=True, many=False
    )
    accounts = serializers.PrimaryKeyRelatedField(
        queryset=Account.objects, required=False, allow_empty=True, many=True
    )
