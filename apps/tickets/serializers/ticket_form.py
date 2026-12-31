from django.utils.translation import gettext
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from orgs.models import Organization
from orgs.utils import tmp_to_root_org
from rbac.models import Role, RoleBinding
from tickets.models import TicketForm, Workflow
from tickets.plugins import get_ticket_plugin, reapply
from tickets.plugins.forms import clean_form_data, prefill_form
from tickets.plugins.apply_asset import reapply as asset_reapply
from tickets.workflow.errors import WorkflowConflict


def form_organizations(user):
    """Intersect current memberships and ticket access, even from the global workbench."""
    if user.is_service_account or not user.is_valid:
        return {}
    memberships = user.orgs.exclude(pk=Organization.ROOT_ID)
    bindings = RoleBinding.objects_raw.filter(user=user, role__in=Role.get_roles_by_perm('tickets.view_ticket'))
    if not bindings.filter(scope='system').exists():
        memberships = memberships.filter(pk__in=bindings.values('org_id'))
    return {str(pk): name for pk, name in memberships.values_list('id', 'name')}


def available_workflow(workflow_id, org_id, ticket_type, data, user):
    if not workflow_id:
        return None
    with tmp_to_root_org():
        workflow = Workflow.objects.select_related('active_version').filter(
            pk=workflow_id, type=ticket_type, org_id__in=[org_id, Organization.ROOT_ID],
            enabled=True, is_system=False, active_version__published_at__isnull=False,
        ).first()
    users = data.get('apply_users')
    if workflow and ticket_type == 'apply_asset' and users and users != [str(user.pk)]:
        from tickets.plugins.apply_asset.policy import supports_delegated_request
        if not supports_delegated_request(workflow.active_version):
            return None
    return workflow


def source_info(source_id, user, ticket_type, organizations):
    if ticket_type == 'apply_asset':
        source = asset_reapply.source_ticket(source_id, user)
        info = asset_reapply.source_info(source, user)
    else:
        source = reapply.source_ticket(source_id, user, ticket_type)
        info = reapply.source_info(source)
    # A reapplication can change organization. Both must still be accessible.
    if source.org_id not in organizations:
        raise PermissionDenied()
    return info


def check_form_version(form, updated_at):
    if updated_at and form.date_updated != updated_at:
        raise WorkflowConflict(gettext('This saved form has changed. Reopen it before trying again.'))


class TicketFormDeleteSerializer(serializers.Serializer):
    date_updated = serializers.DateTimeField()


class TicketFormDeleteItemSerializer(TicketFormDeleteSerializer):
    id = serializers.UUIDField()


class TicketFormBulkDeleteSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=TicketForm.Kind.choices)
    forms = serializers.ListField(child=TicketFormDeleteItemSerializer(), allow_empty=False, max_length=100)


class TicketFormSummarySerializer(serializers.ModelSerializer):
    org_name = serializers.SerializerMethodField()
    date_updated = serializers.DateTimeField(format='iso-8601', read_only=True)

    class Meta:
        model = TicketForm
        fields = ['id', 'kind', 'name', 'title', 'type', 'org_id', 'org_name', 'date_updated']

    def get_org_name(self, form):
        return self.context['organizations'].get(form.org_id, '')


class TicketFormSerializer(TicketFormSummarySerializer):
    workflow_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    date_updated = serializers.DateTimeField(format='iso-8601', required=False)
    source_ticket_id = serializers.UUIDField(required=False, allow_null=True, write_only=True)
    request_data = serializers.JSONField(write_only=True, default=dict)

    class Meta(TicketFormSummarySerializer.Meta):
        fields = TicketFormSummarySerializer.Meta.fields + [
            'workflow_id', 'comment', 'request_data', 'source_ticket_id',
        ]
        extra_kwargs = {key: {'default': ''} for key in ('title', 'name', 'comment')}

    def validate(self, attrs):
        request = self.context['request']
        org_id = attrs['org_id']
        if org_id not in self.context['organizations']:
            raise PermissionDenied()
        updated_at = attrs.pop('date_updated', None)
        if self.instance:
            check_form_version(self.instance, updated_at)
            for key in ('kind', 'org_id', 'type'):
                if attrs[key] != getattr(self.instance, key):
                    raise serializers.ValidationError({key: gettext('This field cannot be changed.')})
            attrs.setdefault('source_ticket_id', self.instance.source_ticket_id)
        if attrs['kind'] == TicketForm.Kind.template:
            if not attrs['name']:
                raise serializers.ValidationError({'name': gettext('Enter a template name.')})
            attrs['source_ticket_id'] = None
        else:
            attrs['name'] = ''
            if attrs.get('source_ticket_id'):
                source_info(attrs['source_ticket_id'], request.user, attrs['type'], self.context['organizations'])

        plugin = get_ticket_plugin(attrs['type'])
        if not plugin.self_service:
            raise serializers.ValidationError({'type': gettext('This ticket type is created by its business entrypoint.')})
        attrs['request_data'] = clean_form_data(plugin, attrs['kind'], attrs['request_data'], request, org_id)
        if attrs['workflow_id'] and not available_workflow(
                attrs['workflow_id'], org_id, plugin.type, attrs['request_data'], request.user):
            raise serializers.ValidationError({'workflow_id': gettext('Select an enabled, published workflow for this organization and type.')})
        attrs['schema_version'] = plugin.schema_version
        return attrs

    def to_representation(self, form):
        result = super().to_representation(form)
        if self.context['view'].action != 'retrieve':
            return result
        request = self.context['request']
        result.update(prefill_form(form, request))
        if form.workflow_id and not available_workflow(
                form.workflow_id, form.org_id, form.type, result['request_data'], request.user):
            result['workflow_id'] = None
            warnings = result['warnings']
            if isinstance(warnings, dict):
                warnings['workflow'] = True
            else:
                warnings.append('workflow')
        if form.source_ticket_id:
            result['source_ticket'] = source_info(
                form.source_ticket_id, request.user, form.type, self.context['organizations'],
            )
        return result
