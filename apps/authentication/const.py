from django.conf import settings
from django.db.models import TextChoices
from django.utils.translation import gettext_lazy as _


USER_LOGIN_GUARD_VIEW_REDIRECT_FIELD = 'next'
AUTH_SESSION_NEXT_URL_KEY = 'auth_next_url'

RSA_PRIVATE_KEY = 'rsa_private_key'
RSA_PUBLIC_KEY = 'rsa_public_key'
OTP_BIND_AFTER_MFA_SESSION_KEY = 'auth_bind_otp_after_mfa'
FORGOT_PASSWORD_ERROR_SESSION_KEY = 'auth_forgot_password_error'

# The settings API and ID token verifier must agree on the allowed algorithms.
OIDC_SIGNING_ALGORITHMS = (
    'HS256', 'HS384', 'HS512',
    'RS256', 'RS384', 'RS512',
    'PS256', 'PS384', 'PS512',
    'ES256', 'ES384', 'ES512',
)


class LoginRedirectBackend(TextChoices):
    AUTO = '', _('Auto')
    DIRECT = 'DIRECT', _('JumpServer login page')
    OPENID = 'OPENID', 'OIDC'
    CAS = 'CAS', 'CAS'
    SAML2 = 'SAML2', 'SAML 2.0'
    OAUTH2 = 'OAUTH2', 'OAuth2'

    @classmethod
    def from_setting(cls, value: str) -> str:
        backend = value.strip().upper()
        if backend in cls.values:
            return backend
        # Older deployments could specify the OAuth2 provider's display name.
        if backend == settings.AUTH_OAUTH2_PROVIDER.upper():
            return cls.OAUTH2
        return cls.AUTO


class ConfirmType(TextChoices):
    RELOGIN = 'relogin', 'Re-Login'
    PASSWORD = 'password', _('Password')
    MFA = 'mfa', 'MFA'

    @classmethod
    def get_can_confirm_types(cls, confirm_type):
        start = cls.values.index(confirm_type)
        types = cls.values[start:]
        types.reverse()
        return types

    @classmethod
    def get_prop_backends(cls, confirm_type):
        from authentication.confirm import CONFIRM_BACKEND_MAP
        types = cls.get_can_confirm_types(confirm_type)
        backend_classes = [
            CONFIRM_BACKEND_MAP[tp]
            for tp in types if tp in CONFIRM_BACKEND_MAP
        ]
        return backend_classes


class MFAType(TextChoices):
    OTP = 'otp', _('OTP')
    SMS = 'sms', _('SMS')
    Email = 'email', _('Email')
    Face = 'face', _('Face recognition')
    Radius = 'otp_radius', _('Radius')
    RadiusPush = 'radius_push', _('RADIUS Push')
    Passkey = 'passkey', _('Passkey')
    Custom = 'mfa_custom', _('Custom')


FACE_CONTEXT_CACHE_KEY_PREFIX = "FACE_CONTEXT"
FACE_CONTEXT_CACHE_TTL = 180
FACE_MONITOR_CONTEXT_CACHE_TTL = 10 * 60
FACE_SESSION_KEY = "face_token"


class FaceMonitorActionChoices(TextChoices):
    Verify = 'verify', 'verify'
    Pause = 'pause', 'pause'
    Resume = 'resume', 'resume'


class ConnectionTokenType(TextChoices):
    ADMIN = 'admin', 'Admin'  # 管理员 Token, 可以访问所有资源
    SUPER = 'super', 'Super'  # 超级 Token, 可以为不同用户生成的 Token, 遵守用户 Token 的限制
    USER = 'user', 'User'  # 用户 Token, 只能访问指定资源
