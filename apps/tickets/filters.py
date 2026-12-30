from django.db.models import Exists, OuterRef, Q, QuerySet, TextField
from django.db.models.functions import Cast
from django.utils.translation import gettext_lazy as _
from django_filters import rest_framework as filters

from common.drf.filters import BaseFilterSet, ResourceFilter
from common.utils import UUID_PATTERN
from orgs.models import Organization
from orgs.utils import tmp_to_root_org
from tickets.const import TicketOrigin
from tickets.models import (
    Ticket, ApprovalTask, Workflow,
)
from assets.models import Asset
from tickets.workflow.const import WorkflowStatus

# Keep narrow searches in SQL and cap the number of JSON substring predicates.
ASSET_SEARCH_INLINE_LIMIT = 3
ASSET_SEARCH_BATCH_SIZE = 500


class WorkflowFilter(BaseFilterSet):
    status = filters.ChoiceFilter(choices=WorkflowStatus.choices, method='filter_status', label=_('Status'))

    class Meta:
        model = Workflow
        fields = ['type', 'enabled', 'status']

    @staticmethod
    def filter_status(queryset, name, value):
        if value == WorkflowStatus.archived:
            return queryset.filter(archived=True)
        return queryset.filter(archived=False, enabled=value == WorkflowStatus.enabled)


class TicketFilter(BaseFilterSet):
    applicant = filters.UUIDFilter(
        field_name='applicant_id', label=_('Applicant ID')
    )
    beneficiary = filters.UUIDFilter(
        field_name='beneficiaries__user_id', label=_('Beneficiary ID')
    )
    assignees__id = filters.UUIDFilter(
        method='filter_assignees_id', label=_('Pending approver ID'),
        help_text=_('Tickets waiting for this user to review.'),
    )
    processed_by = filters.UUIDFilter(
        method='filter_processed_by', label=_('Past approver ID'),
        help_text=_('Tickets this user approved, rejected or transferred.'),
    )
    cc_users__id = filters.UUIDFilter(
        field_name='cc_users__id', label=_('CC users'), distinct=True,
    )
    relevant_asset = ResourceFilter(
        method='filter_relevant_asset',
        label=_('Relevant asset name or address'),
        display_labels={
            'name': _('Relevant asset name'),
            'address': _('Relevant asset address'),
        },
    )
    relevant_command = filters.CharFilter(
        method='filter_relevant_command', label=_('Relevant command')
    )
    applicant_username_name = ResourceFilter(
        method='filter_applicant_username_name',
        label=_('Applicant name or username'),
        display_labels={
            'name': _('Applicant name'),
            'username': _('Applicant username'),
        },
    )
    state = filters.CharFilter(
        method='filter_state', label=_('Approval result')
    )
    status = filters.CharFilter(
        field_name='status', label=_('Ticket status')
    )
    origin = filters.ChoiceFilter(
        field_name='origin', choices=TicketOrigin.choices,
        label=_('Ticket origin'),
    )
    org_name = filters.CharFilter(
        method='filter_org_name', label=_('Organization name')
    )

    class Meta:
        model = Ticket
        fields = (
            'id', 'title', 'serial_num', 'type', 'state', 'status', 'origin',
            'applicant', 'beneficiary', 'applicant_username_name', 'assignees__id', 'processed_by',
            'cc_users__id',
            'relevant_asset', 'relevant_command', 'org_name', 'org_id',
        )
        fields_operator = {
            'assignees__id': ('exact',),
            'cc_users__id': ('exact',),
            'org_id': ('exact', 'in'),
            'state': ('exact',),
            'status': ('exact',),
            'origin': ('exact',),
            'relevant_asset': ('icontains',),
            'relevant_command': ('icontains',),
            'applicant_username_name': ('icontains',),
            'org_name': ('icontains',),
        }

    @staticmethod
    def filter_org_name(queryset, name, value):
        matched_org_ids = Organization.objects.filter(
            name__icontains=value
        ).values_list('id', flat=True)

        matched_org_ids = [str(_id) for _id in matched_org_ids]
        if not matched_org_ids:
            return queryset.none()

        return queryset.filter(org_id__in=matched_org_ids)

    @staticmethod
    def filter_assignees_id(queryset, name, value):
        current_assignee_tickets = ApprovalTask.objects.filter(
            node_instance__instance__ticket_id=OuterRef('pk'),
            state='pending', node_instance__instance__state='running',
            assignee_id=value,
        )
        return queryset.filter(Exists(current_assignee_tickets))

    @staticmethod
    def filter_processed_by(queryset, name, value):
        tasks = ApprovalTask.objects.filter(
            node_instance__instance__ticket_id=OuterRef('pk'), assignee_id=value,
            state__in=['approved', 'rejected', 'transferred'],
        )
        return queryset.filter(Exists(tasks))

    @staticmethod
    def filter_relevant_asset(queryset: QuerySet[Ticket], name: str, value: str) -> QuerySet[Ticket]:
        with tmp_to_root_org():
            assets = Asset.objects.filter(Q(name__icontains=value) | Q(address__icontains=value))
            ids = assets.order_by().values_list('pk', flat=True)
            asset_ids = {str(pk) for pk in ids.iterator(chunk_size=ASSET_SEARCH_BATCH_SIZE)}

        # Text in old requests and snapshots can still match a deleted asset.
        matches = Q(request_data__apply_run_asset__icontains=value) | Q(rel_snapshot__icontains=value)
        if len(asset_ids) <= ASSET_SEARCH_INLINE_LIMIT:
            for asset_id in asset_ids:
                matches |= Q(request_data__icontains=asset_id)
        else:
            # Scan only the caller's visible tickets. Reading JSON as text keeps
            # nested plugin fields and embedded UUIDs searchable without decoding it.
            rows = queryset.order_by().values_list('pk', Cast('request_data', TextField()))
            ticket_ids = {
                pk for pk, data in rows.iterator(chunk_size=ASSET_SEARCH_BATCH_SIZE)
                if any(m.group().lower() in asset_ids for m in UUID_PATTERN.finditer(data))
            }
            matches |= Q(pk__in=ticket_ids)
        return queryset.filter(matches)

    @staticmethod
    def filter_relevant_command(queryset, name, value):
        return queryset.filter(request_data__apply_run_command__icontains=value)

    @staticmethod
    def filter_applicant_username_name(queryset, name, value):
        return queryset.filter(
            Q(applicant__name__icontains=value) |
            Q(applicant__username__icontains=value)
        )

    @staticmethod
    def filter_state(queryset, name, value):
        if value == 'all':
            return queryset
        return queryset.filter(state=value)
