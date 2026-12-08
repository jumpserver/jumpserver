from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.utils import timezone

from ops.celery.utils import delete_celery_periodic_task
from orgs.models import Organization
from orgs.utils import tmp_to_org, tmp_to_root_org
from reports.audit_contract import can_view_theme
from reports.models import ReportSubscription
from reports.services.delivery import deliver_report, previous_month, resolve_recipients
from users.models import User


def delivery_org(org_id: str) -> Organization:
    if org_id == Organization.ROOT_ID:
        return Organization.root()
    return Organization.objects.get(pk=org_id)


def check_access(owner: User, theme: str) -> None:
    if not (settings.XPACK_LICENSE_IS_VALID and owner.is_valid and
            owner.has_perm('rbac.view_audit') and can_view_theme(owner, theme)):
        raise PermissionDenied


@shared_task
def send_report(key: str) -> None:
    if not cache.add(f'{key}:claimed', True, 3600):
        return
    payload = cache.get(key)
    if not payload:
        raise RuntimeError('Report attachment expired')
    try:
        with tmp_to_org(delivery_org(payload['org'])):
            owner = User.objects.get(pk=payload['owner'])
            check_access(owner, payload['theme'])
            addresses = resolve_recipients(owner, payload['recipients'])
            deliver_report(addresses, payload['subject'], payload['message'], payload['pdf'], payload['filename'])
    finally:
        cache.delete(key)


@shared_task
def send_subscription(pk: str) -> None:
    with tmp_to_root_org():
        now = timezone.now()
        query = ReportSubscription.objects.filter(pk=pk)
        sub = query.select_related('owner').first()
        if sub is None:
            # Cascading owner deletion bypasses PeriodTaskModelMixin.delete().
            delete_celery_periodic_task(ReportSubscription.schedule_name(pk))
            return
        due = sub.next_run
        if due is None or due > now:
            return
        # Claim this occurrence only if neither the schedule nor the last run changed.
        if not query.filter(
            is_periodic=True, start_time=sub.start_time, date_last_run=sub.date_last_run,
        ).update(date_last_run=now, last_status='running'):
            return
        status = 'failed'
        try:
            zone = ZoneInfo(sub.timezone)
            with tmp_to_org(delivery_org(sub.org_id)), timezone.override(zone):
                theme = sub.config['theme']
                check_access(sub.owner, theme)
                addresses = resolve_recipients(sub.owner, sub.recipients)
                start, end = previous_month(due.astimezone(zone).date())
                query_string = urlencode({
                    'oid': sub.org_id, 'theme': theme, 'subscription': sub.pk, 'start': start, 'end': end,
                })
                link = f"{settings.SITE_URL.rstrip('/')}/ui/#/audit/reports/editor?{query_string}"
                deliver_report(addresses, f'{sub.name} ({start} — {end})', sub.message, link=link)
                status = 'success'
        finally:
            ReportSubscription.objects.filter(pk=pk, date_last_run=now).update(last_status=status)
