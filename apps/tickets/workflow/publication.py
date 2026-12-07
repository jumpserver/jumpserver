from django.utils.translation import gettext
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from orgs.models import Organization
from tickets.models import Workflow, WorkflowVersion, WorkflowNode, WorkflowEdge
from .approvers import available_users, selected_users
from .definition import ACL_TICKET_TYPES, validate_definition
from .errors import WorkflowConfigurationError, WorkflowConflict


@transaction.atomic
def publish_workflow(
        workflow: Workflow, definition: object, *, actor: object = None, expected_version: int | None = None,
) -> WorkflowVersion:
    definition = validate_definition(definition)
    workflow = Workflow.objects.select_for_update().get(pk=workflow.pk)
    if workflow.archived:
        raise WorkflowConflict(gettext(
            'This workflow is archived and cannot be edited or published. Refresh the page to view it.'
        ))
    for node in definition['nodes']:
        if (node['type'] == 'approval' and node['config']['approvers']['type'] == 'acl_reviewers'
                and workflow.type not in ACL_TICKET_TYPES):
            raise WorkflowConfigurationError(gettext(
                'ACL reviewers are only available for ACL approval workflows.'
            ))
        if node['type'] == 'approval' and node['config']['approvers']['type'] == 'user_selector':
            selected_users(node['config']['approvers']['value'], workflow.org_id)
    if workflow.type == 'login_confirm':
        if workflow.org_id != Organization.ROOT_ID:
            raise WorkflowConfigurationError(gettext(
                'Login confirmation workflows can only be configured in the global organization.'
            ))
        for node in definition['nodes']:
            if node['type'] == 'approval' and node['config']['approvers']['type'] == 'org_admin':
                raise WorkflowConfigurationError(gettext(
                    'Login confirmation cannot use organization administrators in node "{node}". '
                    'Select specific users or a system role.'
                ).format(node=node['name'] or node['id']))
            if node['type'] == 'approval' and node['config']['approvers']['type'] == 'asset_owner':
                raise WorkflowConfigurationError(gettext(
                    'Login confirmation has no assets and cannot use asset owners in node "{node}". '
                    'Select another approver source.'
                ).format(node=node['name'] or node['id']))
    cc_user_ids = {user_id for node in definition['nodes'] if node['type'] == 'cc'
                   for user_id in node['config']['users']}
    if cc_user_ids:
        valid_ids = {str(pk) for pk in available_users(workflow.org_id).filter(pk__in=cc_user_ids).values_list('pk', flat=True)}
        if valid_ids != cc_user_ids:
            raise WorkflowConfigurationError(gettext('CC recipients must be active organization members.'))
    current = workflow.active_version.number if getattr(workflow, 'active_version_id') else 0
    if expected_version is not None and expected_version != current:
        raise WorkflowConflict(gettext('A newer version was published. Reload before publishing.'))
    versions = getattr(workflow, 'versions')
    number = (versions.aggregate(latest=Max('number'))['latest'] or 0) + 1
    version = WorkflowVersion.objects.create(
        workflow=workflow, number=number, created_by=str(actor)[:128] if actor else '',
    )
    nodes = {}
    for item in definition['nodes']:
        nodes[item['id']] = WorkflowNode.objects.create(
            version=version, key=item['id'], type=item['type'], name=item['name'], config=item['config'],
            position_x=item['position']['x'], position_y=item['position']['y'],
        )
    WorkflowEdge.objects.bulk_create([
        WorkflowEdge(version=version, source=nodes[edge['source']], target=nodes[edge['target']],
                     condition=edge['condition'], priority=edge['priority'])
        for edge in definition['edges']
    ])
    version.published_at = timezone.now()
    version.save(update_fields=['published_at'])
    workflow.active_version = version
    workflow.save(update_fields=['active_version', 'date_updated'])
    return version
