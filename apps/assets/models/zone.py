# -*- coding: utf-8 -*-
#
import random
from typing import TYPE_CHECKING

from django.db import models
from django.utils.translation import gettext_lazy as _

from common.utils import get_logger, lazyproperty
from labels.mixins import LabeledMixin
from orgs.mixins.models import JMSOrgBaseModel
from .gateway import Gateway

if TYPE_CHECKING:
    from .asset.common import AssetQuerySet

logger = get_logger(__file__)

__all__ = ['Zone']


class Zone(LabeledMixin, JMSOrgBaseModel):
    name = models.CharField(max_length=128, verbose_name=_('Name'))
    cidrs = models.JSONField(default=list, blank=True, verbose_name=_('CIDR ranges'))
    auto_assign = models.BooleanField(default=False, verbose_name=_('Auto assign new assets'))

    if TYPE_CHECKING:
        assets: AssetQuerySet

    class Meta:
        verbose_name = _("Zone")
        unique_together = [('org_id', 'name')]
        ordering = ('name',)

    def __str__(self) -> str:
        return self.name

    def select_gateway(self) -> Gateway | None:
        return self.random_gateway()

    @lazyproperty
    def assets_amount(self) -> int:
        return self.assets.gateways(0).count()

    def random_gateway(self) -> Gateway | None:
        gateways = [gw for gw in self.active_gateways if gw.is_connective]

        if not gateways:
            gateways = self.active_gateways
        if not gateways:
            logger.warning(f'Not active gateway, domain={self}, pass')
            return None
        return random.choice(gateways)

    @property
    def active_gateways(self) -> models.QuerySet[Gateway]:
        return self.gateways.filter(is_active=True)

    @property
    def gateways(self) -> models.QuerySet[Gateway]:
        queryset = self.get_gateway_queryset().filter(zone=self)
        return queryset

    @classmethod
    def get_gateway_queryset(cls) -> models.QuerySet[Gateway]:
        return Gateway.objects.all()
