# coding: utf-8
#
from ipaddress import ip_address
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.db import models
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers.fields import EncryptedField
from settings.certificates import certificate_summary

__all__ = [
    'MailTestSerializer', 'EmailSettingSerializer',
    'EmailContentSettingSerializer', 'SMSBackendSerializer', 'EmailCertificatePreviewSerializer',
]


class EmailCertificatePreviewSerializer(serializers.Serializer):
    content = EncryptedField(max_length=1024 * 1024, write_only=True)
    filename = serializers.CharField(max_length=255, required=False, allow_blank=True)

    def validate_filename(self, value):
        return value.replace('\\', '/').rsplit('/', 1)[-1]

    def validate(self, attrs):
        try:
            self.summary = certificate_summary(attrs['content'], attrs.get('filename', ''))
        except serializers.ValidationError as exc:
            raise serializers.ValidationError({'content': exc.detail})
        return attrs


class EmailSettingSerializer(serializers.Serializer):
    PREFIX_TITLE = _('Email')

    # The same legacy setting is available on the server page as an independent
    # auto-saved field. Spaces are intentional separators in mail subjects.
    EMAIL_SUBJECT_PREFIX = serializers.CharField(
        max_length=1024, required=False, allow_blank=True, trim_whitespace=False,
        label=_('Subject prefix')
    )

    class EmailProtocol(models.TextChoices):
        smtp = 'smtp', _('SMTP')
        exchange = 'exchange', _('Microsoft Exchange Server')

    class CertificateVerifyMode(models.TextChoices):
        system = 'system', _('Use system trust store')
        custom_ca = 'custom_ca', _('Use custom CA certificate')
        none = 'none', _('Ignore certificate verification (insecure)')

    EMAIL_PROTOCOL = serializers.ChoiceField(
        choices=EmailProtocol.choices, label=_("Service"), default=EmailProtocol.smtp
    )
    EMAIL_HOST = serializers.CharField(max_length=1024, required=True, label=_("Host"))
    EMAIL_PORT = serializers.CharField(max_length=5, required=True, label=_("Port"))
    EMAIL_HOST_USER = serializers.CharField(
        max_length=128, required=False, allow_blank=True, label=_("Account"),
        help_text=_("The user to be used for email server authentication")
    )
    EMAIL_HOST_PASSWORD = EncryptedField(
        max_length=1024, required=False, allow_blank=True, label=_("Password"),
        help_text=_(
            "Password to use for the email server. It is used in conjunction with `Account` when authenticating to the email server")
    )
    EMAIL_HOST_PASSWORD_CONFIGURED = serializers.SerializerMethodField()
    EMAIL_FROM = serializers.CharField(
        max_length=128, allow_blank=True, required=False, label=_('Sender'),
        help_text=_('Sender email address (default to using the `Account`)')
    )
    EMAIL_RECIPIENT = serializers.CharField(
        max_length=128, allow_blank=True, required=False, label=_('Recipient'),
        help_text=_("The recipient is used for testing the email server's connectivity")
    )
    EMAIL_USE_SSL = serializers.BooleanField(
        required=False, label=_('Use SSL'),
        help_text=_(
            'Whether to use an implicit TLS (secure) connection when talking to the SMTP server. In most email documentation this type of TLS connection is referred to as SSL. It is generally used on port 465')
    )
    EMAIL_USE_TLS = serializers.BooleanField(
        required=False, label=_("Use TLS"),
        help_text=_(
            'Whether to use a TLS (secure) connection when talking to the SMTP server. This is used for explicit TLS connections, generally on port 587')
    )
    EMAIL_CERT_VERIFY_MODE = serializers.ChoiceField(
        choices=CertificateVerifyMode.choices,
        default=CertificateVerifyMode.system,
        label=_('Certificate verification'),
        help_text=_('Controls verification of the SMTP TLS certificate')
    )
    EMAIL_CACERT_CONTENT = EncryptedField(
        allow_blank=True, required=False, write_only=True,
        max_length=1024 * 1024,
        label=_('CA certificate'),
        help_text=_('PEM certificate used in addition to the system trust store')
    )
    EMAIL_CACERT_FILENAME = serializers.CharField(
        max_length=255, allow_blank=True, required=False, label=_('Filename')
    )
    EMAIL_CACERT_SUMMARY = serializers.SerializerMethodField()

    def get_EMAIL_HOST_PASSWORD_CONFIGURED(self, obj) -> bool:
        updated = getattr(self, '_validated_data', {})
        if updated.get('EMAIL_HOST_PASSWORD'):
            return True
        # Empty editor values retain the existing secret. The API supplies the
        # committed status separately so a delayed settings cache cannot lie.
        return bool(obj.get('EMAIL_HOST_PASSWORD_CONFIGURED', obj.get('EMAIL_HOST_PASSWORD')))

    def get_EMAIL_CACERT_SUMMARY(self, obj):
        updated = getattr(self, '_validated_data', {})
        content = updated.get('EMAIL_CACERT_CONTENT') or obj.get('EMAIL_CACERT_CONTENT', '')
        if not content:
            return None
        filename = updated.get('EMAIL_CACERT_FILENAME', obj.get('EMAIL_CACERT_FILENAME', ''))
        try:
            return certificate_summary(content, filename)
        except serializers.ValidationError:
            # A legacy invalid certificate must not prevent settings from opening.
            return {'filename': filename, 'certificates': [], 'invalid': True}

    def validate(self, attrs):
        current = self.context.get('email_settings', {})

        def existing(name):
            return current.get(name, getattr(settings, name))

        ca_cert = attrs.get('EMAIL_CACERT_CONTENT')
        verify_mode = attrs.get(
            'EMAIL_CERT_VERIFY_MODE', existing('EMAIL_CERT_VERIFY_MODE')
        )
        email_protocol = attrs.get('EMAIL_PROTOCOL', existing('EMAIL_PROTOCOL'))
        use_ssl = attrs.get('EMAIL_USE_SSL', existing('EMAIL_USE_SSL'))
        use_tls = attrs.get('EMAIL_USE_TLS', existing('EMAIL_USE_TLS'))

        if ca_cert:
            try:
                certificate_summary(ca_cert)
            except serializers.ValidationError as exc:
                raise serializers.ValidationError({'EMAIL_CACERT_CONTENT': exc.detail})
            # Replacing a file with pasted text (or a legacy API client) clears
            # the old filename, in the same transaction as the certificate.
            attrs['EMAIL_CACERT_FILENAME'] = attrs.get('EMAIL_CACERT_FILENAME', '').replace(
                '\\', '/'
            ).rsplit('/', 1)[-1]
        else:
            attrs.pop('EMAIL_CACERT_FILENAME', None)

        connection_fields = {
            'EMAIL_PROTOCOL', 'EMAIL_USE_SSL', 'EMAIL_USE_TLS',
            'EMAIL_CERT_VERIFY_MODE', 'EMAIL_CACERT_CONTENT',
        }
        # Independent server/password edits must remain saveable after an
        # explicit CA clear; connection changes still require a complete policy.
        validate_connection = not self.partial or bool(connection_fields.intersection(attrs))
        if (
            validate_connection
            and email_protocol == self.EmailProtocol.smtp
            and (use_ssl or use_tls)
            and verify_mode == self.CertificateVerifyMode.custom_ca
            and not (ca_cert or existing('EMAIL_CACERT_CONTENT'))
        ):
            raise serializers.ValidationError({
                'EMAIL_CACERT_CONTENT': _('A CA certificate is required')
            })

        return attrs


class MailTestPortField(serializers.IntegerField):
    def to_internal_value(self, value):
        if isinstance(value, bool) or not (
            isinstance(value, int)
            or isinstance(value, str) and value.strip().isascii() and value.strip().isdecimal()
        ):
            self.fail('invalid')
        return super().to_internal_value(value)


class MailTestAddressField(serializers.EmailField):
    def to_internal_value(self, value):
        if isinstance(value, str) and any(character in value for character in '\r\n'):
            self.fail('invalid')
        return super().to_internal_value(value)


class MailTestSerializer(serializers.Serializer):
    # Fields omitted by older clients use one committed settings snapshot.
    EMAIL_PROTOCOL = serializers.ChoiceField(
        choices=EmailSettingSerializer.EmailProtocol.choices, required=False
    )
    EMAIL_HOST = serializers.CharField(max_length=1024, required=False)
    EMAIL_PORT = MailTestPortField(min_value=1, max_value=65535, required=False)
    EMAIL_HOST_USER = serializers.CharField(max_length=128, required=False, allow_blank=True)
    EMAIL_HOST_PASSWORD = EncryptedField(max_length=1024, required=False, allow_blank=True)
    EMAIL_FROM = MailTestAddressField(max_length=128, required=False, allow_null=True, allow_blank=True)
    EMAIL_RECIPIENT = MailTestAddressField(max_length=128, required=False, allow_null=True, allow_blank=True)
    EMAIL_USE_SSL = serializers.BooleanField(required=False)
    EMAIL_USE_TLS = serializers.BooleanField(required=False)
    EMAIL_CERT_VERIFY_MODE = serializers.ChoiceField(
        choices=EmailSettingSerializer.CertificateVerifyMode.choices, required=False
    )
    EMAIL_CACERT_CONTENT = EncryptedField(max_length=1024 * 1024, required=False, allow_blank=True)
    EMAIL_CACERT_FILENAME = serializers.CharField(max_length=255, required=False, allow_blank=True)

    @staticmethod
    def validate_hostname(host):
        if not isinstance(host, str) or not host:
            raise ValueError('Invalid host')
        try:
            ip_address(host)
            return
        except ValueError:
            pass
        # Internal single-label DNS names are valid mail server addresses too.
        hostname = host.removesuffix('.').encode('idna').decode('ascii')
        labels = hostname.split('.')
        if len(hostname) > 253 or any(
            not label or len(label) > 63 or not label[0].isalnum() or not label[-1].isalnum()
            or any(not character.isalnum() and character != '-' for character in label)
            for label in labels
        ):
            raise ValueError('Invalid host')
        if all(label.isdecimal() for label in labels) and len(labels) > 1:
            raise ValueError('Invalid IP address')

    def validate(self, attrs):
        values = dict(self.context['email_settings'])
        # An empty password editor retains the saved secret, including an
        # explicit empty DB override written by the clear-password command.
        if not attrs.get('EMAIL_HOST_PASSWORD'):
            attrs.pop('EMAIL_HOST_PASSWORD', None)
        values.update(attrs)
        protocol = values['EMAIL_PROTOCOL']
        if protocol not in EmailSettingSerializer.EmailProtocol.values:
            raise serializers.ValidationError({'EMAIL_PROTOCOL': _('Invalid choice')})

        host = values['EMAIL_HOST']
        try:
            if not isinstance(host, str) or any(character.isspace() for character in host):
                raise ValueError('Invalid host')
            if protocol == 'exchange':
                address = urlsplit(host)
                if (
                    address.scheme not in ('http', 'https') or address.username is not None
                    or address.password is not None or address.fragment or address.port == 0
                ):
                    raise ValueError('Invalid endpoint')
                self.validate_hostname(address.hostname)
            else:
                self.validate_hostname(host)
        except (ValueError, TypeError, UnicodeError):
            raise serializers.ValidationError({'EMAIL_HOST': _('Enter a valid server address')})

        values['EMAIL_FROM'] = values.get('EMAIL_FROM') or values['EMAIL_HOST_USER']
        values['EMAIL_RECIPIENT'] = values.get('EMAIL_RECIPIENT') or values['EMAIL_FROM']
        for field in ('EMAIL_FROM', 'EMAIL_RECIPIENT'):
            try:
                validate_email(values[field])
            except (DjangoValidationError, TypeError):
                raise serializers.ValidationError({field: _('Enter a valid email address.')})

        if protocol == 'smtp':
            try:
                values['EMAIL_PORT'] = self.fields['EMAIL_PORT'].run_validation(values['EMAIL_PORT'])
            except serializers.ValidationError as exc:
                raise serializers.ValidationError({'EMAIL_PORT': exc.detail})
            if values['EMAIL_USE_SSL'] and values['EMAIL_USE_TLS']:
                raise serializers.ValidationError({
                    'EMAIL_USE_TLS': _('Implicit TLS and STARTTLS cannot be enabled together')
                })
            mode = values['EMAIL_CERT_VERIFY_MODE']
            if mode not in EmailSettingSerializer.CertificateVerifyMode.values:
                raise serializers.ValidationError({'EMAIL_CERT_VERIFY_MODE': _('Invalid choice')})
            if (values['EMAIL_USE_SSL'] or values['EMAIL_USE_TLS']) and mode == 'custom_ca':
                certificate = values['EMAIL_CACERT_CONTENT']
                if not certificate:
                    raise serializers.ValidationError({'EMAIL_CACERT_CONTENT': _('A CA certificate is required')})
                try:
                    certificate_summary(certificate)
                except serializers.ValidationError as exc:
                    raise serializers.ValidationError({'EMAIL_CACERT_CONTENT': exc.detail})
        return values


class EmailContentSettingSerializer(serializers.Serializer):
    PREFIX_TITLE = _('Email')

    EMAIL_SUBJECT_PREFIX = serializers.CharField(
        max_length=1024, required=True, allow_blank=True, trim_whitespace=False,
        label=_('Subject prefix')
    )
    EMAIL_CUSTOM_USER_CREATED_SUBJECT = serializers.CharField(
        read_only=True,
        label=_('Subject'),
        help_text=_('Tips: When creating a user, send the subject of the email (eg:Create account successfully)')
    )
    EMAIL_CUSTOM_USER_CREATED_HONORIFIC = serializers.CharField(
        read_only=True,
        label=_('Honorific'),
        help_text=_('Tips: When creating a user, send the honorific of the email (eg:Hello)')
    )
    EMAIL_CUSTOM_USER_CREATED_BODY = serializers.CharField(
        read_only=True,
        label=_('Content'),
        help_text=_(
            'Tips: When creating a user, send the content of the email, support {username} {name} {email} label')
    )
    EMAIL_CUSTOM_USER_CREATED_SIGNATURE = serializers.CharField(
        max_length=512, allow_blank=True, required=False, label=_('Signature'),
        help_text=_('Tips: Email signature (eg:jumpserver)')
    )

    def to_internal_value(self, data):
        from notifications.user_created_template import USER_CREATED_FIELDS
        errors = {name: _('Read only') for name in USER_CREATED_FIELDS if name in data}
        if errors:
            raise serializers.ValidationError(errors)
        return super().to_internal_value(data)


class SMSBackendSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=256, required=True, label=_('Name'))
    label = serializers.CharField(max_length=256, required=True, label=_('Label'))
