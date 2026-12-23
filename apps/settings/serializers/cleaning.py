from collections.abc import Mapping
from typing import Any

from django.conf import settings
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from notifications import webhooks

__all__ = ['CleaningSerializer']

MIN_VALUE= settings.LOG_KEEP_MIN_DAYS

class CleaningSerializer(serializers.Serializer):
    PREFIX_TITLE = _('Period clean')

    LOGIN_LOG_KEEP_DAYS = serializers.IntegerField(
        min_value=MIN_VALUE, max_value=9999,
        label=_("Login log retention days"),
    )
    TASK_LOG_KEEP_DAYS = serializers.IntegerField(
        min_value=MIN_VALUE, max_value=9999,
        label=_("Task log retention days"),
    )
    OPERATE_LOG_KEEP_DAYS = serializers.IntegerField(
        min_value=MIN_VALUE, max_value=9999,
        label=_("Operate log retention days"),
    )
    PASSWORD_CHANGE_LOG_KEEP_DAYS = serializers.IntegerField(
        min_value=MIN_VALUE, max_value=9999,
        label=_("Password change log retention days"),
    )
    FTP_LOG_KEEP_DAYS = serializers.IntegerField(
        min_value=MIN_VALUE, max_value=9999,
        label=_("FTP log retention days"),
    )
    CLOUD_SYNC_TASK_EXECUTION_KEEP_DAYS = serializers.IntegerField(
        min_value=MIN_VALUE, max_value=9999,
        label=_("Cloud sync task history retention days"),
    )
    JOB_EXECUTION_KEEP_DAYS = serializers.IntegerField(
        min_value=MIN_VALUE, max_value=9999,
        label=_("job execution retention days"),
    )
    ACTIVITY_LOG_KEEP_DAYS = serializers.IntegerField(
        min_value=MIN_VALUE, max_value=9999,
        label=_("Activity log retention days"),
    )
    TERMINAL_SESSION_KEEP_DURATION = serializers.IntegerField(
        min_value=MIN_VALUE, max_value=99999, required=True, label=_('Session log retention days'),
        help_text=_(
            'Cleanup removes expired asset session records, commands and local recordings. '
            'Recordings in external object storage are kept. The first scheduled cleanup after upgrade '
            'applies the current retention period to existing AI conversation audit logs in Core. '
            'Core deletes the entire audit record and all messages, including recent replies, '
            'only if the conversation was created before the retention cutoff. '
            'Kael keeps the chat history.'
        ),
    )

    ACCOUNT_CHANGE_SECRET_RECORD_KEEP_DAYS = serializers.IntegerField(
        min_value=MIN_VALUE, max_value=9999,
        label=_("Change secret and push record retention days"),
    )
    APPLICATION_RECORD_KEEP_DAYS = serializers.IntegerField(
        min_value=MIN_VALUE, max_value=9999,
        label=_("Application record retention days"),
        help_text=_(
            'Completed policy cycles are retained from their end time. Active cycles, cycles requiring '
            'attention, and their dependent audit and confirmation records are preserved.'
        ),
    )
    # Delivery records are operational history, not audit logs, so the
    # audit retention floor does not apply.
    WEBHOOK_DELIVERY_KEEP_DAYS = serializers.IntegerField(
        min_value=1, max_value=9999,
        label=_("Webhook delivery record retention days"),
        help_text=_('Pending deliveries are kept until they succeed or fail.'),
    )
    AUDIT_REPORT_SEND_RECORD_KEEP_DAYS = serializers.IntegerField(
        min_value=MIN_VALUE, max_value=9999,
        label=_("Audit report send record retention days"),
    )

    def get_fields(self) -> dict[str, serializers.Field]:
        fields = super().get_fields()
        if not webhooks.is_enabled():
            fields.pop('WEBHOOK_DELIVERY_KEEP_DAYS', None)
        return fields

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        field = 'WEBHOOK_DELIVERY_KEEP_DAYS'
        if isinstance(data, Mapping) and field in data and field not in self.fields:
            raise PermissionDenied()
        return super().to_internal_value(data)
