import re
from datetime import date, timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.db.models import Q, QuerySet
from django.utils import timezone
from django.utils.html import format_html
from django.utils.translation import gettext as _
from rest_framework.exceptions import ValidationError

from common.tasks import get_email_connection
from common.utils import format_email_subject
from users.models import User


def previous_month(day: date) -> tuple[date, date]:
    end = day.replace(day=1) - timedelta(days=1)
    return end.replace(day=1), end


def recipient_users(owner: User) -> QuerySet[User]:
    users = User.get_org_users().filter(is_active=True).filter(
        Q(date_expired__isnull=True) | Q(date_expired__gt=timezone.now())
    ).exclude(email_lookup__isnull=True).exclude(email_lookup='')
    if not owner.has_perm('users.view_user'):
        users = users.filter(pk=owner.pk)
    return users


def resolve_recipients(owner: User, ids: list[str]) -> list[str]:
    emails = list(recipient_users(owner).filter(pk__in=ids).values_list('email', flat=True))
    if not emails or len(emails) != len(set(ids)):
        raise ValidationError(_('Select active users with email addresses in this organization.'))
    for address in emails:
        validate_email(address)
    return list(dict.fromkeys(emails))


def deliver_report(addresses: list[str], subject: str, message: str, pdf: bytes | None = None,
                   filename: str = '', *, link: str = '') -> None:
    html = ''
    if link:
        html = format_html('<div style="white-space:pre-wrap">{}</div><p><a href="{}">{}</a></p>',
                           message, link, subject)
        message = f'{message}\n\n{link}'.lstrip()
    elif not pdf:
        raise ValueError('Missing report attachment')
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', filename.removesuffix('.pdf')).strip(' .')
    filename = f"{stem[:128] or 'audit-report'}.pdf"
    with get_email_connection() as connection:
        for address in addresses:
            email = EmailMultiAlternatives(
                subject=format_email_subject(subject), body=message, to=[address],
                from_email=settings.EMAIL_FROM or settings.EMAIL_HOST_USER, connection=connection,
            )
            if html:
                email.attach_alternative(html, 'text/html')
            elif pdf:
                email.attach(filename, pdf, 'application/pdf')
            if not email.send():
                raise RuntimeError('Report email was rejected')
