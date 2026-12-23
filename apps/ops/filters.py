from django.utils.translation import gettext_lazy as _
from django_filters import rest_framework as filters

from common.drf.filters import BaseFilterSet
from ops.const import AdHocModules, CreateMethods, JobHostStatus, JobStatus, Scope, Types
from ops.models import Script, JobTemplate, JobExecution, JobExecutionHost, Project


class JobTemplateFilterSet(BaseFilterSet):
    class Meta:
        model = JobTemplate
        fields = [
            'id', 'name', 'type', 'module', 'is_periodic', 'comment',
        ]


class ScriptFilterSet(BaseFilterSet):
    module = filters.ChoiceFilter(
        choices=AdHocModules.choices, label=_('Module')
    )
    scope = filters.ChoiceFilter(choices=Scope.choices, label=_('Scope'))
    creator = filters.UUIDFilter(
        field_name='creator_id', label=_('Creator ID')
    )

    class Meta:
        model = Script
        fields = [
            'id', 'name', 'module', 'args', 'scope', 'creator', 'comment',
        ]


class ProjectFilterSet(BaseFilterSet):
    scope = filters.ChoiceFilter(choices=Scope.choices, label=_('Scope'))
    creator = filters.UUIDFilter(
        field_name='creator_id', label=_('Creator ID')
    )
    create_method = filters.ChoiceFilter(
        choices=CreateMethods.choices, label=_('Create method')
    )

    class Meta:
        model = Project
        fields = [
            'id', 'name', 'scope', 'creator', 'create_method',
            'vcs_url', 'comment',
        ]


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
