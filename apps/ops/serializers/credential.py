from typing import Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers.fields import LabeledChoiceField, ReadableHiddenField
from common.serializers.mixin import CommonBulkModelSerializer
from ops.credentials import (
    BindingError, clean_credential_inputs, clean_injectors, clean_variables, credential_input_state,
)
from ops.models import Credential, CredentialKind, VariableSet
from ops.workspace_scope import WorkspaceResourceSerializerMixin

__all__ = ['CredentialSerializer', 'VariableSetSerializer', 'binding_error']

USED_BY_LIMIT = 50


def binding_error(e: BindingError, field: str | None = None) -> serializers.ValidationError:
    detail: Any = e.args[0] if e.args else str(e)
    if field and not (isinstance(detail, dict) and set(detail) <= {field}):
        detail = {field: detail}
    return serializers.ValidationError(detail)


class UsedByMixin(serializers.Serializer):
    used_by = serializers.SerializerMethodField(
        label=_('Used by'), help_text=_('Jobs and inventories that reference this resource (detail only)'),
    )

    def get_used_by(self, obj: Any) -> list[dict] | None:
        view = self.context.get('view')
        if getattr(view, 'action', None) != 'retrieve':
            return None
        items = [{'id': str(job.id), 'name': job.name} for job in obj.job_templates.all()[:USED_BY_LIMIT]]
        if hasattr(obj, 'inventories'):
            items.extend({'id': str(i.id), 'name': i.name, 'type': 'inventory'}
                         for i in obj.inventories.all()[:USED_BY_LIMIT])
        return items


class CredentialSerializer(UsedByMixin, WorkspaceResourceSerializerMixin, CommonBulkModelSerializer):
    creator = ReadableHiddenField(default=serializers.CreateOnlyDefault(serializers.CurrentUserDefault()))
    kind = LabeledChoiceField(choices=CredentialKind.choices, label=_('Kind'))
    inputs = serializers.DictField(
        child=serializers.CharField(allow_blank=True, trim_whitespace=False, max_length=65536),
        write_only=True, required=False, label=_('Inputs'),
        help_text=_('Field values; secret fields left empty keep their value. Secret values are never returned'),
    )
    clear_inputs = serializers.ListField(
        child=serializers.CharField(), write_only=True, required=False, label=_('Clear fields'),
        help_text=_('Fields to remove'),
    )
    injectors = serializers.JSONField(
        required=False, label=_('Injectors'),
        help_text=_('How runs receive the inputs: env, extra_vars, file_env, file_extra_vars, each {name: field}'),
    )

    class Meta:
        model = Credential
        read_only_fields = ['id', 'created_by', 'date_created', 'date_updated', 'used_by']
        fields = read_only_fields + [
            'name', 'group', 'kind', 'inputs', 'clear_inputs', 'injectors', 'comment', 'creator', 'workspace_id',
        ]

    def validate(self, attrs: dict) -> dict:
        attrs = super().validate(attrs)
        instance = self.instance if isinstance(self.instance, Credential) else None
        if instance is not None and 'kind' in attrs and attrs['kind'] != instance.kind:
            raise serializers.ValidationError({'kind': _('The kind of a credential cannot change')})
        kind = instance.kind if instance is not None else attrs.get('kind')
        if not kind:
            raise serializers.ValidationError({'kind': _('This field is required.')})
        current = (instance.inputs if instance is not None and isinstance(instance.inputs, dict) else {})
        given = attrs.pop('inputs', None)
        clear = attrs.pop('clear_inputs', None) or []
        inputs = current
        if instance is None or given is not None or clear:
            try:
                inputs = clean_credential_inputs(kind, given or {}, current, clear)
            except BindingError as e:
                raise binding_error(e, 'inputs')
            attrs['inputs'] = inputs
        if instance is None:
            # Not given: the defaults of the kind (the serializer fills in the model default {}).
            given_data = self.initial_data if isinstance(getattr(self, 'initial_data', None), dict) else {}
            injectors = attrs.get('injectors') if 'injectors' in given_data else None
        else:
            injectors = attrs.get('injectors', instance.injectors)
        try:
            attrs['injectors'] = clean_injectors(kind, injectors, inputs)
        except BindingError as e:
            raise binding_error(e, 'injectors')
        return attrs

    def to_representation(self, instance: Credential) -> dict:
        data = super().to_representation(instance)
        shown, filled = credential_input_state(instance)
        data['inputs'] = shown
        data['inputs_set'] = filled
        return data


class VariableSetSerializer(UsedByMixin, WorkspaceResourceSerializerMixin, CommonBulkModelSerializer):
    creator = ReadableHiddenField(default=serializers.CreateOnlyDefault(serializers.CurrentUserDefault()))
    variables = serializers.ListField(
        child=serializers.DictField(), required=False, label=_('Variables'),
        help_text=_('Ordered [{name, value, secret}]; secret values are never returned, and left empty they '
                    'keep their value'),
    )

    class Meta:
        model = VariableSet
        read_only_fields = ['id', 'created_by', 'date_created', 'date_updated', 'used_by']
        fields = read_only_fields + ['name', 'group', 'variables', 'comment', 'creator', 'workspace_id']

    def validate(self, attrs: dict) -> dict:
        attrs = super().validate(attrs)
        instance = self.instance if isinstance(self.instance, VariableSet) else None
        if 'variables' not in attrs and instance is not None:
            return attrs
        current = instance.secret_values if instance is not None and isinstance(instance.secret_values, dict) else {}
        try:
            attrs['variables'], attrs['secret_values'] = clean_variables(attrs.get('variables') or [], current)
        except BindingError as e:
            raise binding_error(e, 'variables')
        return attrs

    def to_representation(self, instance: VariableSet) -> dict:
        data = super().to_representation(instance)
        data['variables'] = [
            {'name': item.get('name'), 'value': '' if item.get('secret') else item.get('value', ''),
             'secret': bool(item.get('secret'))}
            for item in instance.variables or []
        ]
        return data
