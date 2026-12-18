# -*- coding: utf-8 -*-
#

from django.urls import path
from django.conf import settings
from django.utils.module_loading import import_string

from .. import api

app_name = 'common'

urlpatterns = [
    path('resources/cache/', api.ResourcesIDCacheApi.as_view(), name='resources-cache'),
    path('countries/', api.CountryListApi.as_view(), name='resources-cache'),
]

if settings.XPACK_ENABLED and settings.JUMPGATE_SSO_ENABLED:
    gateway_sso = import_string(settings.JUMPGATE_SSO_ISSUER)
    urlpatterns.append(path('jumpgate/sso/', gateway_sso.as_view(), name='jumpgate-sso'))
    urlpatterns.append(path('jumpwaf/sso/', gateway_sso.as_view(), name='jumpwaf-sso'))

if settings.XPACK_ENABLED and settings.JDMC_ENABLED:
    from xpack.plugins.jdmc.api import JdmcSSOTokenAPI

    urlpatterns.append(
        path('jdmc/sso-token/', JdmcSSOTokenAPI.as_view(), name='jdmc-sso-token')
    )
