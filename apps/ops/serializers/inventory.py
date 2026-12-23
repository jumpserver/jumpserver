from typing import Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers.fields import ReadableHiddenField
from ops.models import Inventory
from ops.serializers.credential import UsedByMixin
from ops.serializers.revision import RevisionFieldsMixin
from ops.targets import TargetError, clean_definition, definition_refs, normalize_definition
from ops.workspace_scope import WorkspaceResourceSerializerMixin
from orgs.mixins.serializers import BulkOrgResourceModelSerializer

__all__ = [
    'TargetDefinitionField', 'InventorySerializer', 'TargetPreviewSerializer', 'TemplateTargetPreviewSerializer',
    'definition_summary',
]

DEFINITION_HELP = _(
    '{assets, nodes, groups: [{name, assets, nodes, selector: {nodes, labels, platforms}, vars}], vars}; '
    'assets and nodes at the top are ungrouped hosts'
)


def definition_summary(definition: dict | None) -> dict:
    definition = normalize_definition(definition)
    return {
        'assets': len(definition['assets']) + sum(len(g['assets']) for g in definition['groups']),
        'nodes': len(definition['nodes']) + sum(len(g['nodes']) for g in definition['groups']),
        'groups': len(definition['groups']),
        'selectors': sum(1 for g in definition['groups'] if g.get('selector')),
        'vars': len(definition['vars']) + sum(len(g['vars']) for g in definition['groups']),
    }


class TargetDefinitionField(serializers.Field):
    """A target definition (see ops.targets), validated and normalized."""

    def __init__(self, **kwargs):
        kwargs.setdefault('help_text', DEFINITION_HELP)
        super().__init__(**kwargs)

    def to_internal_value(self, data: Any) -> dict:
        try:
            return clean_definition(data)
        except TargetError as e:
            raise serializers.ValidationError(e.detail)

    def to_representation(self, value: Any) -> dict:
        return normalize_definition(value)


class DetailOnlyMixin(serializers.Serializer):
    def is_detail(self) -> bool:
        view = self.context.get('view')
        return getattr(view, 'action', None) in ('retrieve', 'update', 'partial_update')


class InventorySerializer(
    DetailOnlyMixin, UsedByMixin, RevisionFieldsMixin, WorkspaceResourceSerializerMixin, BulkOrgResourceModelSerializer,
):
    creator = ReadableHiddenField(default=serializers.CreateOnlyDefault(serializers.CurrentUserDefault()))
    definition = TargetDefinitionField(required=False, label=_('Definition'))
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
        fields = read_only_fields + ['name', 'definition', 'comment', 'creator', 'workspace_id']

    def get_summary(self, obj: Inventory) -> dict:
        return definition_summary(obj.definition)

    def get_refs(self, obj: Inventory) -> dict | None:
        if not self.is_detail():
            return None
        return definition_refs(obj.definition)


class TargetPreviewSerializer(serializers.Serializer):
    definition = TargetDefinitionField(required=False, label=_('Definition'))
    runas_policy = serializers.CharField(required=False, default='privileged_first', label=_('Run as policy'))
    runas = serializers.CharField(required=False, default='root,Administrator', label=_('Run as'))
    module = serializers.CharField(required=False, allow_null=True, default=None, label=_('Module'))


class TemplateTargetPreviewSerializer(TargetPreviewSerializer):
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
        if inventory is None:
            return attrs
        request = self.context['request']
        workspace = get_request_workspace(request)
        if not Inventory.objects.filter(workspace_scope_q(workspace, request.user), id=inventory.id).exists():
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
            return inventory.definition or {}
        revision = get_revision(inventory, version)
        if revision is None:
            raise serializers.ValidationError({'inventory_revision': _('This revision does not exist')})
        return inventory_definition(revision.content)
