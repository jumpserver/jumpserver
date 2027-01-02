from typing import TYPE_CHECKING
from uuid import UUID

from django.conf import settings
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from accounts.const import SecretType
from ..resources import AssetAccountRequestSerializer

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from accounts.models import Account


class RequestSerializer(AssetAccountRequestSerializer):
    secret_type = serializers.ChoiceField(
        choices=[(key, key.label) for key in (SecretType.PASSWORD, SecretType.SSH_KEY)],
        default=SecretType.PASSWORD, label=_('Credential type'),
    )
    invalid_accounts_message = _('Select active accounts that allow changes to the selected credential type.')

    def get_fields(self) -> dict[str, serializers.Field]:
        fields = super().get_fields()
        fields['accounts'] = fields.pop('accounts')
        return fields

    def validate_asset(self, value: UUID) -> UUID:
        from assets.models import Asset
        value = super().validate_asset(value)
        if not settings.XPACK_LICENSE_IS_VALID:
            raise serializers.ValidationError(_('A valid license is required to change account credentials.'))
        if not Asset.objects.filter(
            pk=value, org_id=self.context['org_id'], is_active=True,
            platform__automation__ansible_enabled=True,
            platform__automation__change_secret_enabled=True,
        ).exclude(platform__automation__change_secret_method__isnull=True).exclude(
            platform__automation__change_secret_method='',
        ).exists():
            raise serializers.ValidationError(_('Enable credential changes on the asset platform first.'))
        return value

    def get_accounts(self, asset_id: UUID | str) -> 'QuerySet[Account]':
        data = getattr(self, 'initial_data', {})
        secret_type = self.fields['secret_type'].run_validation(data.get('secret_type', SecretType.PASSWORD))
        accounts = super().get_accounts(asset_id).filter(
            org_id=self.context['org_id'], is_active=True, secret_reset=True, secret_type=secret_type,
        )
        if secret_type == SecretType.SSH_KEY:
            accounts = accounts.filter(asset__platform__automation__change_secret_method__in=[
                'change_secret_posix', 'change_secret_aix',
            ])
        if settings.CHANGE_AUTH_PLAN_SECURE_MODE_ENABLED:
            accounts = accounts.filter(privileged=False).exclude(username__in=['root', 'administrator'])
        return accounts
