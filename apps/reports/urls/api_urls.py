from django.urls import path
from rest_framework_bulk.routes import BulkRouter

from reports import api
from reports.api.delivery import ReportDeliveryViewSet

app_name = 'reports'

router = BulkRouter()
router.register('reports', api.ReportViewSet, 'report')
router.register('audit-reports', api.AuditReportViewSet, 'audit-report')
router.register('report-subscriptions', ReportDeliveryViewSet, 'report-subscription')

urlpatterns = [
    path('reports/users/', api.UserReportApi.as_view(), name='user-list'),
    path('reports/user-change-password/', api.UserChangeSecretApi.as_view(), name='user-change-password'),
    path('reports/asset-statistic/', api.AssetStatisticApi.as_view(), name='asset-statistic'),
    path('reports/asset-activity/', api.AssetActivityApi.as_view(), name='asset-activity'),
    path('reports/account-statistic/', api.AccountStatisticApi.as_view(), name='account-statistic'),
    path('reports/account-automation/', api.AccountAutomationApi.as_view(), name='account-automation'),
]

urlpatterns += router.urls
