from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers.fields import EncryptedField
from .base import OrgListField
from .ticket_connection import TicketConnectionSettings

__all__ = ['LarkSettingSerializer']


class LarkSettingSerializer(TicketConnectionSettings):
    connection_channel = 'lark'
    PREFIX_TITLE = 'Lark'

    AUTH_LARK = serializers.BooleanField(default=False, label=_('Lark'))
    LARK_APP_ID = serializers.CharField(max_length=256, required=True, label=_('App ID'))
    LARK_APP_SECRET = EncryptedField(max_length=256, required=False, label=_('App Secret'))
    LARK_TICKET_APPROVAL = serializers.BooleanField(default=False, label=_('Enable card approval'))
    LARK_RENAME_ATTRIBUTES = serializers.JSONField(
        required=False, label=_('User attribute'),
        help_text=_(
            'User attribute mapping, where the `key` is this system user attribute name and the '
            '`value` is the Lark service user attribute name'
        )
    )
    LARK_ORG_IDS = OrgListField()
