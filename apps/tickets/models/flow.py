# -*- coding: utf-8 -*-
#
from uuid import UUID

from django.db import models
from django.utils.translation import gettext_lazy as _

from common.db.fields import JSONManyToManyField, RelatedManager
from common.db.models import JMSBaseModel
from orgs.mixins.models import OrgModelMixin
from orgs.models import Organization
from orgs.utils import tmp_to_org, tmp_to_root_org, current_org
from users.models import User
from ..const import TicketType, TicketLevel

__all__ = ['TicketFlow', 'ApprovalRule']


class ApprovalRule(JMSBaseModel):
    level = models.SmallIntegerField(
        default=TicketLevel.one,
        choices=TicketLevel.choices,
        verbose_name=_('Approve level')
    )
    users = JSONManyToManyField('users.User', default=dict, verbose_name=_('Users'))

    class Meta:
        verbose_name = _('Ticket flow approval rule')

    def __str__(self):
        return '{}({})'.format(self.id, self.level)

    def get_assignees(self, org_id=None):
        org = Organization.get_instance(org_id, default=current_org)
        user_qs = User.get_org_users(org=org)
        with tmp_to_org(org):
            query = RelatedManager.get_to_filter_qs(self.users.value, user_qs.model)
            assignees = user_qs.filter(*query).distinct()
            return assignees


class TicketFlow(JMSBaseModel, OrgModelMixin):
    name = models.CharField(
        max_length=128, blank=True, default='', verbose_name=_('Name')
    )
    type = models.CharField(
        max_length=64, choices=TicketType.choices,
        default=TicketType.general, verbose_name=_("Type")
    )
    approval_level = models.SmallIntegerField(
        default=TicketLevel.one,
        choices=TicketLevel.choices,
        verbose_name=_('Approve level')
    )
    rules = models.ManyToManyField(ApprovalRule, related_name='ticket_flows')
    cc_users = models.ManyToManyField(
        'users.User', related_name='cc_ticket_flows', blank=True,
        verbose_name=_('CC users')
    )

    class Meta:
        verbose_name = _('Ticket flow')

    def __str__(self):
        return self.name or self.get_type_display()

    @property
    def is_inherited(self) -> bool:
        return str(self.org_id) == Organization.ROOT_ID and not current_org.is_root()

    @classmethod
    def get_org_related_flows(
            cls, org_id: str | UUID | Organization | None = None
    ) -> models.QuerySet['TicketFlow']:
        with tmp_to_org(org_id):
            flows = cls.objects.all()
            if current_org.is_root():
                return flows

        # Global flows are a fallback only for types the organization has not configured.
        with tmp_to_root_org():
            global_flows = cls.objects.filter(org_id=Organization.ROOT_ID).exclude(
                type__in=flows.values('type')
            )
        return flows | global_flows
