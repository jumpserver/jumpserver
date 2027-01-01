# -*- coding: utf-8 -*-
#
import os
from typing import Any

from django.conf import settings
from django.http import HttpRequest
from django.templatetags.static import static
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

default_interface = dict((
    ('logo_logout', static('img/logo.png')),
    ('logo_index', static('img/logo_text_white.svg')),
    ('login_image', static('img/login_image.png')),
    ('logo_white', static('img/logo_white.png')),
    ('logo_text_white', static('img/logo_text_white.svg')),
    ('favicon', static('img/facio.ico')),
    ('login_title', _('JumpServer - An open-source PAM')),
    ('theme', 'classic_green'),
    ('theme_info', {}),
    ('footer_content', ''),
    ('copyright', ''),
    ('version', os.environ.get("CURRENT_VERSION", ""))
))

default_context = {
    'DEFAULT_PK': '00000000-0000-0000-0000-000000000000',
    'LOGIN_CAS_logo_logout': static('img/auth/cas_logo.svg'),
    'LOGIN_WECOM_logo_logout': static('img/auth/wecom_logo.png'),
    'LOGIN_DINGTALK_logo_logout': static('img/auth/dingtalk_logo.svg'),
    'LOGIN_FEISHU_logo_logout': static('img/auth/feishu_logo.svg'),
    'INTERFACE': default_interface,
}


def get_copyright() -> str:
    current_year = timezone.localdate().year
    return f'© 2014-{current_year} FIT2CLOUD 飞致云'


def get_default_interface() -> dict[str, Any]:
    return {
        **default_interface,
        'copyright': '' if settings.XPACK_ENABLED else get_copyright(),
    }


def jumpserver_processor(request: HttpRequest) -> dict[str, Any]:
    interface = get_default_interface()
    # Setting default pk
    context = {**default_context}
    context.update({
        'COPYRIGHT': interface['copyright'],
        'INTERFACE': interface,
        'VERSION': settings.VERSION,
        'SECURITY_COMMAND_EXECUTION': settings.SECURITY_COMMAND_EXECUTION,
        'SECURITY_MFA_VERIFY_TTL': settings.SECURITY_MFA_VERIFY_TTL,
        'FORCE_SCRIPT_NAME': settings.FORCE_SCRIPT_NAME,
        'SECURITY_VIEW_AUTH_NEED_MFA': settings.SECURITY_VIEW_AUTH_NEED_MFA,
    })
    return context
