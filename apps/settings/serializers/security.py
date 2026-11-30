import sqlite3

from django.db import IntegrityError, transaction
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.validators import UniqueValidator

from acls.serializers.rules import ip_group_help_text, ip_group_child_validator
from authentication.const import MFAType
from common.serializers.fields import ListMultipleChoiceField

__all__ = [
    'SecurityPasswordRuleSerializer', 'SecuritySessionSerializer',
    'SecurityAuthSerializer', 'SecuritySettingSerializer',
    'SecurityLoginLimitSerializer', 'SecurityBasicSerializer',
    'SecurityBlockIPSerializer', 'SecurityUnlockIPSerializer',
    'SecurityUnlockIPResultSerializer', 'LeakPasswordPSerializer'
]

from settings.models import LeakPasswords


class SecurityPasswordRuleSerializer(serializers.Serializer):
    SECURITY_PASSWORD_EXPIRATION_TIME_ADMIN = serializers.IntegerField(
        min_value=1, max_value=99999, required=True,
        label=_('Admin password expiration (day)'),
        help_text=_(
            'If the admin does not update the password during the time, '
            'the admin password will expire failure;The password expiration reminder mail will be '
            'automatic sent to the admin by system within 5 days (daily) before the password expires'
        )
    )
    SECURITY_PASSWORD_EXPIRATION_TIME = serializers.IntegerField(
        min_value=1, max_value=99999, required=True,
        label=_('User password expiration (day)'),
        help_text=_(
            'If the user does not update the password during the time, '
            'the user password will expire failure;The password expiration reminder mail will be '
            'automatic sent to the user by system within 5 days (daily) before the password expires'
        )
    )
    SECURITY_EXPIRED_TOKEN_RECORD_KEEP_DAYS = serializers.IntegerField(
        min_value=1, max_value=99999, required=True,
        label=_('User expired tokens record keep days'),
        help_text=_("Retention period (in days) for expired user tokens before automatic cleanup.")
    )
    OLD_PASSWORD_HISTORY_LIMIT_COUNT = serializers.IntegerField(
        min_value=0, max_value=99999, required=True,
        label=_('Recent password count'),
        help_text=_(
            'Tip: When the user resets the password, it cannot be '
            'the previous n historical passwords of the user'
        )
    )
    SECURITY_PASSWORD_MIN_LENGTH = serializers.IntegerField(
        min_value=6, max_value=30, required=True,
        label=_("Minimum length (User)")
    )
    SECURITY_ADMIN_USER_PASSWORD_MIN_LENGTH = serializers.IntegerField(
        min_value=6, max_value=30, required=True,
        label=_('Minimum length (Admin)')
    )
    SECURITY_PASSWORD_UPPER_CASE = serializers.BooleanField(
        required=False, label=_('Uppercase')
    )
    SECURITY_PASSWORD_LOWER_CASE = serializers.BooleanField(
        required=False, label=_('Lowercase')
    )
    SECURITY_PASSWORD_NUMBER = serializers.BooleanField(
        required=False, label=_('Digits')
    )
    SECURITY_PASSWORD_SPECIAL_CHAR = serializers.BooleanField(
        required=False, label=_('Special characters')
    )


login_ip_limit_time_help_text = _(
    'If the user has failed to log in for a limited number of times, '
    'no login is allowed during this time interval.'
)


class SecurityLoginLimitSerializer(serializers.Serializer):
    SECURITY_LOGIN_LIMIT_COUNT = serializers.IntegerField(
        min_value=3, max_value=99999,
        label=_('Login failures count')
    )
    SECURITY_LOGIN_LIMIT_TIME = serializers.IntegerField(
        min_value=5, max_value=99999, required=True,
        label=_('Login lockout duration'),
        help_text=login_ip_limit_time_help_text
    )

    SECURITY_LOGIN_IP_LIMIT_COUNT = serializers.IntegerField(
        min_value=3, max_value=99999,
        label=_('Login failures count')
    )
    SECURITY_LOGIN_IP_LIMIT_TIME = serializers.IntegerField(
        min_value=5, max_value=99999, required=True,
        label=_('Login lockout duration'),
        help_text=login_ip_limit_time_help_text
    )
    SECURITY_LOGIN_IP_WHITE_LIST = serializers.ListField(
        default=[], label=_('Login IP whitelist'), allow_empty=True,
        child=serializers.CharField(max_length=1024, validators=[ip_group_child_validator]),
        help_text=ip_group_help_text
    )
    SECURITY_LOGIN_IP_BLACK_LIST = serializers.ListField(
        default=[], label=_('Login IP blacklist'), allow_empty=True,
        child=serializers.CharField(max_length=1024, validators=[ip_group_child_validator]),
        help_text=ip_group_help_text
    )
    USER_LOGIN_SINGLE_MACHINE_ENABLED = serializers.BooleanField(
        required=False, default=False, label=_("Only single device login"),
        help_text=_("After the user logs in on the new device, other logged-in devices will automatically log out")
    )
    ONLY_ALLOW_EXIST_USER_AUTH = serializers.BooleanField(
        required=False, default=False, label=_("Only exist user login"),
        help_text=_(
            "If enabled, non-existent users will not be allowed to log in; if disabled, "
            "users of other authentication methods except local authentication methods are allowed "
            "to log in and automatically create users (if the user does not exist)"
        )
    )
    ONLY_ALLOW_AUTH_FROM_SOURCE = serializers.BooleanField(
        required=False, default=False, label=_("Only from source login"),
        help_text=_(
            "If it is enabled, the user will only authenticate to the source when logging in; "
            "if it is disabled, the user will authenticate all the enabled authentication methods "
            "in a certain order when logging in, and as long as one of the authentication methods is successful, "
            "they can log in directly"
        )
    )


class SecurityAuthSerializer(serializers.Serializer):
    SECURITY_MFA_AUTH = serializers.ChoiceField(
        choices=(
            [0, _('Not enabled')],
            [1, _('All users')],
            [2, _('Only admin users')],
        ),
        required=False, label=_("Global MFA")
    )
    SECURITY_MFA_METHODS = ListMultipleChoiceField(
        choices=MFAType.choices, required=False,
        label=_("Allowed MFA methods"),
        help_text=_("Select one or more MFA methods that users can bind and use")
    )
    SECURITY_MFA_AUTH_ENABLED_FOR_THIRD_PARTY = serializers.BooleanField(
        required=False, default=True,
        label=_('Third-party login MFA'),
    )
    SECURITY_MFA_BY_EMAIL = serializers.BooleanField(
        required=False, default=False,
        label=_('MFA via Email'),
        help_text=_('Email as a method for multi-factor authentication')
    )
    OTP_ISSUER_NAME = serializers.CharField(
        required=False, max_length=16, label=_('OTP issuer name'),
    )
    OTP_VALID_WINDOW = serializers.IntegerField(
        min_value=0, max_value=10,
        label=_("OTP valid window"),
        help_text=_(
            "Allows clock differences between the authenticator and the server. Each time step is 30 seconds. "
            "A value of 2 accepts codes from the current step and the 2 steps before and after it "
            "(5 steps in total); 0 accepts only the current step."
        )
    )
    SECURITY_MFA_VERIFY_TTL = serializers.IntegerField(
        min_value=5, max_value=60 * 60 * 10,
        label=_("MFA verify TTL"),
        help_text=_(
            "Applies to MFA confirmation for sensitive operations, such as viewing asset account passwords "
            "and resetting user MFA. After successful verification, the same user in the same session "
            "can perform these operations without repeating MFA until the validity period expires. "
            "The period starts at verification and is not extended by subsequent operations."
        )
    )
    SECURITY_MFA_IN_LOGIN_PAGE = serializers.BooleanField(
        required=False, default=False,
        label=_("MFA in login page"),
        help_text=_("Eu security regulations(GDPR) require MFA to be on the login page")
    )
    VERIFY_CODE_TTL = serializers.IntegerField(
        min_value=5, max_value=60 * 60 * 10,
        label=_("Verify code TTL (second)"),
        help_text=_("Reset password and send SMS code expiration time")
    )
    SECURITY_LOGIN_CHALLENGE_ENABLED = serializers.BooleanField(
        required=False, default=False,
        label=_("Login dynamic code"),
        help_text=_("The password and additional code are sent to a third party "
                    "authentication system for verification")
    )
    SECURITY_LOGIN_CAPTCHA_ENABLED = serializers.BooleanField(
        required=False, default=False, label=_("Login CAPTCHA"),
        help_text=_("Enable CAPTCHA to prevent robot authentication")
    )
    SECURITY_CHECK_DIFFERENT_CITY_LOGIN = serializers.BooleanField(
        required=False, label=_('Suspicious Login Verification'),
        help_text=_(
            'The system determines whether the login IP address belongs to a common login city. '
            'If the account is logged in from a common login city, the system sends a remote login reminder'
        )
    )
    SECURITY_UNCOMMON_USERS_TTL = serializers.IntegerField(
        min_value=30, max_value=99999, required=False,
        label=_('Automatically disable inactive users'),
        help_text=_(
            "Checked daily. Users who have neither logged in nor used an API key for the configured number "
            "of days are automatically disabled, except for the built-in admin user. "
            "A value of 999 days or more disables automatic deactivation."
        )
    )

    def validate(self, attrs):
        mfa_auth = attrs.get('SECURITY_MFA_AUTH')
        if self.partial and mfa_auth is None:
            mfa_auth = (self.instance or {}).get('SECURITY_MFA_AUTH')
        if mfa_auth != 1:
            attrs['SECURITY_MFA_IN_LOGIN_PAGE'] = False
        methods = attrs.get('SECURITY_MFA_METHODS')
        if methods is not None and len(methods) == 0:
            raise serializers.ValidationError({
                'SECURITY_MFA_METHODS': _('Select at least one MFA method')
            })
        return attrs

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if data['SECURITY_LOGIN_CHALLENGE_ENABLED']:
            data['SECURITY_MFA_IN_LOGIN_PAGE'] = False
            data['SECURITY_LOGIN_CAPTCHA_ENABLED'] = False
        elif data['SECURITY_MFA_IN_LOGIN_PAGE']:
            data['SECURITY_LOGIN_CAPTCHA_ENABLED'] = False
        return data


class SecuritySessionSerializer(serializers.Serializer):
    SESSION_COOKIE_AGE = serializers.IntegerField(
        min_value=300, max_value=31536000, required=False, label=_('Web session lifetime (second)'),
        help_text=_(
            'When renewal is disabled, the login expires after this duration, even if the session is saved or identity is verified again. '
            'When renewal is enabled, each renewal grants this duration again. '
            'Changes apply to new logins without restarting Core.'
        ),
    )
    SESSION_RENEW_ON_REQUEST = serializers.BooleanField(
        required=False, label=_('Renew session on request'),
        help_text=_(
            'Requests can extend the session at most once per minute. Background business requests also count; '
            'profile, online-status and lock-status polling do not. '
            'Disabled: the expiry time stays fixed. Changes apply to new logins without restarting Core.'
        ),
    )
    SECURITY_CLIENT_REAUTH_ON_EXIT = serializers.BooleanField(
        required=False, label=_('Log in again after exiting the client'),
        help_text=_(
            'Require a new login after exiting and restarting. Minimizing or hiding the client does not count '
            'as exiting.'
        ),
    )
    SECURITY_CLIENT_MAX_SESSION_TIME = serializers.IntegerField(
        min_value=0, max_value=99999, required=False,
        label=_('Maximum client login lifetime (minute)'),
        help_text=_(
            '0 means unlimited. Counted from login. Sign in again when it expires; activity does not extend '
            'it. A login already overdue after a change gets up to 10 more minutes.'
        ),
    )
    SECURITY_CLIENT_IDLE_LOCK_TIME = serializers.IntegerField(
        min_value=0, max_value=99999, required=False,
        label=_('Client idle screen lock (minute)'),
        help_text=_(
            '0 disables automatic locking. Locks after the idle timeout. Switching accounts does not reset '
            'the previous account’s idle time. Enter the lock password to unlock. '
            'External application windows are not protected.'
        ),
    )
    SECURITY_WEB_IDLE_LOCK_TIME = serializers.IntegerField(
        min_value=0, max_value=99999, required=False,
        label=_('Web idle screen lock (minute)'),
        help_text=_(
            '0 disables idle locking. Locks the console and Web terminal after the specified idle time. '
            'Enter the lock password to unlock. With idle locking enabled, closing all pages also locks this login '
            'after 10 seconds. Close-page sign-out takes priority. Refreshing or reopening within 10 seconds cancels this. '
            'Administrator settings are defaults and limits. Users may choose stricter settings; otherwise they follow '
            'the administrator.'
        ),
    )
    SECURITY_WATERMARK_ENABLED = serializers.BooleanField(
        required=True, label=_('Watermark'),
    )
    SECURITY_WATERMARK_SESSION_CONTENT = serializers.CharField(
        required=False, label=_('Session content'),
    )
    SECURITY_WATERMARK_CONSOLE_CONTENT = serializers.CharField(
        required=False, label=_("Console content")
    )
    SECURITY_WATERMARK_COLOR = serializers.CharField(
        max_length=32, default="", label=_("Font color")
    )
    SECURITY_WATERMARK_FONT_SIZE = serializers.IntegerField(
        required=False, label=_('Font size'), min_value=1, max_value=100,
    )
    SECURITY_WATERMARK_HEIGHT = serializers.IntegerField(
        required=False, label=_('Height'), default=200
    )
    SECURITY_WATERMARK_WIDTH = serializers.IntegerField(
        required=False, label=_('Width'), default=200
    )
    SECURITY_WATERMARK_ROTATE = serializers.IntegerField(
        required=False, label=_('Rotate'), default=45
    )
    SECURITY_MAX_IDLE_TIME = serializers.IntegerField(
        min_value=1, max_value=99999, required=False,
        label=_('Max idle time (minute)'),
        help_text=_('If idle time more than it, disconnect connection.')
    )
    SESSION_EXPIRE_AT_BROWSER_CLOSE = serializers.BooleanField(
        required=False, default=False, label=_('Log in again when the browser closes'),
        help_text=_(
            'End this login 10 seconds after all console and Web terminal pages for it close. '
            'Refreshing or reopening a page within 10 seconds cancels sign-out. '
            'A browser crash may prevent the close report; use Sign out to reliably end the login. '
            'Changes apply to new logins.'
        )
    )
    VIEW_ASSET_ONLINE_SESSION_INFO = serializers.BooleanField(
        required=False,
        default=True,
        label=_('Allow users to view asset session information'),
        help_text=_(
            'When a user connects to an asset, the account selection popup displays the number of active sessions for '
            'the current asset (RDP protocol only).'
        )
    )
    SECURITY_MAX_SESSION_TIME = serializers.IntegerField(
        min_value=1, max_value=99999, required=False,
        label=_('Max online time (hour)'),
        help_text=_('If session connection time more than it, disconnect connection.')
    )
    SECURITY_LUNA_REMEMBER_AUTH = serializers.BooleanField(
        label=_("Remember manual auth")
    )
    SECURITY_SESSION_SHARE = serializers.BooleanField(
        required=True, label=_('Session share'),
        help_text=_("Enabled, Allows user active session to be shared with other users")
    )


class SecurityBasicSerializer(serializers.Serializer):
    SECURITY_INSECURE_COMMAND = serializers.BooleanField(
        required=False, label=_('Insecure command alert')
    )
    SECURITY_ACCOUNT_USERNAME_FORBIDDEN_CHARS = serializers.CharField(
        required=False, allow_blank=True, label=_('Account username forbidden characters'),
        max_length=128
    )
    SECURITY_INSECURE_COMMAND_EMAIL_RECEIVER = serializers.CharField(
        max_length=8192, required=False, allow_blank=True, label=_('Email recipient'),
        help_text=_('Multiple user using , split')
    )


class SecuritySettingSerializer(
    SecurityPasswordRuleSerializer, SecurityAuthSerializer,
    SecuritySessionSerializer, SecurityBasicSerializer,
    SecurityLoginLimitSerializer,
):
    PREFIX_TITLE = _('Security')


class SecurityBlockIPSerializer(serializers.Serializer):
    id = serializers.UUIDField(required=False)
    ip = serializers.CharField(max_length=1024, required=False, allow_blank=True)


class LoginIPAddressField(serializers.IPAddressField):
    """Validate IPs without changing the spelling used by login cache keys."""

    def to_internal_value(self, data):
        super().to_internal_value(data)
        return data.strip()


class SecurityUnlockIPSerializer(serializers.Serializer):
    ip = LoginIPAddressField(
        required=False, help_text=_('Provide either ip or a non-empty ips list.'),
    )
    ips = serializers.ListField(
        child=LoginIPAddressField(), required=False, allow_empty=False,
        help_text=_('Provide either ip or a non-empty ips list.'),
    )

    def validate(self, attrs):
        if 'ip' not in attrs and 'ips' not in attrs:
            raise serializers.ValidationError({
                'ip': [_('Provide either ip or a non-empty ips list.')],
            })
        if 'ip' in attrs and 'ips' in attrs:
            raise serializers.ValidationError(_('Provide only one of ip or ips.'))
        return attrs


class SecurityUnlockIPResultSerializer(serializers.Serializer):
    ips = serializers.ListField(child=serializers.IPAddressField())


class LeakPasswordListSerializer(serializers.ListSerializer):
    batch_size = 500

    def _existing_password_ids(self, passwords):
        passwords = list(dict.fromkeys(passwords))
        existing = {}
        queryset = LeakPasswords.objects.using('sqlite')
        # Stay below SQLite's parameter limit even for direct large API batches.
        for offset in range(0, len(passwords), self.batch_size):
            existing.update(queryset.filter(
                password__in=passwords[offset:offset + self.batch_size]
            ).values_list('password', 'pk'))
        return existing

    def to_internal_value(self, data):
        # Keep all field normalization and validation, but check database
        # uniqueness once per chunk instead of making one query for every row.
        password_field = self.child.fields['password']
        validators = password_field.validators
        password_field.validators = [
            validator for validator in validators
            if not isinstance(validator, UniqueValidator)
        ]
        try:
            attrs = super().to_internal_value(data)
        finally:
            password_field.validators = validators

        existing = self._existing_password_ids(item['password'] for item in attrs)
        seen = set()
        errors = []
        for item in attrs:
            password = item['password']
            if password in existing or password in seen:
                errors.append({'password': [UniqueValidator.message]})
            else:
                errors.append({})
            seen.add(password)
        if any(errors):
            raise serializers.ValidationError(errors, code='unique')
        return attrs

    def create(self, validated_data):
        instances = [LeakPasswords(**item) for item in validated_data]
        try:
            # Roll back the complete request if any database batch conflicts.
            with transaction.atomic(using='sqlite'):
                instances = LeakPasswords.objects.using('sqlite').bulk_create(
                    instances, batch_size=self.batch_size
                )
                # Older SQLite versions do not return IDs from bulk inserts.
                if any(instance.pk is None for instance in instances):
                    ids = self._existing_password_ids(item.password for item in instances)
                    for instance in instances:
                        instance.pk = ids[instance.password]
                        instance._state.adding = False
                        instance._state.db = 'sqlite'
        except IntegrityError as error:
            if getattr(error.__cause__, 'sqlite_errorcode', None) != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise
            existing = self._existing_password_ids(item['password'] for item in validated_data)
            errors = [
                {'password': [UniqueValidator.message]} if item['password'] in existing else {}
                for item in validated_data
            ]
            if any(errors):
                # Match validation's per-row errors so clients can retry the
                # remaining rows, none of which were saved by this request.
                raise serializers.ValidationError(errors, code='unique') from error
            raise
        return instances


class LeakPasswordPSerializer(serializers.ModelSerializer):
    def _save_instance(self, instance):
        try:
            with transaction.atomic(using='sqlite'):
                instance.save(using='sqlite')
        except IntegrityError:
            # Validation can race with another writer. The unique SQLite index
            # is authoritative; translate only a confirmed password conflict.
            conflicts = LeakPasswords.objects.using('sqlite').filter(password=instance.password)
            if instance.pk is not None:
                conflicts = conflicts.exclude(pk=instance.pk)
            if conflicts.exists():
                raise serializers.ValidationError(
                    {'password': [UniqueValidator.message]}, code='unique'
                )
            raise
        return instance

    def create(self, validated_data):
        return self._save_instance(LeakPasswords(**validated_data))

    def update(self, instance, validated_data):
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        return self._save_instance(instance)

    class Meta:
        read_only_fields = ['id']
        fields = read_only_fields + ['password']
        model = LeakPasswords
        list_serializer_class = LeakPasswordListSerializer
        extra_kwargs = {
            'password': {
                'validators': [UniqueValidator(queryset=LeakPasswords.objects.using('sqlite').all())],
            },
        }
