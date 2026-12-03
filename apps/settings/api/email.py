# -*- coding: utf-8 -*-
#

import socket
import ssl
from smtplib import SMTPAuthenticationError, SMTPRecipientsRefused, SMTPSenderRefused

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from rest_framework.views import Response, APIView

from common.serializers import EmptySerializer
from common.tasks import get_email_connection as get_connection
from common.utils import get_logger, format_email_subject
from rbac.permissions import RBACPermission
from .. import serializers
from ..email_settings import (
    email_settings_lock, get_email_connection_settings, get_email_tls_settings,
)
from ..models import Setting

logger = get_logger(__file__)

__all__ = [
    'MailTestingAPI', 'MailCertificatePreviewAPI', 'MailCertificateClearAPI',
    'MailPasswordClearAPI',
]


class MailCertificatePreviewAPI(APIView):
    serializer_class = serializers.EmailCertificatePreviewSerializer
    rbac_perms = {'POST': 'settings.change_email'}

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(serializer.summary)


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class MailCertificateClearAPI(APIView):
    serializer_class = EmptySerializer
    permission_classes = (RBACPermission,)
    rbac_perms = {'POST': 'settings.change_email'}

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        with email_settings_lock(), transaction.atomic():
            current = get_email_tls_settings()
            verify_mode = current['EMAIL_CERT_VERIFY_MODE']
            # Clearing the stored material does not change verification policy.
            # Normal settings validation still requires a CA in custom_ca mode.
            # Keep explicit empty overrides: deleting rows could reactivate a
            # certificate supplied by config.yml or the environment on restart.
            Setting.update_or_create(
                name='EMAIL_CACERT_CONTENT', value='', encrypted=True, category='email'
            )
            Setting.update_or_create(
                name='EMAIL_CACERT_FILENAME', value='', category='email'
            )
        return Response({
            'EMAIL_CACERT_SUMMARY': None,
            'EMAIL_CACERT_FILENAME': '',
            'EMAIL_CERT_VERIFY_MODE': verify_mode,
        })


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class MailPasswordClearAPI(APIView):
    serializer_class = EmptySerializer
    permission_classes = (RBACPermission,)
    rbac_perms = {'POST': 'settings.change_email'}

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        with email_settings_lock(), transaction.atomic():
            # Empty ordinary PATCH values preserve existing credentials. This
            # explicit command stores an empty override so config/environment
            # credentials cannot reappear when settings are refreshed.
            Setting.update_or_create(
                name='EMAIL_HOST_PASSWORD', value='', encrypted=True, category='email'
            )
        return Response({'EMAIL_HOST_PASSWORD_CONFIGURED': False})


class MailTestingAPI(APIView):
    serializer_class = serializers.MailTestSerializer
    permission_classes = (RBACPermission,)
    success_message = _("Test mail sent to {}, please check")
    rbac_perms = {
        'POST': 'settings.change_email'
    }

    def post(self, request):
        serializer = self.serializer_class(
            data=request.data, context={'email_settings': get_email_connection_settings()}
        )
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        email_from = values['EMAIL_FROM']
        email_recipient = values['EMAIL_RECIPIENT']
        connection_options = {
            'protocol': values['EMAIL_PROTOCOL'],
            'host': values['EMAIL_HOST'],
            'username': values['EMAIL_HOST_USER'],
            'password': values['EMAIL_HOST_PASSWORD'],
        }
        if values['EMAIL_PROTOCOL'] == 'smtp':
            connection_options.update(
                port=values['EMAIL_PORT'], use_tls=values['EMAIL_USE_TLS'],
                use_ssl=values['EMAIL_USE_SSL'], verify_mode=values['EMAIL_CERT_VERIFY_MODE'],
                ca_content=values['EMAIL_CACERT_CONTENT'],
            )
        try:
            subject = format_email_subject('Test')
            message = _("Test smtp setting")
            connection = get_connection(**connection_options)
            sent = send_mail(
                subject, message, email_from, [email_recipient],
                connection=connection
            )
            if not sent:
                raise RuntimeError('No email was sent')
        except Exception as e:
            # Server replies may echo credentials or certificate material. Keep
            # diagnostics useful without reflecting remote exception contents.
            if isinstance(e, SMTPAuthenticationError):
                error = _('Email server authentication failed')
            elif isinstance(e, SMTPSenderRefused):
                error = _('The email server rejected the sender')
            elif isinstance(e, SMTPRecipientsRefused):
                error = _('The email server rejected the recipient')
            elif isinstance(e, ssl.SSLError):
                error = _('Unable to establish a secure connection to the email server')
            elif isinstance(e, socket.gaierror):
                error = _('Unable to resolve the email server address')
            elif isinstance(e, (ConnectionError, TimeoutError)):
                error = _('Unable to connect to the email server')
            else:
                error = _('Unable to send the test email. Check the email server settings')
            logger.warning('Test email failed (%s)', type(e).__name__)
            return Response({"error": error}, status=400)
        return Response({"msg": self.success_message.format(email_recipient)})
