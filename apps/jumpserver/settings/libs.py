# -*- coding: utf-8 -*-
#
import os
import time

from .base import (
    REDIS_SSL_CA, REDIS_SSL_CERT, REDIS_SSL_KEY, REDIS_SSL_REQUIRED, REDIS_USE_SSL,
    REDIS_PROTOCOL, REDIS_SENTINEL_SERVICE_NAME, REDIS_SENTINELS, REDIS_SENTINEL_PASSWORD,
    REDIS_SENTINEL_SOCKET_TIMEOUT
)
from ..const import CONFIG, PROJECT_DIR

REST_FRAMEWORK = {
    # Use Django's standard `django.contrib.auth` permissions,
    # or allow read-only access for unauthenticated users.
    'DEFAULT_PERMISSION_CLASSES': (
        'rbac.permissions.RBACPermission',
    ),
    'DEFAULT_RENDERER_CLASSES': (
        'rest_framework.renderers.JSONRenderer',
        'common.drf.renders.CSVFileRenderer',
        'common.drf.renders.ExcelFileRenderer',
    ),
    'DEFAULT_PARSER_CLASSES': (
        'rest_framework.parsers.JSONParser',
        'rest_framework.parsers.FormParser',
        'rest_framework.parsers.MultiPartParser',
        'common.drf.parsers.CSVFileParser',
        'common.drf.parsers.ExcelFileParser',
        'rest_framework.parsers.FileUploadParser',
    ),
    'DEFAULT_AUTHENTICATION_CLASSES': (
        # 'rest_framework.authentication.BasicAuthentication',
        'chat_ai.authentication.ChatAIDelegationAuthentication',
        'authentication.backends.drf.ServiceAuthentication',
        'authentication.backends.drf.SignatureAuthentication',
        'authentication.backends.drf.PrivateTokenAuthentication',
        'authentication.backends.drf.AccessTokenAuthentication',
        'authentication.backends.drf.OAuth2Authentication',
        'authentication.backends.drf.SessionAuthentication',
    ),
    'DEFAULT_THROTTLE_CLASSES': (
        'common.drf.throttling.RateThrottle',
    ),
    'DEFAULT_THROTTLE_RATES': {
        'anon': CONFIG.THROTTLE_RATES_ANON,
        'user': CONFIG.THROTTLE_RATES_USER,
        'service_account': CONFIG.THROTTLE_RATES_SERVICE_ACCOUNT,
        'file_transfer': CONFIG.THROTTLE_FILE_TRANSFER,
    },
    'DEFAULT_FILTER_BACKENDS': (
        'common.drf.filters.LookupFilterBackend',
        'common.drf.filters.SearchFilter',
        'common.drf.filters.RewriteOrderingFilter',
    ),
    'DEFAULT_METADATA_CLASS': 'common.drf.metadata.SimpleMetadataWithFilters',
    'ORDERING_PARAM': "order",
    'SEARCH_PARAM': "q",
    'DATETIME_FORMAT': '%Y/%m/%d %H:%M:%S %z',
    'DATETIME_INPUT_FORMATS': ['%Y/%m/%d %H:%M:%S %z', 'iso-8601', '%Y-%m-%d %H:%M:%S %z'],
    'DEFAULT_PAGINATION_CLASS': 'jumpserver.rewriting.pagination.MaxLimitOffsetPagination',
    'PAGE_SIZE': None,
    'EXCEPTION_HANDLER': 'common.drf.exc_handlers.common_exception_handler',
    'DEFAULT_SCHEMA_CLASS': 'jumpserver.views.schema.CustomAutoSchema',
}

SPECTACULAR_SETTINGS = {
    'TITLE': f'{CONFIG.VENDOR} API Docs',
    'DESCRIPTION': f'{CONFIG.VENDOR} Restful api docs',
    'VERSION': 'v1',
    "SERVE_INCLUDE_SCHEMA": False,
    'SERVE_PUBLIC': True,
    'BASE_PATH': '/api/v1/',
    'SCHEMA_PATH_PREFIX': '/api/v1/',
    'SWAGGER_UI_DIST': 'SIDECAR',
    'SWAGGER_UI_FAVICON_HREF': 'SIDECAR',
    'SWAGGER_UI_OAUTH2_REDIRECT_URL': 'SIDECAR',
    'SERVE_PERMISSIONS': ['rest_framework.permissions.IsAuthenticated'],
    'DEFAULT_GENERATOR_CLASS': 'jumpserver.views.schema.CustomSchemaGenerator',
    'SWAGGER_UI_SETTINGS': {
        'persistAuthorization': True,
        'displayOperationId': True,
    },
    # 添加自定义字段扩展
    'SERIALIZER_EXTENSIONS': [
        'jumpserver.views.schema.ObjectRelatedFieldExtension',
        'jumpserver.views.schema.JSONManyToManyFieldExtension',
        'jumpserver.views.schema.LabeledChoiceFieldExtension',
        'jumpserver.views.schema.BitChoicesFieldExtension',
        'jumpserver.views.schema.LabelRelatedFieldExtension',
    ],
    'SECURITY': [{'Bearer': []}],
    'DISABLE_ERRORS_AND_WARNINGS': True
}

if CONFIG.VENDOR.lower() == 'jumpserver':
    SPECTACULAR_SETTINGS.update({
        'LICENSE': {
            'name': 'GPLv3 License',
            'url': 'https://www.gnu.org/licenses/gpl-3.0.html',
        },
        'CONTACT': {
            'name': 'JumpServer',
            'url': 'https://jumpserver.org',
            'email': 'support@jumpserver.org',
        },
    })


# Captcha settings, more see https://django-simple-captcha.readthedocs.io/en/latest/advanced.html
CAPTCHA_IMAGE_SIZE = (180, 38)
CAPTCHA_FOREGROUND_COLOR = '#001100'
CAPTCHA_NOISE_FUNCTIONS = ('captcha.helpers.noise_dots',)
CAPTCHA_CHALLENGE_FUNCT = 'captcha.helpers.math_challenge'

# Django bootstrap3 setting, more see http://django-bootstrap3.readthedocs.io/en/latest/settings.html
BOOTSTRAP3 = {
    'horizontal_label_class': 'col-md-2',
    'horizontal_field_class': 'col-md-9',
    # Set placeholder attributes to label if no placeholder is provided
    'set_placeholder': False,
    'success_css_class': '',
    'required_css_class': 'required',
}

# Django channels support websocket
REDIS_LAYERS_HOST = {
    'db': CONFIG.REDIS_DB_WS,
}
USE_X_FORWARDED_HOST = True

REDIS_LAYERS_SSL_PARAMS = {}
if REDIS_USE_SSL:
    REDIS_LAYERS_SSL_PARAMS.update({
        'ssl_cert_reqs': REDIS_SSL_REQUIRED,
        "ssl_keyfile": REDIS_SSL_KEY,
        "ssl_certfile": REDIS_SSL_CERT,
        "ssl_ca_certs": REDIS_SSL_CA
    })
    REDIS_LAYERS_HOST.update(REDIS_LAYERS_SSL_PARAMS)

if REDIS_SENTINEL_SERVICE_NAME and REDIS_SENTINELS:
    REDIS_LAYERS_HOST['sentinels'] = REDIS_SENTINELS
    REDIS_LAYERS_HOST['ssl'] = REDIS_USE_SSL
    REDIS_LAYERS_HOST['password'] = CONFIG.REDIS_PASSWORD or None
    REDIS_LAYERS_HOST['master_name'] = REDIS_SENTINEL_SERVICE_NAME
    REDIS_LAYERS_HOST['sentinel_kwargs'] = {
        'password': REDIS_SENTINEL_PASSWORD,
        'socket_timeout': REDIS_SENTINEL_SOCKET_TIMEOUT,
        'ssl': REDIS_USE_SSL,
        'ssl_cert_reqs': REDIS_SSL_REQUIRED,
        "ssl_keyfile": REDIS_SSL_KEY,
        "ssl_certfile": REDIS_SSL_CERT,
        "ssl_ca_certs": REDIS_SSL_CA
    }
else:
    # More info see: https://github.com/django/channels_redis/issues/334
    # REDIS_LAYERS_HOST['address'] = (CONFIG.REDIS_HOST, CONFIG.REDIS_PORT)
    REDIS_LAYERS_ADDRESS = '{protocol}://:{password}@{host}:{port}/{db}'.format(
        protocol=REDIS_PROTOCOL, password=CONFIG.REDIS_PASSWORD_QUOTE,
        host=CONFIG.REDIS_HOST, port=CONFIG.REDIS_PORT, db=CONFIG.REDIS_DB_WS
    )
    REDIS_LAYERS_HOST['address'] = REDIS_LAYERS_ADDRESS

CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'common.cache.RedisChannelLayer',
        'CONFIG': {
            "hosts": [REDIS_LAYERS_HOST],
        },
    },
}

ASGI_APPLICATION = 'jumpserver.routing.application'

# Dump all celery log to here
CELERY_LOG_DIR = os.path.join(PROJECT_DIR, 'data', 'celery')

# Celery using redis as broker
CELERY_BROKER_URL_FORMAT = '%(protocol)s://:%(password)s@%(host)s:%(port)s/%(db)s'
if REDIS_SENTINEL_SERVICE_NAME and REDIS_SENTINELS:
    CELERY_BROKER_URL = ';'.join([CELERY_BROKER_URL_FORMAT % {
        'protocol': 'sentinel', 'password': CONFIG.REDIS_PASSWORD,
        'host': item[0], 'port': item[1], 'db': CONFIG.REDIS_DB_CELERY
    } for item in REDIS_SENTINELS])
    SENTINEL_OPTIONS = {
        'master_name': REDIS_SENTINEL_SERVICE_NAME,
        'sentinel_kwargs': {
            'password': REDIS_SENTINEL_PASSWORD,
            'socket_timeout': REDIS_SENTINEL_SOCKET_TIMEOUT,
            'ssl': REDIS_USE_SSL,
            'ssl_cert_reqs': REDIS_SSL_REQUIRED,
            "ssl_keyfile": REDIS_SSL_KEY,
            "ssl_certfile": REDIS_SSL_CERT,
            "ssl_ca_certs": REDIS_SSL_CA
        }
    }
    CELERY_BROKER_TRANSPORT_OPTIONS = CELERY_RESULT_BACKEND_TRANSPORT_OPTIONS = SENTINEL_OPTIONS
else:
    CELERY_BROKER_URL = CELERY_BROKER_URL_FORMAT % {
        'protocol': REDIS_PROTOCOL,
        'password': CONFIG.REDIS_PASSWORD_QUOTE,
        'host': CONFIG.REDIS_HOST,
        'port': CONFIG.REDIS_PORT,
        'db': CONFIG.REDIS_DB_CELERY,
    }
CELERY_TIMEZONE = CONFIG.TIME_ZONE
CELERY_ENABLE_UTC = False
CELERY_TASK_SERIALIZER = 'json'
# Register these tasks independently of the settings API URL checks.
CELERY_IMPORTS = ('accounts.tasks.vault',)
CELERY_TASK_ROUTES = CONFIG.CELERY_TASK_ROUTES
_notification_isolation = str(CONFIG.NOTIFICATION_WORKER_ISOLATED).strip().lower()
if _notification_isolation not in ('1', 'true', '0', 'false'):
    raise ValueError('NOTIFICATION_WORKER_ISOLATED must be true, false, 1 or 0')
NOTIFICATION_WORKER_ISOLATED = _notification_isolation in ('1', 'true')
NOTIFICATION_WORKER_COUNT = int(CONFIG.NOTIFICATION_WORKER_COUNT or 0)
NOTIFICATION_TASK_TIMEOUT = int(CONFIG.NOTIFICATION_TASK_TIMEOUT or 0)
CELERY_QUEUE_BACKLOG_THRESHOLD = int(CONFIG.CELERY_QUEUE_BACKLOG_THRESHOLD or 0)
if NOTIFICATION_WORKER_COUNT < 1 or NOTIFICATION_TASK_TIMEOUT < 2 or CELERY_QUEUE_BACKLOG_THRESHOLD < 1:
    raise ValueError('Invalid notification worker count, task timeout or queue backlog threshold')
CELERY_RESULT_SERIALIZER = 'json'
CELERY_RESULT_BACKEND = CELERY_BROKER_URL
CELERY_ACCEPT_CONTENT = ['json']
CELERY_RESULT_ACCEPT_CONTENT = ['json'] #结果也限定为json
CELERY_RESULT_EXPIRES = 600
CELERY_WORKER_TASK_LOG_FORMAT = '%(asctime).19s %(message)s'
CELERY_WORKER_LOG_FORMAT = '%(asctime).19s %(message)s'
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_WORKER_REDIRECT_STDOUTS = True
CELERY_WORKER_REDIRECT_STDOUTS_LEVEL = "INFO"
CELERY_TASK_SOFT_TIME_LIMIT = 3600
CELERY_WORKER_CANCEL_LONG_RUNNING_TASKS_ON_CONNECTION_LOSS = True

if REDIS_USE_SSL:
    CELERY_BROKER_USE_SSL = CELERY_REDIS_BACKEND_USE_SSL = {
        'ssl_cert_reqs': REDIS_SSL_REQUIRED,
        'ssl_ca_certs': REDIS_SSL_CA,
        'ssl_certfile': REDIS_SSL_CERT,
        'ssl_keyfile': REDIS_SSL_KEY
    }

ANSIBLE_LOG_DIR = os.path.join(PROJECT_DIR, 'data', 'ansible')

#
REDIS_HOST = CONFIG.REDIS_HOST
REDIS_PORT = CONFIG.REDIS_PORT
REDIS_PASSWORD = CONFIG.REDIS_PASSWORD
REDIS_PASSWORD_QUOTE = CONFIG.REDIS_PASSWORD_QUOTE

DJANGO_REDIS_SCAN_ITERSIZE = 1000

# GM DEVICE
GM_DEVICE_ENABLE = CONFIG.GM_DEVICE_ENABLE
GM_VENDOR_NAME = CONFIG.GM_VENDOR_NAME
GM_DRIVER_PATH = CONFIG.GM_DRIVER_PATH

LEAK_PASSWORD_DB_PATH = CONFIG.LEAK_PASSWORD_DB_PATH

JUMPSERVER_UPTIME = int(time.time())

# OAuth2 Provider settings
OAUTH2_PROVIDER = {
    'OAUTH2_VALIDATOR_CLASS': 'authentication.backends.oauth2_provider.agent.AgentOAuth2Validator',
    'SCOPES': {
        'read': 'Read scope',
        'write': 'Write scope',
        'agent:access': 'Execute authorized asset operations',
    },
    'DEFAULT_SCOPES': ['read', 'write'],
    'ALLOWED_REDIRECT_URI_SCHEMES': ['https', 'jms2'],
    'PKCE_REQUIRED': True,
    'COMPLIANT_BCP_RFC9700_PASSWORD_GRANT': True,
    'ACCESS_TOKEN_EXPIRE_SECONDS': 60 * 60,
    # Desktop login expiry is enforced by ClientLoginSession, not token cleanup.
    'REFRESH_TOKEN_EXPIRE_SECONDS': None,
}
OAUTH2_PROVIDER_CLIENT_REDIRECT_URI = 'jms2://auth/callback'
OAUTH2_PROVIDER_JUMPSERVER_CLIENT_NAME = 'JumpServer Client'
MCP_ENABLED = CONFIG.MCP_ENABLED
MCP_DCR_ENABLED = CONFIG.MCP_DCR_ENABLED
MCP_PUBLIC_URL = CONFIG.MCP_PUBLIC_URL
MCP_DCR_REGISTRATIONS_PER_MINUTE = CONFIG.MCP_DCR_REGISTRATIONS_PER_MINUTE
for name, value, minimum in (
    ('MCP_DCR_REGISTRATIONS_PER_MINUTE', MCP_DCR_REGISTRATIONS_PER_MINUTE, 1),
):
    if type(value) is not int or value < minimum:
        raise ValueError(f'{name} must be an integer >= {minimum}')

if CONFIG.DEBUG_DEV:
    OAUTH2_PROVIDER['ALLOWED_REDIRECT_URI_SCHEMES'].append('http')
    OAUTH2_PROVIDER_CLIENT_REDIRECT_URI += ' http://127.0.0.1:14876/auth/callback'

# Explicit swappable references are required by Agent audit foreign keys.
OAUTH2_PROVIDER_APPLICATION_MODEL = 'oauth2_provider.Application'
OAUTH2_PROVIDER_ACCESS_TOKEN_MODEL = 'oauth2_provider.AccessToken'
