from rest_framework.routers import DefaultRouter
from rest_framework_bulk.routes import BulkRouter

from .. import api

app_name = 'workspaces'

router = DefaultRouter()
bulk_router = BulkRouter()

router.register(r'workspaces', api.WorkspaceViewSet, 'workspace')
router.register(r'my-workspaces', api.MyWorkspaceViewSet, 'my-workspace')
router.register(r'members', api.WorkspaceMemberViewSet, 'member')
router.register(r'pool-assets', api.WorkspacePoolAssetViewSet, 'pool-asset')
router.register(r'asset-grants', api.WorkspaceAssetGrantViewSet, 'asset-grant')
router.register(r'asset-requests', api.WorkspaceAssetRequestViewSet, 'asset-request')
bulk_router.register(r'auto-approval-rules', api.WorkspaceAssetAutoApprovalRuleViewSet, 'auto-approval-rule')

urlpatterns = router.urls + bulk_router.urls
