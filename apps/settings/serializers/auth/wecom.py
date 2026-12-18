from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers.fields import EncryptedField
from .base import OrgListField
from .ticket_connection import TicketConnectionSettings

__all__ = ['WeComSettingSerializer']


class WeComSettingSerializer(TicketConnectionSettings):
    connection_channel = 'wecom'
    PREFIX_TITLE = _('WeCom')

    WECOM_CORPID = serializers.CharField(max_length=256, required=True, label=_('Corporation ID'))
    WECOM_AGENTID = serializers.CharField(max_length=256, required=True, label=_('App Agent ID'))
    WECOM_SECRET = EncryptedField(max_length=256, required=False, label=_('App Secret'))
    AUTH_WECOM = serializers.BooleanField(default=False, label=_('WeCom'))
    WECOM_TICKET_APPROVAL = serializers.BooleanField(default=False, label=_('Enable card approval'))
    WECOM_BOT_ID = serializers.CharField(allow_blank=True, max_length=256, required=False, label=_('Bot ID'))
    WECOM_BOT_SECRET = EncryptedField(max_length=256, required=False, label=_('Bot Secret'))
    WECOM_RENAME_ATTRIBUTES = serializers.JSONField(
        required=False, label=_('User attribute'),
        help_text=_(
            'User attribute mapping, where the `key` is this system user attribute name and the '
            '`value` is the WeCom service user attribute name'
        )
    )
    WECOM_ORG_IDS = OrgListField()
