# -*- coding: utf-8 -*-
from typing import TYPE_CHECKING, Self

from django.db import models
from django.utils.translation import gettext_lazy as _

from common.utils import lazyproperty
from labels.mixins import LabeledMixin
from orgs.mixins.models import JMSOrgBaseModel

__all__ = ['UserGroup']

if TYPE_CHECKING:
    from .user import User


class UserGroup(LabeledMixin, JMSOrgBaseModel):
    """
    User group, When a user is added to a group, they inherit its asset permissions for access control consistency.
    """
    name = models.CharField(max_length=128, verbose_name=_('Name'))

    if TYPE_CHECKING:
        users: models.Manager[User]

    def __str__(self) -> str:
        return self.name

    @lazyproperty
    def users_amount(self) -> int:
        return self.users.count()

    class Meta:
        ordering = ['name']
        unique_together = [('org_id', 'name'), ]
        verbose_name = _("User group")

    @classmethod
    def initial(cls) -> Self:
        group = cls.objects.filter(name='Default').first()
        if group is None:
            group = cls(name='Default', created_by='System', comment='Default user group')
            group.save()
        return group
