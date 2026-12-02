import uuid
from typing import TYPE_CHECKING, cast

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from common.db.fields import EncryptTextField
import common.db.models

from common.db.utils import default_ip_group
from common.utils.random import random_string

if TYPE_CHECKING:
    from users.models import User


def default_secret() -> str:
    return random_string(36)


class AccessKey(models.Model):
    id = models.UUIDField(verbose_name='AccessKeyID', primary_key=True, default=uuid.uuid4, editable=False)
    secret = EncryptTextField(verbose_name='AccessKeySecret', default=default_secret)
    ip_group = models.JSONField(default=default_ip_group, verbose_name=_('IP group'))
    user = models.ForeignKey(settings.AUTH_USER_MODEL, verbose_name=_('User'),
                             on_delete=common.db.models.CASCADE_SIGNAL_SKIP, related_name='access_keys')
    is_active = models.BooleanField(default=True, verbose_name=_('Active'))
    date_last_used = models.DateTimeField(null=True, blank=True, verbose_name=_('Date last used'))
    date_created = models.DateTimeField(auto_now_add=True)

    @property
    def is_valid(self) -> bool:
        return self.is_active and cast('User', self.user).is_valid

    def get_id(self) -> str:
        return str(self.id)

    def get_secret(self) -> str:
        return str(self.secret)

    def get_full_value(self) -> str:
        return '{}:{}'.format(self.id, self.secret)

    def __str__(self) -> str:
        return str(self.id)

    class Meta:
        verbose_name = _("Access key")
