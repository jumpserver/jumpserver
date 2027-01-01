# -*- coding: utf-8 -*-
#
from django.dispatch import receiver
from django.db import transaction
from django.db.models.signals import post_save

from audits.models import (
    PasswordChangeLog, UserLoginLog, FTPLog, OperateLog
)
from common.utils import get_request_ip, get_syslogger
from common.utils.encode import data_to_json
from jumpserver.utils import current_request
from users.models import User
from users.signals import post_user_change_password
from terminal.models import Session, Command


sys_logger = get_syslogger(__name__)


@receiver(post_user_change_password, sender=User)
def on_user_change_password(sender, user=None, **kwargs):
    if not current_request:
        remote_addr = '127.0.0.1'
        change_by = 'System'
    else:
        remote_addr = get_request_ip(current_request)
        if not current_request.user.is_authenticated:
            change_by = str(user)
        else:
            change_by = str(current_request.user)
    with transaction.atomic():
        PasswordChangeLog.objects.create(
            user=str(user), change_by=change_by,
            remote_addr=remote_addr,
        )


@receiver(post_save, sender=FTPLog)
def on_ftp_log_failed(sender, instance=None, **kwargs):
    # Components may record a transfer first and mark it failed later.
    if instance is not None and not instance.is_success:
        from notifications.webhooks import triggers
        triggers.file_transfer_failed(instance)


def on_audits_log_create(sender: type, instance: object | None = None, **kwargs: object) -> None:
    if sender == UserLoginLog:
        category = "login_log"
        from audits.serializers import UserLoginLogSerializer as serializer_cls
    elif sender == FTPLog:
        category = "ftp_log"
        from audits.serializers import FTPLogSerializer as serializer_cls
    elif sender == OperateLog:
        category = "operation_log"
        from audits.serializers import OperateLogSyslogSerializer as serializer_cls
    elif sender == PasswordChangeLog:
        category = "password_change_log"
        from audits.serializers import PasswordChangeLogSerializer as serializer_cls
    elif sender == Session:
        category = "host_session_log"
        from terminal.serializers import SessionSerializer as serializer_cls
    elif sender == Command:
        category = "session_command_log"
        from terminal.serializers import SessionCommandSerializer as serializer_cls
    else:
        return

    serializer = serializer_cls(instance)
    data = data_to_json(serializer.data, indent=None)
    msg = "{} - {}".format(category, data)
    sys_logger.info(msg)
