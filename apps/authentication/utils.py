# -*- coding: utf-8 -*-
#
import ipaddress
from datetime import timedelta
from typing import NotRequired, TypedDict
from urllib.parse import urljoin, urlparse

from django.conf import settings
from django.shortcuts import reverse
from django.urls import resolve, Resolver404
from django.templatetags.static import static
from django.utils import timezone
from django.utils.functional import Promise
from django.utils.translation import get_language, gettext_lazy as _
from rest_framework.exceptions import ValidationError

from audits.models import UserLoginLog
from assets.const import Protocol
from common.utils import get_ip_city, get_request_ip
from common.utils import get_logger, get_object_or_none
from common.utils import static_or_direct
from common.utils.http import is_true
from common.utils.phone import normalize_phone_number
from jumpserver.conf import Config
from notifications.webhooks import triggers
from users.models import User
from .const import LoginRedirectBackend
from .notifications import DifferentCityLoginMessage

logger = get_logger(__file__)


def is_logout_request(request):
    if not request.path_info.endswith('/logout/'):
        return False
    try:
        match = request.resolver_match or resolve(request.path_info, urlconf=getattr(request, 'urlconf', None))
    except Resolver404:
        return False
    return match.view_name in {
        'authentication:logout', 'authentication:openid:logout',
        'authentication:cas:cas-logout', 'authentication:saml2:saml2-logout',
        'authentication:oauth2:logout',
    }


def should_use_oracle_sysdba(connect_options, protocol, asset=None):
    if protocol != Protocol.oracle:
        return False
    if is_true((connect_options or {}).get('use_sysdba', False)):
        return True
    if asset is None:
        return False
    # A default false submitted by a client must not disable the platform role.
    oracle = asset.platform.protocols.filter(name=Protocol.oracle).first()
    return oracle is not None and is_true((oracle.setting or {}).get('sysdba', False))


def get_effective_connect_options(connect_options, protocol, asset=None):
    options = dict(connect_options or {})
    if protocol != Protocol.rdp:
        options.pop('rdp_security', None)
    elif 'rdp_security' in options and options['rdp_security'] not in (
        'default', 'any', 'rdp', 'tls', 'nla',
    ):
        raise ValidationError({
            'connect_options': {'rdp_security': _('Invalid RDP security layer.')},
        })
    if protocol != Protocol.oracle:
        options.pop('use_sysdba', None)
        return options
    options['use_sysdba'] = should_use_oracle_sysdba(options, protocol, asset)
    return options


def check_different_city_login_if_need(user, request):
    if not settings.SECURITY_CHECK_DIFFERENT_CITY_LOGIN:
        return

    ip = get_request_ip(request) or '0.0.0.0'
    city_white = [_('LAN'), 'LAN']
    is_private = ipaddress.ip_address(ip).is_private
    if is_private:
        return
    usernames = [user.username, f"{user.name}({user.username})"]
    login_logs = UserLoginLog.objects.filter(
        username__in=usernames, status=True,
    ).exclude(city__in=city_white)
    last_login = login_logs.only('city').first()
    if last_login is None:
        return

    city = get_ip_city(ip)
    if city == last_login.city:
        return
    if login_logs.filter(
        datetime__gte=timezone.now() - timedelta(days=7),
        city=city,
    ).exists():
        return

    DifferentCityLoginMessage(user, ip, city).publish_async()
    triggers.login_from_different_city(user, ip, city, last_login.city)


def build_absolute_uri(request, path=None):
    """ Build absolute redirect """
    if path is None:
        path = '/'
    site_url = urlparse(settings.SITE_URL)
    scheme = site_url.scheme or request.scheme
    host = request.get_host()
    url = f'{scheme}://{host}'
    redirect_uri = urljoin(url, path)
    return redirect_uri


def build_absolute_uri_for_oidc(request, path=None):
    """ Build absolute redirect uri for OIDC """
    if path is None:
        path = '/'
    if settings.BASE_SITE_URL:
        # OIDC 专用配置项
        redirect_uri = urljoin(settings.BASE_SITE_URL, path)
        return redirect_uri
    return build_absolute_uri(request, path=path)


def check_user_property_is_correct(username, **properties):
    user = get_object_or_none(User, username=username)
    for attr, value in properties.items():
        stored_value = getattr(user, attr, None)
        if attr == 'phone':
            stored_value = normalize_phone_number(stored_value)
            value = normalize_phone_number(value)
        if stored_value != value:
            user = None
            break
    return user


class AuthMethod(TypedDict):
    name: str | Promise
    enabled: bool
    url: str
    logo: str
    redirect_backend: NotRequired[LoginRedirectBackend]


def get_auth_methods() -> list[AuthMethod]:
    is_chinese = (get_language() or '').startswith('zh')
    oauth2_logo = settings.AUTH_OAUTH2_LOGO_PATH
    legacy_logo = 'img/login_oauth2_logo.png'
    if not oauth2_logo or oauth2_logo in (legacy_logo, f'{settings.STATIC_URL}{legacy_logo}'):
        oauth2_logo = Config.defaults['AUTH_OAUTH2_LOGO_PATH']

    return [
        {
            'name': 'OpenID',
            'enabled': settings.AUTH_OPENID,
            'url': reverse('authentication:openid:login'),
            'logo': static('img/auth/oidc_logo.svg'),
            'redirect_backend': LoginRedirectBackend.OPENID
        },
        {
            'name': 'CAS',
            'enabled': settings.AUTH_CAS,
            'url': reverse('authentication:cas:cas-login'),
            'logo': static('img/auth/cas_logo.svg'),
            'redirect_backend': LoginRedirectBackend.CAS
        },
        {
            'name': 'SAML2',
            'enabled': settings.AUTH_SAML2,
            'url': reverse('authentication:saml2:saml2-login'),
            'logo': static('img/auth/saml2_logo.svg'),
            'redirect_backend': LoginRedirectBackend.SAML2
        },
        {
            'name': settings.AUTH_OAUTH2_PROVIDER,
            'enabled': settings.AUTH_OAUTH2,
            'url': reverse('authentication:oauth2:login'),
            'logo': static_or_direct(oauth2_logo),
            'redirect_backend': LoginRedirectBackend.OAUTH2
        },
        {
            'name': _('WeCom') if is_chinese else 'WeChat',
            'enabled': settings.AUTH_WECOM,
            'url': reverse('authentication:wecom-qr-login'),
            'logo': static('img/auth/wecom_logo.svg'),
        },
        {
            'name': _('DingTalk'),
            'enabled': settings.AUTH_DINGTALK,
            'url': reverse('authentication:dingtalk-qr-login'),
            'logo': static('img/auth/dingtalk_logo.svg')
        },
        {
            'name': _('FeiShu'),
            'enabled': settings.AUTH_FEISHU,
            'url': reverse('authentication:feishu-qr-login'),
            'logo': static('img/auth/feishu_logo.svg')
        },
        {
            'name': 'Lark',
            'enabled': settings.AUTH_LARK,
            'url': reverse('authentication:lark-qr-login'),
            'logo': static('img/auth/lark_logo.svg')
        },
        {
            'name': _('Slack'),
            'enabled': settings.AUTH_SLACK,
            'url': reverse('authentication:slack-qr-login'),
            'logo': static('img/auth/slack_logo.svg')
        },
        {
            'name': _('Passkey') if is_chinese else 'Passkey',
            'enabled': settings.AUTH_PASSKEY,
            'url': reverse('api-auth:passkey-login'),
            'logo': static('img/auth/passkey_logo.svg')
        },
        {
            'name': _('UKey'),
            'enabled': settings.AUTH_UKEY,
            'url': reverse('authentication:ukey:ukey-login'),
            'logo': static('img/auth/ukey_logo.svg')
        }
    ]
