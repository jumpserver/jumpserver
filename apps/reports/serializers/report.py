from django.utils.translation import gettext
from rest_framework import serializers

from assets.models import Asset
from reports.const import CREATABLE_REPORT_TYPES
from reports.models import Report, validate_report_payload
from reports.views import charts_map

__all__ = ['ReportSerializer']

ALLOWED_REPORT_DAYS = {1, 7, 30}


def get_report_chart_info(report_type: str) -> dict[str, str]:
    chart_info = charts_map.get(report_type, {})
    return {
        'title': str(chart_info.get('title') or report_type),
        'path': chart_info.get('path', ''),
    }


class ReportSerializer(serializers.ModelSerializer[Report]):
    days = serializers.IntegerField(required=False)
    title = serializers.SerializerMethodField()
    path = serializers.SerializerMethodField()
    supports_table_view = serializers.SerializerMethodField()
    actions = serializers.SerializerMethodField()

    class Meta:
        model = Report
        fields = [
            'id', 'name', 'tp', 'is_builtin', 'is_active',
            'days', 'filters',
            'title', 'path', 'supports_table_view', 'actions',
            'date_created', 'date_updated',
        ]
        read_only_fields = [
            'id', 'is_builtin', 'title', 'path', 'supports_table_view', 'actions',
            'date_created', 'date_updated',
        ]

    @staticmethod
    def get_title(obj: Report) -> str:
        return get_report_chart_info(obj.tp)['title']

    @staticmethod
    def get_path(obj: Report) -> str:
        return get_report_chart_info(obj.tp)['path']

    @staticmethod
    def get_supports_table_view(obj: Report) -> bool:
        return True

    @staticmethod
    def get_actions(obj: Report) -> list[str]:
        return ['edit', 'delete']

    def validate_tp(self, value: str) -> str:
        if value not in CREATABLE_REPORT_TYPES:
            raise serializers.ValidationError(gettext('Unsupported report type'))
        if self.instance and self.instance.tp != value:
            raise serializers.ValidationError(gettext('Report type can not be modified'))
        return value

    def validate_days(self, value: int | str) -> int:
        try:
            normalized = int(value)
        except (TypeError, ValueError):
            raise serializers.ValidationError(gettext('Invalid days'))
        if normalized not in ALLOWED_REPORT_DAYS:
            raise serializers.ValidationError(gettext('Days must be one of: 1, 7, 30'))
        return normalized

    def validate_filters(self, value: object) -> dict:
        if not isinstance(value, dict):
            raise serializers.ValidationError(gettext('Filters must be a dict'))
        validate_report_payload(self.initial_data.get('tp') or getattr(self.instance, 'tp', ''), value)
        if value.get('asset_id') and not Asset.objects.filter(id=str(value.get('asset_id'))).exists():
            raise serializers.ValidationError({'filters': {'asset_id': gettext('Asset not found')}})
        return value

    def to_representation(self, instance: Report) -> dict:
        data = super().to_representation(instance)
        data['filters'] = data.get('filters') or {}
        return data
