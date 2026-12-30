# -*- coding: utf-8 -*-
#
from uuid import UUID

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from accounts.const import AutomationTypes
from accounts.models import (
    CheckAccountAutomation,
    AccountRisk,
    RiskChoice,
    CheckAccountEngine,
)
from accounts.risk_batch import BATCH_ACTIONS
from accounts.risk_handlers import TYPE_CHOICES
from assets.models import Asset
from common.const import ConfirmOrIgnore
from common.serializers.fields import ObjectRelatedField, LabeledChoiceField
from common.utils import get_logger
from .base import BaseAutomationSerializer, AutomationListSerializerMixin

logger = get_logger(__file__)

__all__ = [
    "CheckAccountAutomationSerializer",
    "CheckAccountAutomationListSerializer",
    "AccountRiskSerializer",
    "CheckAccountEngineSerializer",
    "AssetRiskSerializer",
    "HandleRiskSerializer",
    "BatchRiskPlanSerializer",
    "BatchRiskActionSerializer",
    "BatchRiskHandleSerializer",
]


class AccountRiskSerializer(serializers.ModelSerializer):
    asset = ObjectRelatedField(
        queryset=Asset.objects.all(), required=False, label=_("Asset")
    )
    risk = LabeledChoiceField(
        choices=RiskChoice.choices, required=False, read_only=True, label=_("Risk")
    )
    status = LabeledChoiceField(
        choices=ConfirmOrIgnore.choices, required=False, label=_("Status")
    )

    class Meta:
        model = AccountRisk
        fields = [
            "id", "asset", "username", "risk", "status",
            "date_created", "details",
        ]

    @classmethod
    def setup_eager_loading(cls, queryset):
        return queryset.select_related("asset")


class RiskSummarySerializer(serializers.Serializer):
    risk = serializers.CharField(max_length=128)
    count = serializers.IntegerField()


class AssetRiskSerializer(serializers.Serializer):
    id = serializers.CharField(max_length=128, required=False, source="asset__id")
    name = serializers.CharField(max_length=128, required=False, source="asset__name")
    address = serializers.CharField(
        max_length=128, required=False, source="asset__address"
    )
    platform = serializers.CharField(
        max_length=128, required=False, source="asset__platform__name"
    )
    risk_total = serializers.IntegerField()
    risk_summary = serializers.SerializerMethodField()

    @staticmethod
    def get_risk_summary(obj) -> dict:
        summary = {}
        for risk in RiskChoice.choices:
            summary[f"{risk[0]}_count"] = obj.get(f"{risk[0]}_count", 0)
        return summary


class HandleRiskSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=128)
    asset = serializers.PrimaryKeyRelatedField(queryset=Asset.objects)
    action = serializers.ChoiceField(choices=TYPE_CHOICES)
    risk = serializers.ChoiceField(choices=RiskChoice.choices, allow_null=True, allow_blank=True)


class BatchRiskPlanSerializer(serializers.Serializer):
    ids = serializers.ListField(child=serializers.UUIDField(), min_length=1, max_length=500)

    def validate_ids(self, ids: list[UUID]) -> list[UUID]:
        if len(set(ids)) != len(ids):
            raise serializers.ValidationError(_("Duplicate risk IDs are not allowed."))
        return ids


class BatchRiskActionSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    actions = serializers.ListField(child=serializers.ChoiceField(choices=BATCH_ACTIONS))


class BatchRiskHandleSerializer(BatchRiskPlanSerializer):
    action = serializers.ChoiceField(choices=BATCH_ACTIONS)
    comment = serializers.CharField(required=False, allow_blank=True, max_length=1024, trim_whitespace=False)


class CheckAccountAutomationSerializer(BaseAutomationSerializer):
    class Meta:
        model = CheckAccountAutomation
        read_only_fields = BaseAutomationSerializer.Meta.read_only_fields
        fields = (
                BaseAutomationSerializer.Meta.fields
                + ["engines"]
                + read_only_fields
        )
        extra_kwargs = BaseAutomationSerializer.Meta.extra_kwargs

    @property
    def model_type(self):
        return AutomationTypes.check_account

    @staticmethod
    def validate_engines(engines):
        valid_slugs = {i['slug'] for i in CheckAccountEngine.get_default_engines()}

        if not engines:
            raise serializers.ValidationError(_("At least one engine is required"))
        if not all(engine in valid_slugs for engine in engines):
            raise serializers.ValidationError(_("Invalid engine id"))

        return list(dict.fromkeys(engines))


class CheckAccountAutomationListSerializer(
    AutomationListSerializerMixin, CheckAccountAutomationSerializer
):
    class Meta(CheckAccountAutomationSerializer.Meta):
        relation_count_fields = {'assets_amount': 'assets', 'nodes_amount': 'nodes'}
        fields = [
            f for f in CheckAccountAutomationSerializer.Meta.fields
            if f not in ('assets', 'nodes', 'recipients')
        ] + ['assets_amount', 'nodes_amount']


class CheckAccountEngineSerializer(serializers.ModelSerializer):
    class Meta:
        model = CheckAccountEngine
        fields = ["id", "name", "slug", "comment"]
        read_only_fields = ["slug"]
