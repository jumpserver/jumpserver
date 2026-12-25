# -*- coding: utf-8 -*-
from typing import TYPE_CHECKING

from django.db import models
from django.utils.translation import gettext_lazy as _

from common.utils import lazyproperty
from labels.mixins import LabeledMixin
from orgs.mixins.models import JMSOrgBaseModel

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import ManyRelatedManager
    from .user import User

__all__ = ['UserGroup']


class UserGroup(LabeledMixin, JMSOrgBaseModel):
    """
    User group, When a user is added to a group, they inherit its asset permissions for access control consistency.
    """
    if TYPE_CHECKING:
        users: ManyRelatedManager['User', models.Model]

    name = models.CharField(max_length=128, verbose_name=_('Name'))

    def __str__(self):
        return self.name

    @lazyproperty
    def users_amount(self):
        return self.users.count()

    class Meta:
        ordering = ['name']
        unique_together = [('org_id', 'name'), ]
        verbose_name = _("User group")

    @classmethod
    def initial(cls):
        group = cls.objects.filter(name='Default').first()
        if group is None:
            group = cls(name='Default', created_by='System', comment='Default user group')
            group.save()
        return group
