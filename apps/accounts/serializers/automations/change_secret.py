# -*- coding: utf-8 -*-
#
from collections.abc import Iterable
from typing import TypedDict
from uuid import UUID

from django.db.models import QuerySet
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from accounts.const import (
    AutomationTypes, SecretType, SecretStrategy,
    SSHKeyStrategy, ChangeSecretRecordStatusChoice
)
from accounts.models import (
    Account, ChangeSecretAutomation,
    ChangeSecretRecord, AutomationExecution
)
from accounts.serializers import AuthValidateMixin, PasswordRulesSerializer
from assets.automations.methods import validate_automation_params
from assets.models import Asset
from common.serializers import AdaptedBulkListSerializer, SecretReadableCheckMixin
from common.exceptions import JMSException
from common.serializers.fields import LabeledChoiceField, ObjectRelatedField
from common.utils import get_logger
from .account_match import AccountPreviewSerializer, validate_account_rule
from .base import BaseAutomationSerializer, AutomationListSerializerMixin
from ...utils import account_secret_task_status

logger = get_logger(__file__)

__all__ = [
    'ChangeSecretAutomationSerializer',
    'SecretAccountPreviewSerializer',
    'ChangeSecretAutomationListSerializer',
    'ChangeSecretRecordSerializer',
    'ChangeSecretRecordViewSecretSerializer',
    'ChangeSecretRecordBackUpSerializer',
    'ChangeSecretUpdateAssetSerializer',
    'ChangeSecretUpdateNodeSerializer',
    'ChangeSecretAccountSerializer'
]


def get_secret_types():
    return [
        (SecretType.PASSWORD, _('Password')),
        (SecretType.SSH_KEY, _('SSH key')),
    ]


class SecretAccountPreviewSerializer(AccountPreviewSerializer):
    secret_type = LabeledChoiceField(choices=get_secret_types())


class RotationLink(TypedDict):
    id: str
    credential_id: str


class ChangeSecretAutomationSerializer(AuthValidateMixin, BaseAutomationSerializer):
    rotation_id = serializers.UUIDField(write_only=True, required=False)
    rotation = serializers.SerializerMethodField()

    def run_validation(self, data=serializers.empty):
        try:
            return super().run_validation(data)
        except serializers.ValidationError as exc:
            if not (
                isinstance(data, dict) and data.get('rotation_id')
                or self.instance and self.get_rotation(self.instance)
            ):
                raise

            def messages(detail):
                if isinstance(detail, dict):
                    detail = detail.values()
                if isinstance(detail, str):
                    return [detail]
                return [message for item in detail for message in messages(item)]

            # PAM forms display one operation-level error, including inherited field validation.
            raise JMSException(detail='; '.join(messages(exc.detail)), code='invalid') from exc

    @staticmethod
    def get_rotation(instance: ChangeSecretAutomation) -> RotationLink | None:
        from accounts.models import CredentialRotationRecord
        rotation = CredentialRotationRecord.objects.filter(change_automation_id=instance.id).first()
        if rotation:
            return {'id': str(rotation.id), 'credential_id': str(rotation.credential_id)}
        return None

    def validate_rotation(self, attrs):
        from accounts.models import CredentialRotationRecord
        from accounts.credential_rotation.execution import locked_rotation, validate_parameters
        from rest_framework.exceptions import PermissionDenied
        rotation_id = attrs.pop('rotation_id', None)
        linked = self.get_rotation(self.instance) if self.instance else None
        if linked:
            if rotation_id and str(rotation_id) != linked['id']:
                raise JMSException(_('The task cannot be assigned to another rotation.'))
            rotation_id = linked['id']
        if not rotation_id:
            return
        request = self.context.get('request')
        if not request or not request.user.has_perm('accounts.change_applicationcredential'):
            raise PermissionDenied()
        try:
            credential, rotation = locked_rotation(rotation_id)
        except CredentialRotationRecord.DoesNotExist:
            raise JMSException(_('Rotation not found.'))
        if credential.status not in (credential.Status.ready_for_change, credential.Status.change_failed):
            raise JMSException(_('The rotation task cannot be edited at this stage.'))
        if rotation.change_automation_id and (
            not self.instance or rotation.change_automation_id != self.instance.id
        ):
            raise JMSException(_('This rotation already has a change secret task.'))
        validate_parameters(credential, attrs, self.instance, rotation)
        self.rotation = rotation

    def create(self, validated_data):
        instance = super().create(validated_data)
        rotation = getattr(self, 'rotation', None)
        if rotation:
            rotation.change_automation = instance
            rotation.save(update_fields=['change_automation'])
        return instance

    secret_strategy = LabeledChoiceField(
        choices=SecretStrategy.choices, required=True, label=_('Secret strategy')
    )
    ssh_key_change_strategy = LabeledChoiceField(
        choices=SSHKeyStrategy.choices, required=False, label=_('SSH Key strategy'),
        default=SSHKeyStrategy.set_jms
    )
    password_rules = PasswordRulesSerializer(required=False, label=_('Password rules'))
    secret_type = LabeledChoiceField(choices=get_secret_types(), required=True, label=_('Secret type'))

    class Meta:
        model = ChangeSecretAutomation
        read_only_fields = BaseAutomationSerializer.Meta.read_only_fields
        fields = BaseAutomationSerializer.Meta.fields + read_only_fields + [
            'secret_type', 'secret_strategy', 'secret', 'password_rules',
            'ssh_key_change_strategy', 'passphrase', 'params', 'check_conn_after_change',
            'rotation_id', 'rotation', 'account_match_mode',
        ]
        extra_kwargs = {**BaseAutomationSerializer.Meta.extra_kwargs, **{
            'accounts': {'required': True, 'help_text': _('Please enter your account username')},
            'pre_recipients': {'help_text': _("Notification before execution")},
            'params': {
                'validators': [validate_automation_params],
                'help_text': _("Available parameters depend on the automation methods of the selected assets."),
            },
        }}

    @property
    def model_type(self):
        return AutomationTypes.change_secret

    def validate_password_rules(self, password_rules):
        secret_type = self.initial_data.get(
            'secret_type',
            getattr(self.instance, 'secret_type', None),
        )
        if secret_type != SecretType.PASSWORD:
            return password_rules

        if self.initial_data.get('secret_strategy') == SecretStrategy.custom:
            return password_rules

        length = password_rules.get('length')

        try:
            length = int(length)
        except Exception as e:
            logger.error(e)
            msg = _("* Please enter the correct password length")
            raise serializers.ValidationError(msg)

        if length < 8 or length > 36:
            msg = _('* Password length range 8-36 bits')
            raise serializers.ValidationError(msg)

        return password_rules

    def validate(self, attrs):
        validate_account_rule(self.Meta.model, attrs, self.instance)
        self.validate_rotation(attrs)
        secret_type = attrs.get(
            'secret_type',
            getattr(self.instance, 'secret_type', None),
        )
        secret_strategy = attrs.get(
            'secret_strategy',
            getattr(self.instance, 'secret_strategy', None),
        )
        if secret_strategy == SecretStrategy.custom:
            secret = attrs.get(
                'secret',
                getattr(self.instance, 'secret', None),
            )
            if not secret:
                raise serializers.ValidationError({
                    'secret': _('Secret is required for the custom strategy')
                })

        if secret_type == SecretType.PASSWORD:
            attrs.pop('ssh_key_change_strategy', None)
            if secret_strategy == SecretStrategy.custom:
                attrs.pop('password_rules', None)
            else:
                attrs.pop('secret', None)
        elif secret_type == SecretType.SSH_KEY:
            attrs.pop('password_rules', None)
            if secret_strategy != SecretStrategy.custom:
                attrs.pop('secret', None)
        return attrs


class ChangeSecretAutomationPageSerializer(AdaptedBulkListSerializer):
    rotations: dict[UUID, RotationLink] | None = None

    def to_representation(self, data: Iterable[ChangeSecretAutomation]) -> list[dict]:
        from accounts.models import CredentialRotationRecord

        # Keep the organization-scoped links on this page, separate from write validation.
        self.rotations = None
        if (
            isinstance(self.child, ChangeSecretAutomationListSerializer)
            and 'rotation' in self.child.fields and isinstance(data, (list, tuple, QuerySet))
        ):
            links = CredentialRotationRecord.objects.filter(
                change_automation_id__in=[task.pk for task in data],
            ).values_list('change_automation_id', 'id', 'credential_id')
            self.rotations = {
                task_id: {'id': str(pk), 'credential_id': str(credential_id)}
                for task_id, pk, credential_id in links
            }
        return super().to_representation(data)


class ChangeSecretAutomationListSerializer(AutomationListSerializerMixin, ChangeSecretAutomationSerializer):
    rotation = serializers.SerializerMethodField(method_name='get_page_rotation')

    def get_page_rotation(self, instance: ChangeSecretAutomation) -> RotationLink | None:
        if isinstance(self.parent, ChangeSecretAutomationPageSerializer) and self.parent.rotations is not None:
            return self.parent.rotations.get(instance.pk)
        return self.get_rotation(instance)

    class Meta(ChangeSecretAutomationSerializer.Meta):
        list_serializer_class = ChangeSecretAutomationPageSerializer
        relation_count_fields = {'assets_amount': 'assets', 'nodes_amount': 'nodes'}
        fields = [
            f for f in ChangeSecretAutomationSerializer.Meta.fields
            if f not in ('assets', 'nodes', 'recipients')
        ] + ['assets_amount', 'nodes_amount']


class ChangeSecretRecordSerializer(serializers.ModelSerializer):
    is_success = serializers.SerializerMethodField(label=_('Is success'))
    asset = ObjectRelatedField(queryset=Asset.objects, label=_('Asset'))
    account = ObjectRelatedField(
        queryset=Account.objects, label=_('Account'),
        attrs=("id", "name", "username")
    )
    execution = ObjectRelatedField(
        queryset=AutomationExecution.objects, label=_('Automation task execution')
    )

    class Meta:
        model = ChangeSecretRecord
        fields = [
            'id', 'asset', 'account', 'date_finished',
            'status', 'is_success', 'error', 'execution',
            'verification_status', 'verification_error', 'date_verified',
        ]
        read_only_fields = fields

    @staticmethod
    def get_is_success(obj) -> bool:
        return obj.status == ChangeSecretRecordStatusChoice.success


class ChangeSecretRecordViewSecretSerializer(SecretReadableCheckMixin, serializers.ModelSerializer):
    class Meta:
        model = ChangeSecretRecord
        fields = [
            'id', 'old_secret', 'new_secret',
        ]
        secret_fields = ['old_secret', 'new_secret']
        read_only_fields = fields


class ChangeSecretRecordBackUpSerializer(serializers.ModelSerializer):
    asset = serializers.SerializerMethodField(label=_('Asset'))
    account = serializers.SerializerMethodField(label=_('Account'))
    is_success = serializers.SerializerMethodField(label=_('Is success'))

    class Meta:
        model = ChangeSecretRecord
        fields = [
            'id', 'asset', 'account', 'old_secret', 'new_secret',
            'status', 'error', 'is_success'
        ]
        read_only_fields = fields

    @staticmethod
    def get_asset(instance) -> str:
        return str(instance.asset)

    @staticmethod
    def get_account(instance):
        return str(instance.account)

    @staticmethod
    def get_is_success(obj) -> str:
        if obj.status == ChangeSecretRecordStatusChoice.success.value:
            return _("Success")
        if obj.status == ChangeSecretRecordStatusChoice.unverified.value:
            return _("Unverified")
        return _("Failed")


class ChangeSecretUpdateAssetSerializer(serializers.ModelSerializer):
    class Meta:
        model = ChangeSecretAutomation
        fields = ['id', 'assets']


class ChangeSecretUpdateNodeSerializer(serializers.ModelSerializer):
    class Meta:
        model = ChangeSecretAutomation
        fields = ['id', 'nodes']


class ChangeSecretAccountSerializer(serializers.ModelSerializer):
    asset = ObjectRelatedField(
        queryset=Asset.objects.all(), required=False, label=_("Asset")
    )
    ttl = serializers.SerializerMethodField(label=_('TTL'))
    meta = serializers.SerializerMethodField(label=_('Meta'))

    class Meta:
        model = Account
        fields = ['id', 'username', 'asset', 'meta', 'ttl']
        read_only_fields = fields

    @staticmethod
    def get_meta(obj) -> dict:
        return account_secret_task_status.get(str(obj.id))

    @staticmethod
    def get_ttl(obj) -> int:
        return account_secret_task_status.get_ttl(str(obj.id))
