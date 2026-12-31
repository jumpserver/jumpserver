import os
from contextlib import closing, nullcontext
from smtplib import SMTPServerDisconnected
from typing import TYPE_CHECKING, Any

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.core.mail import send_mail, EmailMultiAlternatives, get_connection
from django.core.mail.backends.base import BaseEmailBackend
from django.utils.translation import gettext_lazy as _

from common.storage import jms_storage
from common.utils import text_hmac_sha256
from users.models import User
from .utils import get_logger, format_email_subject

if TYPE_CHECKING:
    from terminal.models import ReplayStorage

logger = get_logger(__file__)


def get_email_connection(protocol=None, **kwargs):
    email_backend_map = {
        'smtp': 'jumpserver.rewriting.smtp.EmailBackend',
        'exchange': 'jumpserver.rewriting.exchange.EmailBackend'
    }
    return get_connection(
        backend=email_backend_map.get(settings.EMAIL_PROTOCOL if protocol is None else protocol),
        **kwargs
    )


def task_activity_callback(self, subject, message, recipient_list, *args, **kwargs):
    from users.models import User
    email_list = recipient_list
    email_lookup_list = [text_hmac_sha256(email) for email in email_list]
    resource_ids = list(User.objects.filter(email_lookup__in=email_lookup_list).values_list('id', flat=True))
    return resource_ids,


def deliver_mail(
    *mail_args: Any, safe_errors: bool = False, connection: BaseEmailBackend | None = None,
    raise_on_failure: bool = False, **kwargs: Any,
) -> int:
    from users.utils import activate_user_language

    args = list(mail_args)
    if len(args) == 3:
        args[0] = format_email_subject(args[0])
        from_email = settings.EMAIL_FROM or settings.EMAIL_HOST_USER
        args.insert(2, from_email)

    subject = args[0] if len(args) > 0 else kwargs.get('subject')
    recipient_list = args[3] if len(args) > 3 else kwargs['recipient_list']
    recipient_list = list(dict.fromkeys(recipient_list))
    logger.info(
        _(
            "Sending email: subject=%(subject)r, "
            "recipients=%(recipients)r"
        ),
        {
            'subject': subject,
            'recipients': recipient_list,
        },
    )

    email_lookup_list = [text_hmac_sha256(email) for email in recipient_list]
    users = User.objects.filter(email_lookup__in=email_lookup_list).all()
    users_by_email = {}
    for user in users:
        # shortcut: shared mailboxes use username order; pass user identity if account-specific language is required.
        users_by_email.setdefault(user.email_lookup, user)

    sent = 0
    failed = 0
    for recipient, email_lookup in zip(recipient_list, email_lookup_list):
        if len(args) > 3:
            args[3] = [recipient]
        else:
            kwargs['recipient_list'] = [recipient]
        user = users_by_email.get(email_lookup)
        try:
            with activate_user_language(user) if user else nullcontext():
                if connection is None:
                    delivered = send_mail(connection=get_email_connection(), *args, **kwargs)
                else:
                    # 显式打开后，Django 会保留连接供同一批次的下一位收件人使用。
                    delivered = 0
                    for attempt in range(2):
                        try:
                            connection.open()
                            delivered = send_mail(connection=connection, *args, **kwargs)
                            break
                        except (SMTPServerDisconnected, ConnectionError):
                            connection.close()
                            if attempt:
                                raise
                if not delivered:
                    raise RuntimeError('Mail backend reported no delivery')
                sent += delivered
        except SoftTimeLimitExceeded:
            raise
        except Exception as exc:
            failed += 1
            if safe_errors:
                # SMTP 异常可能回显正文，必须在此处打印日志前去敏；
                # 仅在外层验证码任务捕获异常，无法阻止这里的日志泄露。
                raise RuntimeError('Verification email delivery failed') from None
            logger.error('Email delivery failed: %s', type(exc).__name__)
    if failed and raise_on_failure:
        raise RuntimeError(f'Email delivery failed, recipients affected: {failed}')
    return sent


@shared_task(
    verbose_name=_("Send email"),
    activity_callback=task_activity_callback,
    description=_(
        "This task will be executed when sending email notifications"
    )
)
def send_mail_async(*args: Any, **kwargs: Any) -> None:
    """ Using celery to send email async

    You can use it as django send_mail function

    Example:
    send_mail_sync.delay(subject, message, from_mail, recipient_list, fail_silently=False, html_message=None)

    Also, you can ignore the from_mail, unlike django send_mail, from_email is not a required args:

    Example:
    send_mail_sync.delay(subject, message, recipient_list, fail_silently=False, html_message=None)
    """
    deliver_mail(*args, raise_on_failure=not send_mail_async.request.called_directly, **kwargs)


@shared_task(
    verbose_name=_("Send email attachment"),
    activity_callback=task_activity_callback,
    description=_(
        """When an account password is changed or an account backup generates attachments, 
        this task needs to be executed for sending emails and handling attachments"""
    )
)
def send_mail_attachment_async(
    subject: str, message: str, recipient_list: list[str],
    attachment_list: list[str | os.PathLike[str]] | None = None,
) -> int:
    if attachment_list is None:
        attachment_list = []
    from_email = settings.EMAIL_FROM or settings.EMAIL_HOST_USER
    subject = format_email_subject(subject)
    email = EmailMultiAlternatives(
        subject=subject,
        body=message,
        from_email=from_email,
        to=recipient_list,
        connection=get_email_connection(),
    )
    for attachment in attachment_list:
        email.attach_file(os.fspath(attachment))
    sent = email.send()
    if not sent:
        raise RuntimeError('Attachment email delivery failed')
    for attachment in attachment_list:
        os.remove(attachment)
    return sent


@shared_task(
    verbose_name=_('Upload account backup to external storage'),
    description=_(
        "When performing an account backup, this task needs to be executed to external storage (SFTP)"
    )
)
def upload_backup_to_obj_storage(recipient: 'ReplayStorage', upload_file: str) -> None:
    logger.info(f'Start upload file : {upload_file}')
    remote_path = os.path.join('account_backup', os.path.basename(upload_file))
    storage = jms_storage.get_object_storage(recipient.config)
    with closing(storage) if hasattr(storage, 'close') else nullcontext():
        ok, err = storage.upload(src=upload_file, target=remote_path)
        if not ok:
            if isinstance(err, Exception):
                raise err
            raise RuntimeError(err or _('Unknown error'))
