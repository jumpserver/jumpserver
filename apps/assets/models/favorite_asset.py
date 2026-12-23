# -*- coding: utf-8 -*-
#
from collections import defaultdict
from collections.abc import Iterable
from uuid import UUID

from django.db import models
from django.utils.translation import gettext_lazy as _

from common.db.models import JMSBaseModel

__all__ = ['FavoriteAsset', 'FavoriteFolder']


class FavoriteFolder(JMSBaseModel):
    """User custom favorite folder, owned by a user, visible across orgs, supports nesting"""
    user = models.ForeignKey('users.User', on_delete=models.CASCADE)
    name = models.CharField(max_length=128, verbose_name=_("Name"))
    parent_id: UUID | None
    parent = models.ForeignKey(
        'self', on_delete=models.CASCADE,
        null=True, blank=True, related_name='children'
    )

    class Meta:
        unique_together = ('user', 'name', 'parent')
        verbose_name = _("Favorite folder")

    @staticmethod
    def subtree_ids(
        roots: Iterable[UUID], relations: Iterable[tuple[UUID, UUID | None]],
    ) -> set[UUID]:
        """Return each requested folder and its descendants once, even for overlapping roots."""
        children = defaultdict(list)
        for child_id, parent_id in relations:
            children[parent_id].append(child_id)
        selected = set()
        pending = list(roots)
        while pending:
            current = pending.pop()
            if current not in selected:
                selected.add(current)
                pending.extend(children.get(current, ()))
        return selected

    def __str__(self):
        return self.name


class FavoriteAsset(JMSBaseModel):
    user = models.ForeignKey('users.User', on_delete=models.CASCADE)
    asset = models.ForeignKey('assets.Asset', on_delete=models.CASCADE)
    folder = models.ForeignKey(
        'assets.FavoriteFolder', on_delete=models.CASCADE,
        null=True, blank=True, related_name='assets'
    )

    class Meta:
        unique_together = ('user', 'asset')
        verbose_name = _("Favorite asset")

    @classmethod
    def get_user_favorite_asset_ids(cls, user):
        return cls.objects.filter(user=user).values_list('asset', flat=True)

    def __str__(self):
        return '%s' % self.asset
