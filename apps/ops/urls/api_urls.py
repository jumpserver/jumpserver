# ~*~ coding: utf-8 ~*~
from __future__ import unicode_literals

from typing import Any

from django.urls import path
from rest_framework.routers import DefaultRouter
from rest_framework_bulk.routes import BulkRouter

from .. import api

app_name = "ops"

PROJECT_FILE_ACTIONS: dict[str, Any] = {'get': 'retrieve', 'post': 'create', 'patch': 'partial_update', 'delete': 'destroy'}

router = DefaultRouter()
bulk_router = BulkRouter()

bulk_router.register(r'scripts', api.ScriptViewSet, 'script')
bulk_router.register(r'projects', api.ProjectViewSet, 'project')
bulk_router.register(r'job-templates', api.JobTemplateViewSet, 'job-template')
bulk_router.register(r'credentials', api.CredentialViewSet, 'credential')
bulk_router.register(r'variable-sets', api.VariableSetViewSet, 'variable-set')
bulk_router.register(r'inventories', api.InventoryViewSet, 'inventory')
# Compatibility aliases of the renamed resources (design 11.2, R1); kept for one major
# version (Luna command snippets use adhocs/). Hidden from the API schema.
bulk_router.register(r'adhocs', api.AdHocCompatViewSet, 'adhoc')
bulk_router.register(r'playbooks', api.PlaybookCompatViewSet, 'playbook')
bulk_router.register(r'jobs', api.JobCompatViewSet, 'job')
bulk_router.register(r'variables', api.VariableViewSet, 'variable')
bulk_router.register(r'job-executions', api.JobExecutionViewSet, 'job-execution')
router.register(r'job-execution-hosts', api.JobExecutionHostViewSet, 'job-execution-host')
router.register(r'library-items', api.LibraryItemViewSet, 'library-item')
router.register(r'chen-favorites', api.ChenFavoriteViewSet, 'chen-favorite')
router.register(r'celery/period-tasks', api.CeleryPeriodTaskViewSet, 'celery-period-task')

router.register(r'tasks', api.CeleryTaskViewSet, 'task')
router.register(r'task-executions', api.CeleryTaskExecutionViewSet, 'task-executions')

urlpatterns = [
    path('celery/monitor/', api.CeleryMonitorAPIView.as_view(), name='celery-monitor'),
    path('celery/monitor/stop/', api.CeleryMonitorStopAPIView.as_view(), name='celery-monitor-stop'),
    path('project/<uuid:pk>/file/', api.ProjectFileViewSet.as_view(PROJECT_FILE_ACTIONS), name='project-file'),
    path('playbook/<uuid:pk>/file/', api.PlaybookFileCompatViewSet.as_view(PROJECT_FILE_ACTIONS),
         name='playbook-file'),
    path('variables/help/', api.JobRunVariableHelpAPIView.as_view(), name='variable-help'),
    path('job-execution/task-detail/<uuid:task_id>/', api.JobExecutionTaskDetail.as_view(), name='task-detail'),
    path('job-execution/result/<uuid:task_id>/', api.JobExecutionResultViewSet.as_view({
        'get': 'retrieve',
    }), name='execution-result'),
    path('username-hints/', api.UsernameHintsAPI.as_view(), name='username-hints'),
    path('quick-accounts/', api.QuickAccountsAPI.as_view(), name='quick-accounts'),
    path('quick-targets/', api.QuickTargetsAPI.as_view(), name='quick-targets'),
    path('classified-hosts/', api.ClassifiedHostsAPI.as_view(), name='classified-hosts'),
]

urlpatterns += (router.urls + bulk_router.urls)
