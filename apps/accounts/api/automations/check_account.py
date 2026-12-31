# -*- coding: utf-8 -*-
#
from django.contrib.auth.models import PermissionsMixin
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q, Count, F
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, MethodNotAllowed
from rest_framework.request import Request
from rest_framework.response import Response

from accounts import serializers
from accounts.api.account.account import AccountTreeListViewSet
from accounts.const import AutomationTypes
from accounts.models import (
    CheckAccountAutomation,
    AccountRisk,
    RepeatedPasswordMember,
    RiskChoice,
    CheckAccountEngine,
    AutomationExecution,
)
from assets.models import Asset
from common.api import JMSModelViewSet
from common.permissions import IsValidLicense
from common.utils import many_get
from orgs.mixins.api import OrgBulkModelViewSet
from rbac.permissions import RBACPermission
from .base import (
    AutomationExecutionViewSet, AutomationAssetsListApi, AutomationRemoveAssetApi,
    AutomationAddAssetApi, AutomationNodeAddRemoveApi
)
from ...filters import (
    AccountRiskFilterSet, CheckAccountAutomationFilterSet,
    NodeFilterBackend,
)
from ...risk_batch import handle_risk_group, plan_risk_actions
from ...risk_handlers import RiskHandler

__all__ = [
    "CheckAccountAutomationViewSet",
    "CheckAccountExecutionViewSet",
    "AccountRiskViewSet",
    "CheckAccountEngineViewSet",
    "CheckAccountAssetsListApi", "CheckAccountRemoveAssetApi",
    "CheckAccountAddAssetApi", "CheckAccountNodeAddRemoveApi",
]


class CheckAccountAutomationViewSet(OrgBulkModelViewSet):
    model = CheckAccountAutomation
    filterset_class = CheckAccountAutomationFilterSet
    search_fields = ("name",)
    permission_classes = [RBACPermission, IsValidLicense]
    serializer_classes = {
        'default': serializers.CheckAccountAutomationSerializer,
        'list': serializers.CheckAccountAutomationListSerializer,
    }


class CheckAccountExecutionViewSet(AutomationExecutionViewSet):
    rbac_perms = (
        ("list", "accounts.view_checkaccountexecution"),
        ("retrieve", "accounts.view_checkaccountexecution"),
        ("create", "accounts.add_checkaccountexecution"),
        ("adhoc", "accounts.add_checkaccountexecution"),
        ("report", "accounts.view_checkaccountexecution"),
    )
    ordering = ("-date_created",)
    tp = AutomationTypes.check_account
    permission_classes = [RBACPermission, IsValidLicense]

    def get_queryset(self):
        queryset = super().get_queryset()
        queryset = queryset.filter(type=self.tp)
        return queryset

    @action(methods=["get"], detail=False, url_path="adhoc")
    def adhoc(self, request, *args, **kwargs):
        asset_id = request.query_params.get("asset_id")
        if not asset_id:
            return Response(status=400, data={"asset_id": "This field is required."})

        asset = get_object_or_404(Asset, pk=asset_id)
        name = "Check asset risk: {}".format(asset.name)
        execution = AutomationExecution()
        execution.snapshot = {
            "assets": [asset_id],
            "nodes": [],
            "type": AutomationTypes.check_account,
            "engines": "__all__",
            "name": name,
        }
        execution.save()
        execution.start()
        report = execution.manager.gen_report()
        return HttpResponse(report)


@extend_schema_view(
    create=extend_schema(exclude=True),
    update=extend_schema(exclude=True),
    partial_update=extend_schema(exclude=True),
    bulk_update=extend_schema(exclude=True),
    partial_bulk_update=extend_schema(exclude=True),
)
class AccountRiskViewSet(AccountTreeListViewSet):
    tree_views = ('assets', 'types')
    model = AccountRisk
    search_fields = ["username", "asset__name"]
    filterset_class = AccountRiskFilterSet
    extra_filter_backends = [NodeFilterBackend]
    permission_classes = [RBACPermission, IsValidLicense]
    serializer_classes = {
        "default": serializers.AccountRiskSerializer,
        "assets": serializers.AssetRiskSerializer,
        "handle": serializers.HandleRiskSerializer,
        "batch_plan": serializers.BatchRiskPlanSerializer,
        "batch_handle": serializers.BatchRiskHandleSerializer,
        "tree_metrics": serializers.AccountTreeMetricsQuerySerializer,
    }
    ordering_fields = ("asset", "risk", "status", "username", "date_created")
    ordering = ("status", "asset", "date_created")
    rbac_perms = {
        "repeated_accounts": "accounts.view_accountrisk",
        "sync_accounts": "assets.add_accountrisk",
        "assets": "accounts.view_accountrisk",
        "handle": "accounts.change_accountrisk",
        "batch_plan": "accounts.view_accountrisk",
        "batch_handle": ["accounts.view_accountrisk", "accounts.change_accountrisk"],
        "tree_metrics": "accounts.view_accountrisk",
    }

    def update(self, request, *args, **kwargs):
        raise MethodNotAllowed(request.method)

    def create(self, request, *args, **kwargs):
        raise MethodNotAllowed(request.method)

    def bulk_update(self, request, *args, **kwargs):
        raise MethodNotAllowed(request.method)

    @action(methods=["get"], detail=True, url_path="repeated-accounts")
    def repeated_accounts(self, request: Request, pk: str) -> Response:
        risk = self.get_object()
        if risk.risk != RiskChoice.repeated_password:
            raise Http404

        members = RepeatedPasswordMember.objects.none()
        user = request.user
        if risk.repeat_check_id and isinstance(user, PermissionsMixin) and user.has_perms([
            'accounts.view_account', 'assets.view_asset',
        ]):
            snapshot = RepeatedPasswordMember.objects.filter(
                execution_id=risk.repeat_check_id, execution__org_id=risk.org_id,
                account__org_id=risk.org_id, account__asset__org_id=risk.org_id,
            )
            group = snapshot.filter(account_id=risk.account_id, account__asset_id=risk.asset_id)
            members = snapshot.filter(group_id__in=group.values('group_id')).exclude(account_id=risk.account_id)

        rows = members.order_by('account__asset__name', 'account__username', 'account_id').values(
            asset=F('account__asset__name'), username=F('account__username')
        )
        self.page_default_limit = 20
        response = self.get_paginated_response(self.paginate_queryset(rows))
        response.data['requires_rescan'] = risk.repeat_check_id is None
        return response

    @action(methods=["get"], detail=False, url_path="assets")
    def assets(self, request, *args, **kwargs):
        annotations = {
            f"{risk[0]}_count": Count("id", filter=Q(risk=risk[0]))
            for risk in RiskChoice.choices
        }
        queryset = (
            AccountRisk.objects.select_related(
                "asset", "asset__platform"
            )  # 使用 select_related 来优化 asset 和 asset__platform 的查询
            .values(
                "asset__id", "asset__name", "asset__address", "asset__platform__name"
            )  # 添加需要的字段
            .annotate(risk_total=Count("id"))  # 计算风险总数
            .annotate(**annotations)  # 使用上面定义的 annotations 进行计数
        )
        return self.get_paginated_response_from_queryset(queryset)

    @extend_schema(responses={200: serializers.BatchRiskActionSerializer(many=True)})
    @action(methods=["post"], detail=False, url_path="batch-plan", pagination_class=None)
    def batch_plan(self, request: Request) -> Response:
        serializer = serializers.BatchRiskPlanSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        ids = serializer.validated_data['ids']
        plan = plan_risk_actions(request, ids)
        results = [{'id': pk, 'actions': plan.get(pk, [])} for pk in ids]
        return Response(serializers.BatchRiskActionSerializer(results, many=True).data)

    @extend_schema(responses={200: serializers.AccountRiskSerializer(many=True)})
    @action(methods=["post"], detail=False, url_path="batch-handle", pagination_class=None)
    def batch_handle(self, request: Request) -> Response:
        serializer = serializers.BatchRiskHandleSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        risks = handle_risk_group(request, data['ids'], data['action'])
        return Response(serializers.AccountRiskSerializer(risks, many=True).data)

    @action(methods=["post"], detail=False, url_path="handle")
    def handle(self, request, *args, **kwargs):
        s = self.get_serializer(data=request.data)
        s.is_valid(raise_exception=True)

        asset, username, act, risk = many_get(
            s.validated_data, ("asset", "username", "action", "risk")
        )
        handler = RiskHandler(asset=asset, username=username, request=self.request)

        try:
            risk = handler.handle(act, risk)
            s = serializers.AccountRiskSerializer(instance=risk)
            return Response(data=s.data)
        except APIException:
            raise
        except Exception as e:
            return Response(status=400, data=str(e))


class CheckAccountEngineViewSet(JMSModelViewSet):
    search_fields = ("name",)
    serializer_class = serializers.CheckAccountEngineSerializer
    permission_classes = [RBACPermission, IsValidLicense]
    perm_model = CheckAccountEngine
    http_method_names = ['get', 'options']

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return CheckAccountEngine.objects.none()

        return CheckAccountEngine.get_default_engines()

    def get_object(self):
        pk = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        try:
            engine_id = str(CheckAccountEngine._meta.pk.to_python(pk))
        except (DjangoValidationError, TypeError, ValueError):
            raise Http404 from None

        for engine in self.filter_queryset(self.get_queryset()):
            if engine['id'] == engine_id:
                self.check_object_permissions(self.request, engine)
                return engine
        raise Http404

    def filter_queryset(self, queryset: list):
        search = self.request.GET.get('search')
        if search is not None:
            queryset = [
                item for item in queryset
                if search in str(item['name']) or search in str(item['comment'])
            ]
        return queryset


class CheckAccountAssetsListApi(AutomationAssetsListApi):
    model = CheckAccountAutomation


class CheckAccountRemoveAssetApi(AutomationRemoveAssetApi):
    model = CheckAccountAutomation


class CheckAccountAddAssetApi(AutomationAddAssetApi):
    model = CheckAccountAutomation


class CheckAccountNodeAddRemoveApi(AutomationNodeAddRemoveApi):
    model = CheckAccountAutomation
