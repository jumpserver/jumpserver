from rest_framework import serializers
from django.utils.translation import gettext_lazy as _
from orgs.models import Organization
from orgs.utils import current_org, tmp_to_root_org
from tickets.models import Workflow
from tickets.workflow.approvers import available_users


class WorkflowACLSerializerMixin(serializers.Serializer):
    workflow = serializers.UUIDField(required=False, allow_null=True)
    workflow_name = serializers.CharField(
        source='workflow.display_name', read_only=True, default='', label=_('Approval workflow'),
    )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data['workflow'] = str(instance.workflow_id) if instance.workflow_id else None
        data['workflow_requires_reviewers'] = bool(
            instance.workflow_id and instance.workflow.requires_acl_reviewers
        )
        return data

    def validate(self, attrs):
        attrs = super().validate(attrs)
        action = attrs.get('action', getattr(self.instance, 'action', None))
        workflow = attrs.get('workflow', getattr(self.instance, 'workflow', None))
        if action == 'review' and (not workflow or workflow.requires_acl_reviewers):
            reviewers = attrs.get('reviewers')
            if reviewers is None:
                reviewers = self.instance.reviewers.all() if self.instance else []
            org_id = (Organization.ROOT_ID if self.Meta.model._meta.model_name == 'loginacl'
                      else str(current_org.id))
            if not available_users(org_id).filter(pk__in=[user.pk for user in reviewers]).exists():
                raise serializers.ValidationError({
                    'reviewers': _(
                        'Select at least one active, unexpired reviewer from this organization.'
                    ),
                })
        return attrs

    def validate_workflow(self, value):
        if value is None:
            return None
        types = {'loginacl': 'login_confirm', 'loginassetacl': 'login_asset_confirm',
                 'commandfilteracl': 'command_confirm'}
        ticket_type = types[self.Meta.model._meta.model_name]
        org_id = Organization.ROOT_ID if ticket_type == 'login_confirm' else str(current_org.id)
        with tmp_to_root_org():
            workflow = Workflow.objects.select_for_update().filter(
                pk=value, type=ticket_type, org_id__in=[org_id, Organization.ROOT_ID],
                is_system=False, enabled=True, active_version__published_at__isnull=False,
            ).first()
        if not workflow:
            raise serializers.ValidationError(
                'Select an enabled workflow for this ACL type and organization.'
            )
        return workflow
