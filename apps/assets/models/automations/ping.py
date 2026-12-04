from django.db import models
from django.utils.translation import gettext_lazy as _

from assets.const import AutomationTypes
from .base import AssetBaseAutomation

__all__ = ['PingAutomation']


class PingAutomation(AssetBaseAutomation):
    recipients = models.ManyToManyField(
        'users.User', verbose_name=_("Recipient"), blank=True
    )

    def save(self, *args, **kwargs):
        self.type = AutomationTypes.ping
        super().save(*args, **kwargs)

    def to_attr_json(self):
        snapshot = super().to_attr_json()
        snapshot['recipients'] = [
            str(user.id) for user in self.recipients.all()
        ]
        return snapshot

    class Meta:
        verbose_name = _("Ping asset")
        permissions = [
            ('view_pingexecution', _('Can view asset connectivity execution')),
            ('add_pingexecution', _('Can add asset connectivity execution')),
        ]
