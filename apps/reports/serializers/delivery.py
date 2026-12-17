from functools import cached_property
from uuid import UUID
from zoneinfo import ZoneInfo

from celery.schedules import ParseException, crontab_parser
from django.core.files.uploadedfile import UploadedFile
from django.utils import timezone
from django.utils.translation import gettext as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from common.serializers.fields import LabeledChoiceField
from reports.audit_contract import THEMES
from reports.models import ReportSubscription
from reports.services.delivery import previous_month, recipient_users, resolve_recipients
from users.models import User
from .audit import ReportTemplateSerializer

__all__ = [
    'MailSerializer', 'SendSerializer', 'RecipientSerializer', 'ReportScheduleSerializer',
    'SchedulePreviewSerializer', 'SubscribeSerializer', 'SubscriptionSerializer', 'SubscriptionUpdateSerializer',
]


class MailSerializer(serializers.Serializer):
    recipients = serializers.ListField(child=serializers.UUIDField(), allow_empty=False, max_length=50)
    subject = serializers.RegexField(r'^[^\r\n]+\Z', max_length=160)
    message = serializers.CharField(allow_blank=True, max_length=4000)

    def validate_recipients(self, value: list[UUID]) -> list[str]:
        ids = list(dict.fromkeys(map(str, value)))
        resolve_recipients(self.context['request'].user, ids)
        return ids


@extend_schema_field({'type': 'string', 'format': 'binary'})
class ReportPDFField(serializers.FileField):
    """Binary PDF attachment for the multipart report endpoint."""


class SendSerializer(MailSerializer):
    theme = serializers.ChoiceField(choices=tuple(THEMES))
    pdf = ReportPDFField(write_only=True)

    def validate_pdf(self, file: UploadedFile) -> UploadedFile:
        if not file.size or file.size > 10 * 1024 * 1024 or file.content_type != 'application/pdf':
            raise serializers.ValidationError(_('Select a PDF file up to 10 MB.'))
        return file


class RecipientSerializer(serializers.ModelSerializer):
    serializer_choice_field = LabeledChoiceField

    class Meta:
        model = User
        fields = ('id', 'name', 'username', 'email', 'source', 'is_active')
        read_only_fields = fields


class ReportScheduleSerializer(serializers.Serializer):
    interval = serializers.IntegerField(min_value=1, max_value=65535, default=None, allow_null=True)
    crontab = serializers.CharField(max_length=128, allow_blank=True, default='')

    def validate(self, attrs: dict) -> dict:
        if attrs['crontab']:
            attrs['interval'] = None
        elif not attrs['interval']:
            raise serializers.ValidationError({'interval': _('Require interval or crontab setting')})
        subscription = self.instance
        if subscription and (attrs['interval'], attrs['crontab']) == (subscription.interval, subscription.crontab):
            return attrs
        zone = subscription.timezone if subscription else timezone.get_current_timezone_name()
        try:
            if attrs['crontab'] and len(crontab_parser(60).parse(attrs['crontab'].split()[0])) != 1:
                raise ValueError
            schedule = ReportSubscription(
                is_periodic=True, interval=attrs['interval'], crontab=attrs['crontab'], config={'timezone': zone},
            )
            attrs['start_time'] = schedule.next_run
        except (ParseException, ValueError, IndexError, RuntimeError, OverflowError) as exc:
            raise serializers.ValidationError({'crontab': _('* Please enter a valid crontab expression')}) from exc
        return attrs


class SchedulePreviewSerializer(serializers.Serializer):
    next_run = serializers.DateTimeField()
    start = serializers.DateField()
    end = serializers.DateField()
    timezone = serializers.CharField()


class SubscriptionUpdateSerializer(MailSerializer, ReportScheduleSerializer):
    pass


class SubscribeSerializer(SubscriptionUpdateSerializer):
    config = ReportTemplateSerializer()


class SubscriptionSerializer(serializers.ModelSerializer):
    subject = serializers.CharField(source='name', max_length=160)
    timezone = serializers.CharField(read_only=True)
    next_run = serializers.DateTimeField(read_only=True, allow_null=True)
    recipient_names = serializers.SerializerMethodField()
    report_type = serializers.SerializerMethodField()
    preview = serializers.SerializerMethodField()
    interval = serializers.IntegerField(min_value=1, max_value=65535, required=False, allow_null=True)
    last_run = serializers.DateTimeField(source='date_last_run', required=False, allow_null=True)

    class Meta:
        model = ReportSubscription
        fields = (
            'id', 'subject', 'report_type', 'message', 'recipients', 'recipient_names', 'interval', 'crontab',
            'timezone', 'next_run', 'last_run', 'last_status', 'preview'
        )

    def get_preview(self, obj: ReportSubscription) -> dict[str, str]:
        today = timezone.localdate()
        due = obj.next_run
        start, end = previous_month(timezone.localdate(due, ZoneInfo(obj.timezone)) if due else today)
        # A distant schedule may cover a month that hasn't started yet.
        if start > today:
            start = today.replace(day=1)
        return {'theme': obj.config['theme'], 'start': start.isoformat(), 'end': min(end, today).isoformat()}

    @cached_property
    def recipient_names_by_id(self) -> dict[str, str]:
        # Resolve the current page in one query, respecting the recipient picker's permissions.
        if isinstance(self.root, serializers.ListSerializer):
            ids = {uid for subscription in self.root.instance or [] for uid in subscription.recipients}
        elif self.instance is not None:
            ids = set(self.instance.recipients)
        else:
            return {}
        users = recipient_users(self.context['request'].user).filter(pk__in=ids)
        return {str(pk): name or username for pk, name, username in users.values_list('id', 'name', 'username')}

    def get_recipient_names(self, obj: ReportSubscription) -> list[str]:
        return [self.recipient_names_by_id.get(uid, '') for uid in obj.recipients]

    def get_report_type(self, obj: ReportSubscription) -> str:
        return str(THEMES[obj.config['theme']]['title'])
