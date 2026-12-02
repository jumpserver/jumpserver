from collections.abc import Iterable
from typing import TYPE_CHECKING
from uuid import UUID

from django.db import models
from django.utils.translation import gettext_lazy as _

from common.db.models import JMSBaseModel

if TYPE_CHECKING:
    from assets.models import Asset
    from users.models import User

__all__ = ['MyAsset']


class MyAsset(JMSBaseModel):
    user = models.ForeignKey('users.User', on_delete=models.CASCADE)
    asset = models.ForeignKey('assets.Asset', on_delete=models.CASCADE, related_name='my_assets')
    name = models.CharField(verbose_name=_("Custom Name"), max_length=128, default='')
    comment = models.CharField(verbose_name=_("Custom Comment"), max_length=512, default='')
    custom_fields = ['name', 'comment']

    if TYPE_CHECKING:
        asset_id: UUID | str

    class Meta:
        unique_together = ('user', 'asset')
        verbose_name = _("My assets")

    def custom_to_dict(self) -> dict[str, str]:
        data = {}
        for field in self.custom_fields:
            value = getattr(self, field)
            if value == "":
                continue
            data.update({field: value})
        return data

    @staticmethod
    def set_asset_custom_value(assets: Iterable[Asset], user: User) -> None:
        asset_ids = [asset.id for asset in assets]
        my_assets = MyAsset.objects.filter(asset_id__in=asset_ids, user=user).all()
        customs = {
            my_asset.asset_id: my_asset.custom_to_dict()
            for my_asset in my_assets
        }
        for asset in assets:
            custom = customs.get(asset.id)
            if not custom:
                continue
            for field, value in custom.items():
                if not hasattr(asset, field):
                    continue
                setattr(asset, field, value)

    def __str__(self) -> str:
        return f'{self.user}-{self.asset}'
