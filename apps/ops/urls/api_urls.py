# ~*~ coding: utf-8 ~*~
from __future__ import unicode_literals

from django.urls import path
from rest_framework.routers import DefaultRouter
from rest_framework_bulk.routes import BulkRouter

from .. import api

app_name = "ops"

router = DefaultRouter()
bulk_router = BulkRouter()

bulk_router.register(r'adhocs', api.AdHocViewSet, 'adhoc')
bulk_router.register(r'playbooks', api.PlaybookViewSet, 'playbook')
bulk_router.register(r'jobs', api.JobViewSet, 'job')
bulk_router.register(r'variables', api.VariableViewSet, 'variable')
bulk_router.register(r'job-executions', api.JobExecutionViewSet, 'job-execution')
router.register(r'workspaces', api.WorkspaceViewSet, 'workspace')
router.register(r'my-workspaces', api.MyWorkspaceViewSet, 'my-workspace')
router.register(r'workspace-members', api.WorkspaceMemberViewSet, 'workspace-member')
router.register(r'workspace-pool-assets', api.WorkspacePoolAssetViewSet, 'workspace-pool-asset')
router.register(r'workspace-asset-grants', api.WorkspaceAssetGrantViewSet, 'workspace-asset-grant')
router.register(r'workspace-asset-requests', api.WorkspaceAssetRequestViewSet, 'workspace-asset-request')
bulk_router.register(
    r'workspace-asset-auto-approval-rules', api.WorkspaceAssetAutoApprovalRuleViewSet,
    'workspace-asset-auto-approval-rule',
)
router.register(r'library-items', api.LibraryItemViewSet, 'library-item')
router.register(r'chen-favorites', api.ChenFavoriteViewSet, 'chen-favorite')
router.register(r'celery/period-tasks', api.CeleryPeriodTaskViewSet, 'celery-period-task')

router.register(r'tasks', api.CeleryTaskViewSet, 'task')
router.register(r'task-executions', api.CeleryTaskExecutionViewSet, 'task-executions')

urlpatterns = [
    path('celery/monitor/', api.CeleryMonitorAPIView.as_view(), name='celery-monitor'),
    path('celery/monitor/stop/', api.CeleryMonitorStopAPIView.as_view(), name='celery-monitor-stop'),
    path('playbook/<uuid:pk>/file/', api.PlaybookFileViewSet.as_view({
        'get': 'retrieve', 'post': 'create', 'patch': 'partial_update', 'delete': 'destroy',
    }), name='playbook-file'),
    path('variables/help/', api.JobRunVariableHelpAPIView.as_view(), name='variable-help'),
    path('job-execution/task-detail/<uuid:task_id>/', api.JobExecutionTaskDetail.as_view(), name='task-detail'),
    path('job-execution/result/<uuid:task_id>/', api.JobExecutionResultViewSet.as_view({
        'get': 'retrieve',
    }), name='execution-result'),
    path('username-hints/', api.UsernameHintsAPI.as_view(), name='username-hints'),
    path('classified-hosts/', api.ClassifiedHostsAPI.as_view(), name='classified-hosts'),
]

urlpatterns += (router.urls + bulk_router.urls)
