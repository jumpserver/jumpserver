# -*- coding: utf-8 -*-
#
from django.conf import settings
from django.db.models import Exists
from django.dispatch import receiver

from common.signals import django_ready
from orgs.utils import tmp_to_root_org

_MEDIUM_ASSET_THRESHOLD = 5_000
_LARGE_ASSET_THRESHOLD = 20_000


@receiver(django_ready)
def set_assets_size_to_setting(sender: object, **kwargs: object) -> None:
    from assets.models import Asset

    try:
        with tmp_to_root_org():
            assets = Asset.objects.order_by()
            # Row 5,001, if present, tells us whether row 20,001 also exists.
            flags = assets.values_list(Exists(assets[_LARGE_ASSET_THRESHOLD:]), flat=True)
            probe = flags[_MEDIUM_ASSET_THRESHOLD:_MEDIUM_ASSET_THRESHOLD + 1]
            is_large = next(iter(probe), None)
    except Exception:
        return

    if is_large is not None:
        settings.ASSET_SIZE = 'large' if is_large else 'medium'
