from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from accounts.const import SSH_KEY_BITS
from accounts.models import Account, AccountTemplate
from accounts.tasks import template_sync_related_accounts
from assets.automations.methods import validate_automation_params
from common.serializers import SecretReadableMixin, SecretReadableCheckMixin
from common.serializers.fields import ObjectRelatedField
from .base import BaseAccountSerializer


class PasswordRulesSerializer(serializers.Serializer):
    length = serializers.IntegerField(min_value=8, max_value=36, default=16, label=_('Password length'))
    lowercase = serializers.BooleanField(default=True, label=_('Lowercase'))
    uppercase = serializers.BooleanField(default=True, label=_('Uppercase'))
    digit = serializers.BooleanField(default=True, label=_('Digit'))
    symbol = serializers.BooleanField(default=True, label=_('Special symbol'))
    exclude_symbols = serializers.CharField(
        default='', allow_blank=True, max_length=16, label=_('Exclude symbol')
    )

    @staticmethod
    def get_render_help_text():
        return _("""length is the length of the password, and the range is 8 to 36.
lowercase indicates whether the password contains lowercase letters, 
uppercase indicates whether it contains uppercase letters,
digit indicates whether it contains numbers, and symbol indicates whether it contains special symbols.
exclude_symbols is used to exclude specific symbols. You can fill in the symbol characters to be excluded (up to 16). 
If you do not need to exclude symbols, you can leave it blank.
default: {"length": 16, "lowercase": true, "uppercase": true, "digit": true, "symbol": true, "exclude_symbols": ""}""")


class SSHKeyRulesSerializer(serializers.Serializer):
    algorithm = serializers.ChoiceField(choices=tuple(SSH_KEY_BITS), label=_('Key algorithm'))
    bits = serializers.IntegerField(required=False, label=_('Key size'))

    def validate(self, attrs: dict) -> dict:
        algorithm = attrs.get('algorithm')
        if not algorithm:
            raise serializers.ValidationError({'algorithm': _('This field is required.')})
        sizes = SSH_KEY_BITS[algorithm]
        if sizes:
            attrs.setdefault('bits', sizes[0])
        if 'bits' in attrs and attrs['bits'] not in sizes:
            raise serializers.ValidationError({'bits': _('Invalid key size for this algorithm.')})
        return attrs


class AccountTemplateSerializer(BaseAccountSerializer):
    ssh_key_rules = SSHKeyRulesSerializer(required=False, label=_('SSH key rules'))
    password_rules = PasswordRulesSerializer(required=False, label=_('Password rules'))
    su_from = ObjectRelatedField(
        required=False, queryset=AccountTemplate.objects, allow_null=True,
        allow_empty=True, label=_('Su from'), attrs=('id', 'name', 'username')
    )

    def update(self, instance, validated_data):
        changed = any(
            field in validated_data and validated_data[field] != getattr(instance, field)
            for field in Account.TEMPLATE_SYNC_FIELDS
        )
        instance = super().update(instance, validated_data)
        if changed:
            request = self.context.get('request')
            user_id = str(request.user.id) if request else None
            template_id = str(instance.id)
            transaction.on_commit(
                lambda: template_sync_related_accounts.delay(template_id, user_id)
            )
        return instance

    class Meta(BaseAccountSerializer.Meta):
        model = AccountTemplate
        fields = BaseAccountSerializer.Meta.fields + [
            'secret_strategy', 'password_rules', 'ssh_key_rules',
            'auto_push', 'push_params', 'platforms',
            'su_from'
        ]
        extra_kwargs = {
            **BaseAccountSerializer.Meta.extra_kwargs,
            'secret_strategy': {'help_text': _('Secret generation strategy for account creation')},
            'auto_push': {'help_text': _('Whether to automatically push the account to the asset')},
            'push_params': {'validators': [validate_automation_params]},
            'platforms': {
                'help_text': _(
                    'Associated platform, you can configure push parameters. '
                    'If not associated, default parameters will be used'
                ),
                'required': False
            },
        }
        fields_unimport_template = ['push_params']


class AccountDetailTemplateSerializer(AccountTemplateSerializer):
    class Meta(AccountTemplateSerializer.Meta):
        fields = AccountTemplateSerializer.Meta.fields + ['spec_info']


class AccountTemplateSecretSerializer(SecretReadableCheckMixin, SecretReadableMixin, AccountDetailTemplateSerializer):
    spec_info = serializers.DictField(source='secret_spec_info', label=_('Spec info'), read_only=True)

    class Meta(AccountDetailTemplateSerializer.Meta):
        fields = AccountDetailTemplateSerializer.Meta.fields
        extra_kwargs = {
            **AccountDetailTemplateSerializer.Meta.extra_kwargs,
            'secret': {'write_only': False},
        }
        secret_fields = ['secret']
