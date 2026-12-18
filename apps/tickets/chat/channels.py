import hashlib
import json

from django.conf import settings
from django.core.cache import cache
from django.utils.crypto import salted_hmac
from django.utils.module_loading import import_string

from common.utils import get_logger

logger = get_logger(__name__)

# Login credentials by themselves must never subscribe an existing application to card events.
APP_FIELDS = {
    'wecom': ('WECOM_CORPID', 'WECOM_BOT_ID'),
    'feishu': ('FEISHU_APP_ID',), 'lark': ('LARK_APP_ID',),
    'dingtalk': ('DINGTALK_APPKEY',), 'slack': ('SLACK_CLIENT_ID',),
}
CONNECTION_FIELDS = {
    'wecom': ('WECOM_BOT_SECRET',),
    'feishu': ('FEISHU_APP_SECRET',), 'lark': ('LARK_APP_SECRET',),
    'slack': ('SLACK_BOT_TOKEN', 'SLACK_APP_TOKEN'),
    'dingtalk': ('DINGTALK_APPSECRET', 'DINGTALK_CARD_TEMPLATE_ID'),
}


def application(channel: str, source: object = settings) -> str:
    values = [getattr(source, key, '') for key in APP_FIELDS[channel]]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest() if all(values) else ''


def enabled(channel: str, source: object = settings) -> bool:
    prefix = channel.upper()
    return (settings.XPACK_LICENSE_IS_VALID and channel in APP_FIELDS and getattr(source, 'AUTH_' + prefix, False)
            and getattr(source, prefix + '_TICKET_APPROVAL', False))


def check_license() -> bool:
    # Natural expiry need not produce a settings change. Only call the XPack validator off the event loop.
    if not settings.XPACK_LICENSE_IS_VALID:
        return False
    try:
        return bool(import_string('xpack.utils.check_license_validity')())
    except Exception:
        logger.warning('Could not verify the license for ticket approval cards')
        return False


def fingerprint(channel: str, source: object = settings) -> str:
    if not enabled(channel, source):
        return ''
    app = application(channel, source)
    values = [getattr(source, key, '') for key in CONNECTION_FIELDS[channel]]
    if not app or not all(values):
        return ''
    return salted_hmac('ticket-chat.' + channel, json.dumps([app, *values]), algorithm='sha256').hexdigest()


def status(channel: str, source: object = settings) -> str:
    if not enabled(channel, source):
        return 'disabled'
    signature = fingerprint(channel, source)
    if not signature:
        return 'unconfigured'
    try:
        return cache.get('ticket-chat:status:' + signature) or 'offline'
    except Exception:
        return 'offline'
