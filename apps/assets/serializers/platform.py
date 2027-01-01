import ssl
from typing import Any

from django.conf import settings
from django.db.models import QuerySet
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.validators import UniqueValidator

from assets.automations.methods import validate_automation_params
from assets.clickhouse import CLICKHOUSE_HTTP_PROTOCOL
from assets.icons import MAX_ICON_UPLOAD_BYTES, PLATFORM_ICONS, decode_icon_upload
from assets.models import Asset
from common.serializers import (
    WritableNestedModelSerializer, type_field_map, MethodSerializer,
    DictSerializer, create_serializer_class, ResourceLabelsMixin,
    CommonSerializerMixin
)
from common.serializers.fields import LabeledChoiceField, ObjectRelatedField
from ..const import Category, AllTypes, Protocol, SuMethodChoices
from ..const.protocol import (
    RDS_LOAD_BALANCE_OPTION_PREFIX,
    is_valid_rdp_load_balance_info,
)
from ..models import Platform, PlatformProtocol, PlatformAutomation

__all__ = [
    "PlatformSerializer", "PlatformOpsMethodSerializer", "PlatformProtocolSerializer",
    "PlatformProtocolCreateSerializer", "PlatformListSerializer",
]

SVNC_PLATFORM_ERROR = _('SVNC is only supported on Linux and Windows host platforms.')


class PlatformAutomationSerializer(serializers.ModelSerializer):
    class Meta:
        model = PlatformAutomation
        fields = [
            "id",
            "ansible_enabled", "ansible_config",
            "ping_enabled", "ping_method", "ping_params",
            "push_account_enabled", "push_account_method", "push_account_params",
            "gather_facts_enabled", "gather_facts_method", "gather_facts_params",
            "change_secret_enabled", "change_secret_method", "change_secret_params",
            "verify_account_enabled", "verify_account_method", "verify_account_params",
            "gather_accounts_enabled", "gather_accounts_method", "gather_accounts_params",
            "remove_account_enabled", "remove_account_method", "remove_account_params",
        ]
        extra_kwargs = {
            **{name: {"validators": [validate_automation_params]} for name in fields if name.endswith("_params")},
            # 启用资产探测
            "ping_enabled": {"label": _("Ping enabled"), "help_text": _("Enable asset detection")},
            "ping_method": {"label": _("Ping method")},
            "gather_facts_enabled": {
                "label": _("Gather facts enabled"),
                "help_text": _("Enable asset information collection")
            },
            "gather_facts_method": {
                "label": _("Gather facts method"),
            },
            "verify_account_enabled": {
                "label": _("Verify account enabled"),
                "help_text": _("Enable account verification")
            },
            "verify_account_method": {
                "label": _("Verify account method"),
            },
            "change_secret_enabled": {
                "label": _("Change secret enabled"),
                "help_text": _("Enable account secret auto change")
            },
            "change_secret_method": {
                "label": _("Change secret method"),
            },
            "push_account_enabled": {
                "label": _("Push account enabled"),
                "help_text": _("Enable account auto push")
            },
            "push_account_method": {
                "label": _("Push account method"),
            },
            "gather_accounts_enabled": {
                "label": _("Gather accounts enabled"),
                "help_text": _("Enable account collection")
            },
            "gather_accounts_method": {
                "label": _("Gather accounts method"),
            },
            "remove_account_method": {
                "label": _("Remove account method"),
            },
            "remove_account_enabled": {
                "label": _("Remove accounts enabled"),
                "help_text": _("Enable account remove"),
            },

        }


class PlatformProtocolSerializer(serializers.ModelSerializer):
    setting = MethodSerializer(required=False, label=_("Setting"))
    port_from_addr = serializers.BooleanField(label=_("Port from addr"), read_only=True)
    port = serializers.IntegerField(label=_("Port"), required=False, min_value=0, max_value=65535)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._row_serializers: dict[str, PlatformProtocolSerializer] = {}

    def to_representation(self, instance: PlatformProtocol) -> dict:
        # MethodSerializer caches its fields. A mixed list needs one binding per protocol.
        if isinstance(self.instance, (QuerySet, list)) and isinstance(instance, PlatformProtocol):
            if instance.name not in self._row_serializers:
                self._row_serializers[instance.name] = type(self)(instance, context=self.context)
            return self._row_serializers[instance.name].to_representation(instance)
        data = super().to_representation(instance)
        # Existing platforms predate TLS verification. Reflect their actual behavior without a migration.
        if (isinstance(instance, PlatformProtocol) and instance.name == Protocol.k8s
                and 'allow_invalid_cert' not in instance.setting):
            data['setting'] = {**data['setting'], 'allow_invalid_cert': True}
        return data

    def validate(self, attrs: dict) -> dict:
        attrs = super().validate(attrs)
        name = attrs.get('name', getattr(self.instance, 'name', None))
        if name == Protocol.svnc:
            platform = attrs.get('platform') or getattr(self.instance, 'platform', None)
            if platform and not Platform.supports_svnc(platform.category, platform.type):
                raise serializers.ValidationError({'name': SVNC_PLATFORM_ERROR})
            if attrs.get('port', 5922) == 0:
                raise serializers.ValidationError({'port': _('Port must be between 1 and 65535.')})
            port = attrs.get('setting', {}).get('vnc_port', 5900)
            if type(port) is not int:
                raise serializers.ValidationError({'setting': {'vnc_port': _('A valid integer is required.')}})
            if not 1 <= port <= 65535:
                raise serializers.ValidationError({'setting': {'vnc_port': _('Port must be between 1 and 65535.')}})
        if name == CLICKHOUSE_HTTP_PROTOCOL:
            raise serializers.ValidationError({'name': _('Configure the ClickHouse HTTP port on the asset.')})
        # Port 0 only makes sense where the asset address supplies the port.
        # Custom protocols from platform packages and applets keep their own ports.
        port = attrs.get('port', getattr(self.instance, 'port', None))
        builtin = Protocol.settings().get(name) if name else None
        if isinstance(self.instance, PlatformProtocol) and self.instance.name != name:
            # A protocol change replaces the old settings, even on PATCH where DRF skips defaults.
            setting = attrs.setdefault('setting', {})
            cert_field = (builtin or {}).get('setting', {}).get('allow_invalid_cert')
            if cert_field:
                setting.setdefault('allow_invalid_cert', cert_field['default'])
        if port == 0 and builtin is not None and not builtin.get('port_from_addr'):
            raise serializers.ValidationError({'port': _('Port must be between 1 and 65535.')})
        if name == Protocol.clickhouse and 'setting' in attrs:
            # Ignore obsolete input from older clients/imports; ports now belong to assets.
            attrs['setting'] = {key: value for key, value in attrs['setting'].items() if key != 'http_port'}
        if name == Protocol.ldap and 'setting' in attrs:
            self.validate_ldap_ca_cert(attrs['setting'])
        if name == Protocol.k8s and (self.instance is None or 'setting' in attrs):
            setting = attrs.get('setting', {})
            try:
                skip = serializers.BooleanField().run_validation(setting.get('allow_invalid_cert', True))
            except serializers.ValidationError as exc:
                raise serializers.ValidationError({'setting': {'allow_invalid_cert': exc.detail}}) from exc
            attrs['setting'] = dict(setting.items(), allow_invalid_cert=skip)
        if name == Protocol.mysql and 'tenant_mode' in attrs.get('setting', {}):
            if attrs['setting']['tenant_mode'] not in ('mysql', 'oracle'):
                raise serializers.ValidationError({'setting': {'tenant_mode': _('Invalid choice.')}})
        return attrs

    @staticmethod
    def validate_ldap_ca_cert(setting):
        # The LDAP automation modules load this value as ssl cadata; check it
        # the same way so a bad certificate fails here, not at run time.
        ca_cert = str(setting.get('ca_cert') or '').strip()
        if not ca_cert:
            return
        if 'PRIVATE KEY-----' in ca_cert:
            error = _('A CA certificate must not contain a private key')
        else:
            try:
                # Same 1 MiB limit as database CA certificates; the setting is
                # sent with every platform list and Ansible inventory.
                if len(ca_cert) > 1048576:
                    raise ValueError
                ssl.create_default_context(cadata=ca_cert)
                return
            except (ssl.SSLError, ValueError, TypeError):
                # TypeError: cadata only accepts ASCII, e.g. a PEM saved with a BOM.
                error = _('Invalid PEM CA certificate')
        raise serializers.ValidationError({'setting': {'ca_cert': error}})

    class Meta:
        model = PlatformProtocol
        fields = [
            "id", "name", "port", "port_from_addr",
            "primary", "required", "default", "public",
            "secret_types", "setting",
        ]
        extra_kwargs = {
            "primary": {
                "help_text": _(
                    "This protocol is primary, and it must be set when adding assets. "
                    "Additionally, there can only be one primary protocol."
                )
            },
            "required": {
                "help_text": _("This protocol is required, and it must be set when adding assets.")
            },
            "default": {
                "help_text": _("This protocol is default, when adding assets, it will be displayed by default.")
            },
            "public": {
                "help_text": _("This protocol is public, asset will show this protocol to user")
            },
        }

    @staticmethod
    def _k8s_protocol_for_update(platform: Platform, data: dict, setting: dict) -> PlatformProtocol | None:
        # Only inherit from a protocol on this platform.
        protocols = PlatformProtocol.objects.filter(platform=platform)
        if data.get('id') is not None:
            try:
                pk = serializers.IntegerField().run_validation(data['id'])
                return protocols.get(pk=pk)
            except (serializers.ValidationError, PlatformProtocol.DoesNotExist) as exc:
                raise serializers.ValidationError({'id': _('Invalid Kubernetes protocol ID.')}) from exc
        candidates = list(protocols.filter(name=Protocol.k8s)[:2])
        if len(candidates) > 1:
            if 'allow_invalid_cert' in setting:
                return None
            raise serializers.ValidationError({'id': _('Specify the Kubernetes protocol ID or allow_invalid_cert.')})
        return candidates[0] if candidates else None

    def _merge_k8s_settings(self, data: dict) -> tuple[dict, int | None]:
        setting = self.fields['setting'].get_value(data)
        if setting is serializers.empty:
            setting = {}
        if not isinstance(setting, dict):
            return data, None
        protocol_id = None
        current = getattr(self.root, 'instance', None)
        if isinstance(current, Platform):
            current = self._k8s_protocol_for_update(current, data, setting)
            if current is not None and data.get('id') is not None:
                protocol_id = current.pk
        # A new protocol starts with empty settings so the dynamic serializer can apply defaults.
        merged = {}
        if isinstance(current, PlatformProtocol) and current.name == Protocol.k8s:
            merged = current.setting.copy()
        # QueryDict.items() keeps individual form values scalar.
        merged.update(setting.items())
        return dict(data.items(), setting=merged), protocol_id

    def to_internal_value(self, data: dict) -> dict:
        # Merge before DRF applies the BooleanField default on a full update.
        name = data.get('name', getattr(self.instance, 'name', None)) if isinstance(data, dict) else None
        protocol_id = None
        if isinstance(name, str) and name.strip() == Protocol.k8s:
            data, protocol_id = self._merge_k8s_settings(data)
        validated_data = super().to_internal_value(data)
        if protocol_id is not None:
            # Keep the verified ID so nested writes update in place and retries still match.
            validated_data['id'] = protocol_id
        protocol = validated_data.get('name', getattr(self.instance, 'name', None))
        if protocol != Protocol.rdp:
            return validated_data

        # Validate raw input so nested writes and CharField coercion follow the same rules.
        setting = self.fields['setting'].get_value(data)
        if not isinstance(setting, dict) or 'load_balance_info' not in setting:
            return validated_data

        value = setting['load_balance_info']
        try:
            if not isinstance(value, str) or not value.isprintable():
                raise serializers.ValidationError(_('Enter a single line of text.'))
            value = value.strip()
            if value.lower().startswith(RDS_LOAD_BALANCE_OPTION_PREFIX):
                value = value[len(RDS_LOAD_BALANCE_OPTION_PREFIX):].strip()
            value = serializers.CharField(allow_blank=True, max_length=4096).run_validation(value)
            if value and not is_valid_rdp_load_balance_info(value):
                raise serializers.ValidationError(
                    _('Enter a valid RDS load balancing token, e.g. tsv://MS Terminal Services Plugin.1.RDS-Lab.')
                )
        except serializers.ValidationError as exc:
            raise serializers.ValidationError({
                'setting': {'load_balance_info': exc.detail}
            }) from exc

        validated_data['setting'] = {**(validated_data.get('setting') or {}), 'load_balance_info': value}
        return validated_data

    def get_setting_serializer(self) -> serializers.Serializer:
        request = self.context.get('request')
        default_field = DictSerializer(required=False)

        if not request or getattr(self.parent, 'field_name', None) == 'protocols':
            return default_field

        # An OPTIONS hint or the old instance can describe a different protocol than the write.
        instance = self.instance
        protocol = getattr(instance, 'name', '') or request.query_params.get('name', '')
        data = getattr(self, 'initial_data', None)
        if protocol and isinstance(data, dict) and isinstance(data.get('name'), str):
            protocol = data['name'].strip()

        try:
            protocol = Protocol(protocol)
        except ValueError:
            return default_field
        setting_fields = Protocol.settings().get(protocol, {}).get('setting')
        if protocol == Protocol.mysql and request.query_params.get('asset_type') == 'oceanbase':
            setting_fields = {
                **(setting_fields or {}),
                'tenant_mode': {
                    'type': 'choice', 'default': 'mysql', 'label': _('OceanBase tenant mode'),
                    'choices': [('mysql', 'MySQL'), ('oracle', 'Oracle')],
                },
            }
        if not setting_fields:
            return default_field

        setting_fields = [{'name': k, **v} for k, v in setting_fields.items()]
        if protocol in ('http', 'https') and not settings.XPACK_LICENSE_IS_VALID:
            for field in setting_fields:
                if field['name'] == 'autofill':
                    field['choices'] = [(key, label) for key, label in field['choices'] if key != 'script']
        name = '{}ProtocolSettingSerializer'.format(protocol.capitalize())
        switching = isinstance(instance, PlatformProtocol) and protocol != instance.name
        return create_serializer_class(name, setting_fields)(required=not switching)

    def to_file_representation(self, data):
        return '{name}/{port}'.format(**data)

    def to_file_internal_value(self, data):
        name, port = data.split('/')
        return {'name': name, 'port': port}

    @staticmethod
    def get_render_help_text():
        return _('Protocols, format is ["protocol/port"]')


class PlatformProtocolCreateSerializer(PlatformProtocolSerializer):
    platform = serializers.PrimaryKeyRelatedField(
        queryset=Platform.objects.all(), pk_field=serializers.IntegerField()
    )
    port = serializers.IntegerField(label=_("Port"), min_value=0, max_value=65535)

    class Meta(PlatformProtocolSerializer.Meta):
        fields = PlatformProtocolSerializer.Meta.fields + ['platform']


class PlatformCustomField(serializers.Serializer):
    TYPE_CHOICES = [(t, t) for t, c in type_field_map.items()]
    name = serializers.CharField(label=_("Name"), max_length=128)
    label = serializers.CharField(label=_("Label"), max_length=128)
    type = serializers.ChoiceField(choices=TYPE_CHOICES, label=_("Type"), default='str')
    default = serializers.CharField(default="", allow_blank=True, label=_("Default"), max_length=1024)
    help_text = serializers.CharField(default="", allow_blank=True, label=_("Help text"), max_length=1024)
    choices = serializers.ListField(default=list, label=_("Choices"), required=False)


class PlatformSerializer(ResourceLabelsMixin, CommonSerializerMixin, WritableNestedModelSerializer):
    icon = serializers.ChoiceField(
        choices=[('', _('Default'))] + [(key, label) for key, (label, _) in PLATFORM_ICONS.items()],
        required=False, allow_blank=True, label=_("Icon"),
    )
    icon_url = serializers.ReadOnlyField()
    default_icon_url = serializers.ReadOnlyField()
    icon_file = serializers.SerializerMethodField()
    icon_upload = serializers.CharField(
        required=False, allow_null=True, write_only=True,
        max_length=4 * ((MAX_ICON_UPLOAD_BYTES + 2) // 3) + 64,
        label=_("Uploaded icon"),
    )
    resolved_icon = serializers.ReadOnlyField()

    @staticmethod
    def get_icon_file(obj):
        return obj.icon_file.url if obj.icon_file else ''

    @staticmethod
    def validate_icon_upload(value):
        return decode_icon_upload(value)

    id = serializers.IntegerField(
        label='ID', required=False,
        validators=[UniqueValidator(queryset=Platform.objects.all())]
    )
    charset = LabeledChoiceField(choices=Platform.CharsetChoices.choices, label=_("Charset"), default='utf-8')
    type = LabeledChoiceField(choices=AllTypes.choices(), label=_("Type"))
    category = LabeledChoiceField(choices=Category.choices, label=_("Category"))
    protocols = PlatformProtocolSerializer(label=_("Protocols"), many=True, required=False)
    automation = PlatformAutomationSerializer(label=_("Automation"), required=False)
    su_method = LabeledChoiceField(
        choices=SuMethodChoices.choices, label=_("Su method"),
        required=False, default=SuMethodChoices.sudo, allow_null=True
    )
    custom_fields = PlatformCustomField(label=_("Custom fields"), many=True, required=False)
    assets = ObjectRelatedField(queryset=Asset.objects, many=True, required=False, label=_('Assets'))
    assets_amount = serializers.IntegerField(label=_('Assets amount'), read_only=True)
    has_package = serializers.SerializerMethodField(label=_('Has package'))

    class Meta:
        model = Platform
        fields_mini = ["id", "name", "internal", "icon", "icon_url", "resolved_icon", "default_icon_url", "icon_file"]
        fields_small = fields_mini + [
            "category", "type", "charset",
        ]
        fields_unexport = ['automation', 'icon_url', 'resolved_icon', 'default_icon_url', 'icon_file', 'icon_upload']
        read_only_fields = [
            'internal', 'date_created', 'date_updated',
            'created_by', 'updated_by'
        ]
        fields_m2m = ['assets', 'assets_amount']
        fields = fields_small + fields_m2m + [
            "protocols", "gateway_enabled", "su_enabled", "su_method",
            "ds_enabled", "automation", "comment", "custom_fields", "labels", "has_package", "icon_upload"
        ] + read_only_fields
        extra_kwargs = {
            "su_enabled": {
                "label": _('Su enabled'),
                "help_text": _(
                    "Login with account when accessing assets, then automatically switch to another, "
                    "similar to logging in with a regular account and then switching to root"
                )
            },
            "gateway_enabled": {
                "label": _('Gateway enabled'),
                "help_text": _("Assets can be connected using a zone gateway")
            },
            "zone_default": {"label": _('Default zone')},
            'assets': {'required': False, 'label': _('Assets')},
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.set_initial_value()

    def set_initial_value(self):
        if not isinstance(getattr(self, 'initial_data', None), dict):
            return

        self.initial_data = self.initial_data.copy()
        name = self.initial_data.get('name')
        if isinstance(name, str) and ' ' in name:
            self.initial_data['name'] = name.replace(' ', '-')

        if self.instance:
            return
        if 'automation' not in self.initial_data:
            self.initial_data['automation'] = {}

    def add_type_choices(self, name, label):
        tp = self.fields['type']
        tp.choices[name] = label
        tp.choice_strings_to_values[name] = label

    @staticmethod
    def get_has_package(obj):
        return bool(obj.package_id and obj.package.exists)

    def validate_protocols(self, protocols: list[dict]) -> list[dict]:
        if not protocols:
            raise serializers.ValidationError(_("Protocols is required"))
        ids = [p['id'] for p in protocols if 'id' in p]
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError(_('Duplicate protocol ID.'))
        primary = [p for p in protocols if p.get('primary')]
        if not primary:
            protocols[0]['primary'] = True
        for p in protocols:
            # LDAP is only an automation channel; users cannot connect with it.
            if p.get('name') == Protocol.ldap:
                p['public'] = False
        # 这里不设置不行，write_nested 不使用 validated 中的
        self.initial_data['protocols'] = protocols
        return protocols

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # Cross-field constraints must run after required fields and choice
        # objects have been validated and converted to their scalar values.
        category = attrs.get('category', getattr(self.instance, 'category', None))
        if 'icon_upload' in attrs:
            attrs['icon_file'] = attrs.pop('icon_upload')
        tp = attrs.get('type', getattr(self.instance, 'type', None))
        if not Platform.supports_svnc(category, tp):
            has_svnc = any(p.get('name') == Protocol.svnc for p in attrs.get('protocols', ()))
            if ('protocols' not in attrs and self.instance
                    and (category, tp) != (self.instance.category, self.instance.type)):
                has_svnc = self.instance.protocols.filter(name=Protocol.svnc).exists()
            if has_svnc:
                raise serializers.ValidationError({'protocols': SVNC_PLATFORM_ERROR})
        if tp == 'oceanbase' and self.instance is None:
            # Creating without opening the protocol dialog must agree with its
            # MySQL default. Do not rewrite an existing platform on PATCH.
            for protocol in attrs.get('protocols', []):
                if protocol.get('name') == Protocol.mysql:
                    protocol.setdefault('setting', {}).setdefault('tenant_mode', 'mysql')
        constraints = AllTypes.get_constraints(category, tp)
        for name in ('su_enabled', 'gateway_enabled'):
            if name in attrs:
                attrs[name] = attrs[name] and constraints.get(name, False)
        automation = attrs.get('automation', {})
        if 'ansible_enabled' in automation:
            automation['ansible_enabled'] = (
                automation['ansible_enabled']
                and constraints.get('automation', {}).get('ansible_enabled', False)
            )
            # drf-writable-nested validates reverse relations again from the
            # initial input, so carry the constrained value into that input.
            self.initial_data['automation']['ansible_enabled'] = automation['ansible_enabled']
        return attrs


class PlatformListSerializer(PlatformSerializer):
    class Meta(PlatformSerializer.Meta):
        fields = list(set(PlatformSerializer.Meta.fields + ['assets_amount']) - {'assets'})


class PlatformOpsMethodSerializer(serializers.Serializer):
    id = serializers.CharField(read_only=True)
    name = serializers.CharField(max_length=50, label=_("Name"))
    category = serializers.CharField(max_length=50, label=_("Category"))
    type = serializers.ListSerializer(child=serializers.CharField())
    method = serializers.CharField()
