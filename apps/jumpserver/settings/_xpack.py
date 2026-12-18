# -*- coding: utf-8 -*-
#

import datetime
from importlib.machinery import PathFinder
import os

from .base import CONFIG, INSTALLED_APPS, TEMPLATES
from .. import const

current_year = datetime.datetime.now().year
corporation = f'FIT2CLOUD 飞致云 © 2014-{current_year}'

XPACK_DIR = os.path.join(const.BASE_DIR, 'xpack')
XPACK_DISABLED = os.environ.get('XPACK_ENABLED') in ['0', 'false', 'False', 'no', 'No']
XPACK_ENABLED = False
if not XPACK_DISABLED:
    XPACK_ENABLED = os.path.isdir(XPACK_DIR)
# JDMC can only be disabled explicitly in development mode.
JDMC_ENABLED = XPACK_ENABLED and (CONFIG.JDMC_ENABLED or not CONFIG.DEBUG_DEV)
# Only the enterprise gateway overlay provides a ticket socket to Core.
# Mixed-version upgrades must still boot when the older xpack lacks the issuer.
JUMPGATE_SSO_ORIGIN = os.environ.get('JMS_JUMPGATE_SSO_ORIGIN', os.environ.get('JMS_JUMPWAF_SSO_ORIGIN', ''))
JUMPGATE_SSO_ISSUER = ''
if XPACK_ENABLED and JUMPGATE_SSO_ORIGIN.startswith('https://'):
    # Inspect modules without importing Django views during settings initialization.
    for _plugin, _issuer in (('jumpgate', 'JumpGateConsoleSSO'), ('jumpwaf', 'JumpWAFConsoleSSO')):
        if PathFinder.find_spec('api', [os.path.join(XPACK_DIR, 'plugins', _plugin)]):
            JUMPGATE_SSO_ISSUER = f'xpack.plugins.{_plugin}.api.{_issuer}'
            break
JUMPGATE_SSO_ENABLED = bool(JUMPGATE_SSO_ISSUER)
# Previous enterprise plugins read these during a rolling upgrade.
JUMPWAF_SSO_ENABLED = JUMPGATE_SSO_ENABLED
JUMPWAF_SSO_ORIGIN = JUMPGATE_SSO_ORIGIN
XPACK_TEMPLATES_DIR = []
XPACK_CONTEXT_PROCESSOR = []
XPACK_LICENSE_IS_VALID = False
XPACK_LICENSE_EDITION = ""
XPACK_LICENSE_EDITION_ULTIMATE = False
XPACK_LICENSE_INFO = {
    'corporation': corporation,
}

XPACK_LICENSE_CONTENT = 'community'

if XPACK_ENABLED:
    from xpack.utils import get_xpack_templates_dir, get_xpack_context_processor

    INSTALLED_APPS.insert(0, 'xpack.apps.XpackConfig')
    XPACK_TEMPLATES_DIR = get_xpack_templates_dir(const.BASE_DIR)
    XPACK_CONTEXT_PROCESSOR = get_xpack_context_processor()
    TEMPLATES[0]['DIRS'].extend(XPACK_TEMPLATES_DIR)
    TEMPLATES[0]['OPTIONS']['context_processors'].extend(XPACK_CONTEXT_PROCESSOR)
