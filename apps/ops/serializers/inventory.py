from typing import Any

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from common.serializers.fields import ObjectRelatedField, ReadableHiddenField
from ops.const import JobModules, Types
from ops.credentials import BindingError, check_template_bindings, inventory_resources, set_inventory_bindings
from ops.models import Credential, Inventory, Script, VariableSet
from ops.serializers.credential import UsedByMixin, binding_error
from ops.serializers.revision import RevisionFieldsMixin
from ops.targets import (
    MAX_GROUPS, MAX_REFERENCES, TargetError, clean_definition, clean_ranges, definition_refs, definition_var_names, is_empty_definition,
    normalize_definition, snapshot_inventory,
)
from ops.workspace_scope import WorkspaceResourceSerializerMixin
from orgs.mixins.serializers import BulkOrgResourceModelSerializer

__all__ = [
    'AccountOverridesField', 'ACCOUNT_MODES', 'uses_inventory_accounts', 'check_target_group', 'TargetDefinitionField',
    'InventorySerializer', 'QuickAccountMatchSerializer', 'QuickTargetSerializer',
    'InventoryNodesSerializer', 'InventoryLabelsSerializer', 'InventoryTargetChangesSerializer',
    'InventoryAccountOptionsSerializer', 'InventoryAccountOptionsResponseSerializer',
    'InventoryAccountCheckSerializer', 'InventoryAccountMatchSerializer', 'TargetPreviewSerializer', 'TemplateTargetPreviewSerializer', 'definition_summary', 'environment_summary',
]

DEFINITION_HELP = _(
    '{ranges: [{kind: assets/nodes/labels/selector, ids or selector, account, group}], assets, nodes, groups, vars}. '
    'The first matching range with a username sets the account.'
)


def definition_summary(definition: dict | None) -> dict:
    definition = normalize_definition(definition)
    ranges = definition.get('ranges', [])

    def count(kind: str) -> int:
        ids = set(definition[kind])
        for group in definition['groups']:
            ids.update(group[kind])
        for item in ranges:
            if item['kind'] == kind:
                ids.update(item['ids'])
        return len(ids)

    return {
        'assets': count('assets'),
        'nodes': count('nodes'),
        'groups': len(definition['groups']),
        'selectors': sum(1 for r in ranges if r['kind'] in ('labels', 'selector')) +
                     sum(1 for g in definition['groups'] if g.get('selector')),
        'vars': len(definition['vars']) + sum(len(g['vars']) for g in definition['groups']),
    }


class TargetDefinitionField(serializers.Field):
    """A target definition (see ops.targets), validated and normalized."""

    inventory = False
    definition_help = DEFINITION_HELP

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault('help_text', self.definition_help)
        super().__init__(**kwargs)

    def to_internal_value(self, data: Any) -> dict:
        if not self.inventory and isinstance(data, dict) and 'default_account' in data:
            raise serializers.ValidationError(_('Invalid targets'))
        try:
            return clean_definition(data)
        except TargetError as e:
            raise serializers.ValidationError(e.detail)

    def to_representation(self, value: Any) -> dict:
        return normalize_definition(value)


@extend_schema_field({
    'type': 'object',
    'properties': {
        'default_account': {'oneOf': [
            {'type': 'string', 'maxLength': 128},
            {'type': 'array', 'items': {'type': 'string', 'maxLength': 128}},
        ]},
        'assets': {'type': 'array', 'items': {'type': 'string', 'format': 'uuid'}},
        'ranges': {'type': 'array', 'items': {'type': 'object'}},
        'groups': {'type': 'array', 'items': {'type': 'object'}},
        'vars': {'type': 'object'},
    },
})
class InventoryDefinitionField(TargetDefinitionField):
    inventory = True
    definition_help = _(
        'Creating an inventory fixes one execution username per asset. Updates accept only vars and existing group variables.'
    )


class DetailOnlyMixin(serializers.Serializer):
    def is_detail(self) -> bool:
        view = self.context.get('view')
        return getattr(view, 'action', None) in ('retrieve', 'update', 'partial_update')


def environment_summary(groups: list[VariableSet], credentials: list[Credential]) -> dict:
    return {
        'variable_sets': [{'id': str(v.pk), 'name': v.name} for v in groups],
        'credentials': [{'id': str(c.pk), 'name': c.name, 'kind': c.kind}
                        for c in sorted(credentials, key=lambda c: c.name)],
    }


class InventorySerializer(
    DetailOnlyMixin, UsedByMixin, RevisionFieldsMixin, WorkspaceResourceSerializerMixin, BulkOrgResourceModelSerializer,
):
    creator = ReadableHiddenField(default=serializers.CreateOnlyDefault(serializers.CurrentUserDefault()))
    definition = InventoryDefinitionField(required=False, label=_('Definition'))
    variable_sets = ObjectRelatedField(queryset=VariableSet.objects, many=True, required=False,
                                       label=_('Variable sets'))
    credentials = ObjectRelatedField(queryset=Credential.objects, many=True, required=False,
                                     attrs=('id', 'name', 'kind'), label=_('Credentials'))
    summary = serializers.SerializerMethodField(label=_('Summary'), help_text=_('Counts of the definition'))
    refs = serializers.SerializerMethodField(
        label=_('References'),
        help_text=_('Names of the assets, nodes, tags and platforms the definition references, by id (detail only)'),
    )

    class Meta:
        model = Inventory
        read_only_fields = [
            'id', 'created_by', 'date_created', 'date_updated', 'used_by', 'summary', 'refs',
            'latest_revision', 'has_unpublished_changes',
        ]
        fields = read_only_fields + ['name', 'definition', 'variable_sets', 'credentials', 'comment', 'creator', 'workspace_id']

    def _merge_variables(self, instance: Inventory, changes: dict) -> dict:
        """Merge only variables, without resolving or rewriting the current draft's targets."""
        raw = self.initial_data['definition']
        current = instance.definition
        groups = current.get('groups', [])
        names = {group['name'] for group in groups}
        if (not isinstance(raw, dict) or set(raw) - {'vars', 'groups'}
                or any(set(group) != {'name', 'vars'} for group in raw.get('groups') or [])
                or any(group['name'] not in names for group in changes['groups'])):
            raise serializers.ValidationError({'definition': _('Invalid targets')})
        result = dict(current)
        if 'vars' in raw:
            result['vars'] = changes['vars']
        if raw.get('groups'):
            by_name = {group['name']: group['vars'] for group in changes['groups']}
            result['groups'] = [
                {**group, 'vars': by_name[group['name']]} if group['name'] in by_name else group
                for group in groups
            ]
        return result

    def validate(self, attrs: dict) -> dict:
        attrs = super().validate(attrs)
        instance = self.instance if isinstance(self.instance, Inventory) else None
        groups, credentials = inventory_resources(instance) if instance else ([], [])
        definition = attrs.get('definition', instance.definition if instance else {})
        workspace = instance.workspace if instance else attrs.get('workspace')
        workspace_id = workspace.pk if workspace else None
        action = getattr(self.context.get('view'), 'action', None)
        if instance and action in ('update', 'partial_update') and 'definition' in attrs:
            definition = attrs['definition'] = self._merge_variables(instance, definition)
        elif 'definition' in attrs:
            try:
                attrs['definition'] = snapshot_inventory(
                    definition, workspace=workspace if workspace and workspace.is_team else None,
                    user=self.get_workspace_user(), previous=instance.definition if instance else {},
                )
                attrs['definition'].pop('default_account', None)
            except TargetError as exc:
                raise serializers.ValidationError({'definition': exc.detail})
        try:
            check_template_bindings(
                workspace_id, Types.playbook, attrs.get('variable_sets', groups),
                attrs.get('credentials', credentials), (), definition_var_names(definition), alternatives=True,
            )
        except BindingError as exc:
            raise binding_error(exc)
        return attrs

    @transaction.atomic
    def create(self, validated_data: dict) -> Inventory:
        groups = validated_data.pop('variable_sets', [])
        credentials = validated_data.pop('credentials', [])
        inventory = super().create(validated_data)
        set_inventory_bindings(inventory, groups, credentials)
        return inventory

    @transaction.atomic
    def update(self, instance: Inventory, validated_data: dict) -> Inventory:
        groups = validated_data.pop('variable_sets', None)
        credentials = validated_data.pop('credentials', None)
        inventory = super().update(instance, validated_data)
        set_inventory_bindings(inventory, groups, credentials)
        return inventory

    def to_representation(self, instance: Any) -> dict:
        data = super().to_representation(instance)
        if isinstance(instance, Inventory) and instance.pk:
            data.update(environment_summary(*inventory_resources(instance)))
        return data

    def get_summary(self, obj: Inventory) -> dict:
        return definition_summary(obj.definition)

    def get_refs(self, obj: Inventory) -> dict | None:
        if not self.is_detail():
            return None
        return definition_refs(obj.definition)


ACCOUNT_MODES = ('inventory', 'inherit', 'uniform', 'custom')


def check_target_group(definition: dict, group: str) -> None:
    if group and group not in {g['name'] for g in definition.get('groups', [])}:
        raise serializers.ValidationError({'target_group': _(
            'The targets have no group {name}').format(name=group)})


def uses_inventory_accounts(data: dict) -> bool:
    # Older API clients pass job-level account settings. Keep their behavior.
    return bool(data.get('inventory')) and not any(
        key in data for key in ('runas', 'runas_policy', 'account_mode', 'account_overrides')
    )


class AccountOverridesField(serializers.ListField):
    def to_internal_value(self, data: Any) -> list[dict]:
        try:
            return clean_ranges(data, overrides=True)
        except TargetError as exc:
            raise serializers.ValidationError(exc.detail)


class InventoryAccountOptionsSerializer(serializers.Serializer):
    asset = serializers.UUIDField()


class InventoryAccountOptionsResponseSerializer(serializers.Serializer):
    accounts = serializers.ListField(child=serializers.CharField())


class InventoryAccountMatchSerializer(serializers.Serializer):
    assets = serializers.ListField(child=serializers.UUIDField(), allow_empty=False, max_length=MAX_REFERENCES)
    accounts = serializers.ListField(child=serializers.CharField(max_length=128), allow_empty=True)
    fallback = serializers.ChoiceField(choices=('manual', 'first_privileged', 'first_available'), default='manual')


class InventoryNodesSerializer(serializers.Serializer):
    nodes = serializers.ListField(child=serializers.UUIDField(), allow_empty=False, max_length=MAX_REFERENCES)


class InventoryLabelsSerializer(serializers.Serializer):
    labels = serializers.ListField(child=serializers.UUIDField(), allow_empty=False, max_length=MAX_REFERENCES)


class InventoryTargetSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    account = serializers.CharField(max_length=128)


class InventoryAccountCheckSerializer(serializers.Serializer):
    targets = serializers.ListField(child=InventoryTargetSerializer(), allow_empty=False, max_length=MAX_REFERENCES)


class QuickAccountMatchSerializer(InventoryAccountMatchSerializer):
    action = serializers.ChoiceField(choices=('execute', 'upload'))


class QuickTargetSerializer(InventoryAccountCheckSerializer):
    action = serializers.ChoiceField(choices=('execute', 'upload'))
    module = serializers.ChoiceField(choices=JobModules.choices)


class InventoryGroupSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=64)
    assets = serializers.ListField(child=serializers.UUIDField(), max_length=MAX_REFERENCES)
    original = serializers.CharField(max_length=64, required=False)


class InventoryTargetChangesSerializer(serializers.Serializer):
    groups = serializers.ListField(child=InventoryGroupSerializer(), required=False, max_length=MAX_GROUPS)
    previous_groups = serializers.ListField(child=InventoryGroupSerializer(), required=False, max_length=MAX_GROUPS)
    add = serializers.ListField(child=InventoryTargetSerializer(), required=False, max_length=MAX_REFERENCES)
    remove = serializers.ListField(child=serializers.UUIDField(), required=False, max_length=MAX_REFERENCES)


class TargetPreviewSerializer(serializers.Serializer):
    definition = InventoryDefinitionField(required=False, label=_('Definition'))


class TemplateTargetPreviewSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=('adhoc', 'playbook'), default='adhoc')
    script = serializers.PrimaryKeyRelatedField(queryset=Script.objects, required=False, allow_null=True)
    script_revision = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    target_group = serializers.CharField(required=False, allow_blank=True, max_length=64)
    account_mode = serializers.ChoiceField(choices=ACCOUNT_MODES, default='inherit')
    account_overrides = AccountOverridesField(required=False)
    runas_policy = serializers.CharField(required=False, default='privileged_first', label=_('Run as policy'))
    runas = serializers.CharField(required=False, allow_blank=True, default='root,Administrator', label=_('Run as'))
    module = serializers.CharField(required=False, allow_blank=True, allow_null=True, default=None, label=_('Module'))
    targets = TargetDefinitionField(required=False, label=_('Inline targets'))
    inventory = serializers.PrimaryKeyRelatedField(
        queryset=Inventory.objects, required=False, allow_null=True, label=_('Inventory'),
    )
    inventory_revision = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, label=_('Inventory revision'),
        help_text=_('`draft`, `latest` (the default) or a version number'),
    )

    def validate(self, attrs: dict) -> dict:
        from ops.workspace_scope import workspace_scope_q
        from workspaces.utils import get_request_workspace
        attrs = super().validate(attrs)
        inventory = attrs.get('inventory')
        request = self.context['request']
        workspace = get_request_workspace(request)
        if uses_inventory_accounts(self.initial_data):
            attrs['account_mode'] = 'inventory'
        if attrs['account_mode'] == 'inventory':
            if inventory is None:
                raise serializers.ValidationError({'inventory': _('This field is required.')})
            if attrs.get('account_overrides') or not is_empty_definition(attrs.get('targets')):
                raise serializers.ValidationError({'inventory': _('Invalid targets')})
        scope = workspace_scope_q(workspace, request.user)
        script = attrs.get('script')
        if attrs['type'] == 'playbook':
            attrs['module'] = 'playbook'
        elif script is not None:
            from ops.revisions import get_revision
            if not Script.objects.filter(scope, pk=script.pk).exists():
                raise serializers.ValidationError({'script': _('The script is not in this workspace')})
            version = attrs.get('script_revision') or 'latest'
            if version == 'draft':
                attrs['module'] = script.module
            else:
                revision = get_revision(script, version)
                if revision is None:
                    raise serializers.ValidationError({'script_revision': _('This revision does not exist')})
                attrs['module'] = revision.content.get('module')
        if inventory is not None and not Inventory.objects.filter(scope, id=inventory.id).exists():
            raise serializers.ValidationError({'inventory': _('The inventory is not in this workspace')})
        return attrs

    def definition(self) -> dict:
        from ops.revisions import get_revision, inventory_definition
        data = self.validated_data
        inventory = data.get('inventory')
        if inventory is None:
            return data.get('targets') or {}
        version = data.get('inventory_revision') or 'latest'
        if version == 'draft':
            definition = inventory.definition or {}
        else:
            revision = get_revision(inventory, version)
            if revision is None:
                raise serializers.ValidationError({'inventory_revision': _('This revision does not exist')})
            definition = inventory_definition(revision.content)
        check_target_group(definition, data.get('target_group', ''))
        return definition
