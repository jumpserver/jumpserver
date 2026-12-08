from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import models
from django.utils import timezone as django_timezone
from django.utils.translation import gettext_lazy as _

from ops.mixin import PeriodTaskModelMixin
from orgs.mixins.models import JMSOrgBaseModel

from .const import CREATABLE_REPORT_TYPES

REPORT_VISIBILITY_FILTER_FIELDS = {
    'visible_charts',
    'visible_tables',
}


class Report(JMSOrgBaseModel):
    name = models.CharField(max_length=128, verbose_name=_('Name'))
    tp = models.CharField(max_length=64, verbose_name=_('Type'))
    is_builtin = models.BooleanField(default=False, verbose_name=_('Is builtin'))
    is_active = models.BooleanField(default=True, verbose_name=_('Is active'))
    days = models.PositiveIntegerField(default=7, verbose_name=_('Range days'))
    filters = models.JSONField(default=dict, verbose_name=_('Filters'))

    class Meta:
        unique_together = [('org_id', 'name')]
        verbose_name = _('Report')
        ordering = ['-date_created']


def validate_report_payload(tp, filters):
    if tp not in CREATABLE_REPORT_TYPES:
        raise ValueError(f'Unsupported report type: {tp}')
    allowed_keys = REPORT_VISIBILITY_FILTER_FIELDS
    invalid_keys = set((filters or {}).keys()) - allowed_keys
    if invalid_keys:
        raise ValueError(f'Invalid filters: {", ".join(sorted(invalid_keys))}')


class ReportSubscription(JMSOrgBaseModel, PeriodTaskModelMixin):
    name = models.CharField(max_length=160, verbose_name=_('Name'))
    owner = models.ForeignKey('users.User', on_delete=models.CASCADE)
    config = models.JSONField()
    recipients = models.JSONField()
    message = models.TextField(blank=True)
    last_status = models.CharField(max_length=12, blank=True)

    class Meta:
        verbose_name = _('Report subscription')

    @property
    def timezone(self) -> str:
        return self.config.get('timezone', settings.TIME_ZONE)

    @property
    def next_run(self) -> datetime | None:
        if not self.is_periodic:
            return None
        last = self.date_last_run
        if self.start_time:
            if not last or last < self.start_time:
                return self.start_time
            if self.interval and not self.crontab:
                # Keep intervals aligned to the first scheduled run despite worker delays.
                step = timedelta(hours=self.interval)
                last = self.start_time + (last - self.start_time) // step * step
        after = last or self.date_created or django_timezone.now()
        return self.get_next_run_time(after=after.astimezone(ZoneInfo(self.timezone)))

    @staticmethod
    def schedule_name(pk: str) -> str:
        return f'report_subscription_{pk}'

    def get_register_task(self) -> tuple[str, str, tuple[str], dict[str, object]]:
        from reports.tasks import send_subscription

        return self.schedule_name(str(self.pk)), send_subscription.name, (str(self.pk),), {}

    def set_period_schedule(self) -> None:
        # The shared scheduler registers Cron in the active Django time zone.
        with django_timezone.override(self.timezone):
            super().set_period_schedule()
