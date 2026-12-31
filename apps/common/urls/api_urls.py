# -*- coding: utf-8 -*-
#

from django.urls import path
from django.conf import settings
from django.utils.module_loading import import_string

from .. import api
from ..gateway import require_gateway_issuer

app_name = 'common'

urlpatterns = [
    path('resources/cache/', api.ResourcesIDCacheApi.as_view(), name='resources-cache'),
    path('countries/', api.CountryListApi.as_view(), name='resources-cache'),
]

if settings.XPACK_ENABLED and settings.JUMPGATE_SSO_ENABLED:
    gateway_sso = require_gateway_issuer(import_string(settings.JUMPGATE_SSO_ISSUER).as_view())
    urlpatterns.append(path('jumpgate/sso/', gateway_sso, name='jumpgate-sso'))
    urlpatterns.append(path('jumpwaf/sso/', gateway_sso, name='jumpwaf-sso'))

if settings.XPACK_ENABLED and settings.JDMC_ENABLED:
    from xpack.plugins.jdmc.api import JdmcSSOTokenAPI

    urlpatterns.append(
        path('jdmc/sso-token/', JdmcSSOTokenAPI.as_view(), name='jdmc-sso-token')
    )
