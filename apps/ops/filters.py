from django.db.models import Q, QuerySet
from django.utils.translation import gettext_lazy as _
from django_filters import rest_framework as filters

from common.drf.filters import BaseFilterSet
from ops.const import AdHocModules, JobHostStatus, JobStatus, Types
from ops.models import Script, JobTemplate, JobExecution, JobExecutionHost, Project


class JobTemplateFilterSet(BaseFilterSet):
    execution_source = filters.ChoiceFilter(
        choices=[('inline', _('Command')), ('script', _('Script')), ('playbook', _('Playbook project')), ('project', _('Project'))],
        label=_('Type'), method='filter_execution_source',
    )

    @staticmethod
    def filter_execution_source(queryset: QuerySet, name: str, value: str) -> QuerySet:
        # Keep type=adhoc compatible with clients that expect both commands and scripts.
        if value == 'project':
            return queryset.filter(Q(project__isnull=False) | Q(script__isnull=False) | Q(type=Types.playbook))
        if value == 'playbook':
            return queryset.filter(type=Types.playbook)
        return queryset.filter(type=Types.adhoc, project__isnull=True, script__isnull=value == 'inline')

    class Meta:
        model = JobTemplate
        fields = [
            'id', 'name', 'type', 'module', 'is_periodic', 'comment',
        ]


class ScriptFilterSet(BaseFilterSet):
    module = filters.ChoiceFilter(
        choices=AdHocModules.choices, label=_('Module')
    )
    creator = filters.UUIDFilter(
        field_name='creator_id', label=_('Creator ID')
    )

    class Meta:
        model = Script
        fields = [
            'id', 'name', 'module', 'args', 'creator', 'comment',
        ]


class ProjectFilterSet(BaseFilterSet):
    creator = filters.UUIDFilter(
        field_name='creator_id', label=_('Creator ID')
    )

    class Meta:
        model = Project
        fields = [
            'id', 'name', 'creator', 'source_type', 'kind', 'comment',
        ]


class ProjectCatalogFilterSet(ProjectFilterSet):
    class Meta(ProjectFilterSet.Meta):
        fields_operator = {
            'id': ['exact'], 'creator': ['exact'], 'kind': ['exact'], 'source_type': ['exact'],
            'name': ['icontains', 'exact'], 'comment': ['icontains', 'exact'],
        }


class JobExecutionFilterSet(BaseFilterSet):
    job_template = filters.UUIDFilter(field_name='job_template_id', label=_('Job template ID'))
    # Deprecated name of `job_template`.
    job_id = filters.UUIDFilter(field_name='job_template_id', label=_('Job template ID'))
    task_id = filters.UUIDFilter(label=_('Task ID'))
    status = filters.ChoiceFilter(
        choices=JobStatus.choices, label=_('Status')
    )
    job_type = filters.ChoiceFilter(
        choices=Types.choices, label=_('Job type')
    )
    creator = filters.UUIDFilter(
        field_name='creator_id', label=_('Creator ID')
    )

    class Meta:
        model = JobExecution
        fields = [
            'id', 'task_id', 'job_template', 'job_id', 'material', 'job_type', 'status',
            'creator',
        ]


class JobExecutionHostFilterSet(BaseFilterSet):
    execution = filters.UUIDFilter(field_name='execution_id', label=_('Execution ID'))
    status = filters.CharFilter(
        method='filter_status', label=_('Status'), help_text=_('One status, or several separated by commas'),
    )

    class Meta:
        model = JobExecutionHost
        fields = ['execution', 'status', 'host', 'asset']

    @staticmethod
    def filter_status(queryset, name, value):
        statuses = [item for item in (value or '').split(',') if item in JobHostStatus.values]
        return queryset.filter(status__in=statuses) if statuses else queryset
